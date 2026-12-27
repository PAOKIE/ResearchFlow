#!/usr/bin/env python3
"""Unified local launcher and environment checker for ResearchFlow (P4.7)."""

from __future__ import annotations

import argparse
import errno
import http.client
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import socket
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from typing import Mapping
import urllib.error
import urllib.request
from urllib.parse import urlsplit
import webbrowser


ROOT = Path(__file__).resolve().parent
LOOPBACK_HOST = "127.0.0.1"
DEFAULT_WB_PORT = 8765
DEFAULT_N8N_PORT = 5678
DEFAULT_BROKER_PORT = 5679
DEFAULT_DATA_DIR = Path("workbench/.data")
DEFAULT_N8N_DIR = Path(".n8n-data")
DEFAULT_WORKFLOW_ID = "rf01bScreenHook1"
FULLTEXT_WORKFLOW_ID = "rfP4FulltextWf007"
WEBHOOK_PATH = "/webhook/researchflow-screen"
FULLTEXT_WEBHOOK_PATH = "/webhook/researchflow-fulltext-sync"
N8N_HEALTH_TIMEOUT = 60.0
WORKBENCH_HEALTH_TIMEOUT = 30.0
ZOTERO_LOCAL_API_PORT = 23119

# (human label, relative workflow path, required?, webhook path)
WORKFLOW_SPECS = (
    ("初筛 Webhook", "workflows/01b-screening-webhook.json", True, WEBHOOK_PATH),
    ("索引", "workflows/03-index.json", False, "/webhook/researchflow-index"),
    ("RAG 查询", "workflows/04-rag-query.json", False, "/webhook/researchflow-rag-query"),
    ("结构化提取", "workflows/05-paper-extraction.json", False, "/webhook/researchflow-extraction"),
    ("对比分析", "workflows/06-paper-comparison.json", False, "/webhook/researchflow-comparison"),
    ("全文联动", "workflows/07-fulltext-sync.json", False, FULLTEXT_WEBHOOK_PATH),
)

WORKBENCH_PORT_STATES = (
    "free",
    "healthy_researchflow",
    "old_researchflow",
    "empty_reply",
    "other_process",
)
N8N_PORT_STATES = ("free", "healthy_n8n", "other_process")

PORT_STATE_LABELS = {
    "free": "空闲",
    "healthy_researchflow": "已有健康 ResearchFlow 实例",
    "old_researchflow": "旧版 ResearchFlow（缺少 /api/zotero/status）",
    "empty_reply": "已监听但 HTTP 返回空响应/断开",
    "other_process": "被其他程序占用",
    "healthy_n8n": "已有健康 n8n 实例（/healthz 200）",
    "occupied": "已占用",
    "skipped": "已跳过",
}
LLM_ENV_KEYS = (
    "RESEARCH_LLM_BASE_URL",
    "RESEARCH_LLM_MODEL",
    "RESEARCH_LLM_API_KEY",
    "RESEARCH_LLM_TIMEOUT",
    "RESEARCH_LLM_MAX_RETRIES",
    "RESEARCH_LLM_TEMPERATURE",
)
WORKFLOW_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
SAFE_N8N_INHERITED_KEYS = ("PATH", "LANG", "LC_ALL", "LC_CTYPE", "SYSTEMROOT")
NO_REDIRECT_OPENER = None


class LauncherError(RuntimeError):
    """Non-sensitive error raised during environment checks or startup."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _get_opener():
    global NO_REDIRECT_OPENER
    if NO_REDIRECT_OPENER is None:
        NO_REDIRECT_OPENER = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            _NoRedirect,
        )
    return NO_REDIRECT_OPENER


def _resolve_path(path: Path, root: Path) -> Path:
    return path if path.is_absolute() else root / path


def _validate_port(port: int, label: str) -> int:
    if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535:
        raise LauncherError(f"{label}端口无效：{port}（必须在 1-65535 之间）。")
    return port


def _redact_text(text: str, extra_secrets: tuple[str, ...] = ()) -> str:
    result = text
    for secret in extra_secrets:
        if secret and len(secret) >= 4:
            result = result.replace(secret, "[REDACTED]")
    result = re.sub(r"(?<![a-zA-Z0-9])sk-[A-Za-z0-9._~-]+", "[REDACTED]", result)
    result = re.sub(r"(?i)bearer\s+\S+", "Bearer [REDACTED]", result)
    return result


def _read_dotenv_keys(path: Path, allowed_keys: tuple[str, ...]) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    allowed = set(allowed_keys)
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        key, value = line.split("=", 1)
        key = key.strip()
        if key not in allowed or key in values:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        values[key] = value
    return values


def _extract_endpoint_host(url: str) -> str | None:
    if not url:
        return None
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if (
        parts.scheme not in ("http", "https")
        or not parts.hostname
        or any(ch.isspace() or not ch.isprintable() for ch in url)
        or "\\" in parts.netloc
        or parts.port == 0
    ):
        return None
    return parts.hostname


def _evaluate_llm_config(env: Mapping[str, str], env_file: Path) -> dict:
    env_file_exists = env_file.is_file()
    dotenv_values = _read_dotenv_keys(env_file, LLM_ENV_KEYS) if env_file_exists else {}

    def lookup(key: str, default: str = "") -> tuple[str, str]:
        if key in env and env[key].strip() != "":
            return env[key].strip(), "env"
        if key in dotenv_values and dotenv_values[key].strip() != "":
            return dotenv_values[key].strip(), "dotenv"
        return default, "none"

    base_url, url_src = lookup("RESEARCH_LLM_BASE_URL")
    model, model_src = lookup("RESEARCH_LLM_MODEL")
    api_key, key_src = lookup("RESEARCH_LLM_API_KEY")
    timeout_raw, _ = lookup("RESEARCH_LLM_TIMEOUT", "30")
    retries_raw, _ = lookup("RESEARCH_LLM_MAX_RETRIES", "2")
    temp_raw, _ = lookup("RESEARCH_LLM_TEMPERATURE", "0.0")

    sources = {src for src in (url_src, model_src, key_src) if src != "none"}
    if not sources:
        source = "none"
    elif sources == {"env"}:
        source = "env"
    elif sources == {"dotenv"}:
        source = "dotenv"
    else:
        source = "mixed"

    endpoint_host = _extract_endpoint_host(base_url)
    configured = False
    error: str | None = None

    if not (base_url and model and api_key):
        missing = []
        if not base_url:
            missing.append("RESEARCH_LLM_BASE_URL")
        if not model:
            missing.append("RESEARCH_LLM_MODEL")
        if not api_key:
            missing.append("RESEARCH_LLM_API_KEY")
        error = "缺少环境变量：" + ", ".join(missing)
    else:
        valid = True
        if endpoint_host is None:
            valid = False
        else:
            parts = urlsplit(base_url)
            if parts.username is not None or parts.fragment:
                valid = False
        if not api_key.isascii() or not api_key.isprintable():
            valid = False
        try:
            seconds = float(timeout_raw)
            retries = int(retries_raw)
            temp = float(temp_raw)
            if (
                not (seconds > 0 and seconds == seconds and seconds != float("inf"))
                or not 0 <= retries <= 10
                or not 0 <= temp <= 2
            ):
                valid = False
        except (ValueError, TypeError, OverflowError):
            valid = False
        if valid:
            configured = True
        else:
            error = "模型地址、密钥格式、超时、重试次数或温度配置无效。"

    return {
        "configured": configured,
        "model": model or None,
        "endpointHost": endpoint_host,
        "source": source,
        "envFileExists": env_file_exists,
        "error": error,
    }


def _check_port_in_use(port: int, host: str = LOOPBACK_HOST) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.settimeout(0.25)
        if probe.connect_ex((host, port)) == 0:
            return True
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as binder:
        try:
            binder.bind((host, port))
        except OSError as exc:
            if exc.errno == errno.EADDRINUSE:
                return True
            raise LauncherError(f"无法检查本机端口 {host}:{port}：{exc}") from None
    return False


def _http_request(
    method: str,
    url: str,
    *,
    body: bytes | None = None,
    headers: Mapping[str, str] | None = None,
    timeout: float = 2.0,
    max_body: int = 65536,
) -> tuple[int | None, dict[str, str], str, str | None]:
    """Perform one loopback HTTP request without following redirects.

    Returns (status, lower-cased headers, text body, error_kind).
    error_kind is None when an HTTP response was received, otherwise one of
    "refused", "timeout", "empty_reply", "no_response".
    """
    parts = urlsplit(url)
    host = parts.hostname or LOOPBACK_HOST
    port = parts.port or (443 if parts.scheme == "https" else 80)
    path = parts.path or "/"
    if parts.query:
        path = f"{path}?{parts.query}"
    conn_cls = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
    conn = conn_cls(host, port, timeout=timeout)
    try:
        request_headers = {"Connection": "close", "Accept": "*/*"}
        if headers:
            request_headers.update(headers)
        if body is not None:
            request_headers.setdefault("Content-Length", str(len(body)))
        conn.request(method, path, body=body, headers=request_headers)
        response = conn.getresponse()
        raw = response.read(max_body)
        response_headers = {key.lower(): value for key, value in response.getheaders()}
        text = raw.decode("utf-8", "replace")
        return int(response.status), response_headers, text, None
    except (socket.timeout, TimeoutError):
        return None, {}, "", "timeout"
    except (
        http.client.RemoteDisconnected,
        http.client.BadStatusLine,
        http.client.IncompleteRead,
        ConnectionResetError,
        BrokenPipeError,
    ):
        return None, {}, "", "empty_reply"
    except OSError as exc:
        if getattr(exc, "errno", None) in (errno.ECONNREFUSED, errno.EADDRNOTAVAIL):
            return None, {}, "", "refused"
        return None, {}, "", "no_response"
    except (http.client.HTTPException, ValueError):
        return None, {}, "", "no_response"
    finally:
        try:
            conn.close()
        except OSError:
            pass


def _looks_like_researchflow_page(body: str) -> bool:
    lowered = body.lower()
    return (
        "科研工作台" in body
        or "researchflow" in lowered
        or ('id="app"' in lowered and "/app.js" in lowered)
        or ("/schema.js" in lowered and "/style.css" in lowered)
    )


def classify_workbench_port(
    port: int,
    host: str = LOOPBACK_HOST,
    *,
    timeout: float = 2.0,
) -> str:
    """Classify the workbench port without touching any external process.

    Returns one of: "free", "healthy_researchflow", "old_researchflow",
    "empty_reply", "other_process".
    """
    port = _validate_port(port, "工作台")
    if not _check_port_in_use(port, host):
        return "free"
    base_url = f"http://{host}:{port}"
    status, _headers, body, error_kind = _http_request(
        "GET",
        f"{base_url}/",
        headers={"Accept": "text/html,application/xhtml+xml"},
        timeout=timeout,
    )
    if error_kind == "refused":
        return "free"
    if status is None:
        # TCP accepted the connection but HTTP produced no response (curl 52).
        return "empty_reply"
    if not body.strip():
        return "empty_reply"
    if status != 200:
        return "other_process"
    if not _looks_like_researchflow_page(body):
        return "other_process"
    api_status, _api_headers, api_body, api_error = _http_request(
        "GET",
        f"{base_url}/api/zotero/status",
        headers={"Accept": "application/json"},
        timeout=timeout,
    )
    if api_error is None and api_status == 200:
        try:
            payload = json.loads(api_body)
        except (TypeError, ValueError):
            return "old_researchflow"
        if isinstance(payload, dict) and "serviceOnline" in payload:
            return "healthy_researchflow"
    return "old_researchflow"


def classify_n8n_port(
    port: int,
    host: str = LOOPBACK_HOST,
    *,
    timeout: float = 2.0,
) -> str:
    """Classify the n8n port: "free", "healthy_n8n" or "other_process"."""
    port = _validate_port(port, "n8n ")
    if not _check_port_in_use(port, host):
        return "free"
    status, _headers, _body, error_kind = _http_request(
        "GET",
        f"http://{host}:{port}/healthz",
        headers={"Accept": "application/json"},
        timeout=timeout,
    )
    if error_kind == "refused":
        return "free"
    if error_kind is None and status == 200:
        return "healthy_n8n"
    return "other_process"


def probe_zotero_local(
    *,
    host: str = LOOPBACK_HOST,
    port: int = ZOTERO_LOCAL_API_PORT,
    timeout: float = 1.5,
) -> dict:
    """Probe Zotero's local GET /api/ for status + version headers only.

    Never returns or prints Zotero-Server-ID, credentials, or item content.
    """
    status, headers, _discarded_body, error_kind = _http_request(
        "GET",
        f"http://{host}:{port}/api/",
        headers={"Accept": "application/json"},
        timeout=timeout,
        max_body=1024,
    )
    reachable = status is not None
    online = status in (200, 403)
    return {
        "host": host,
        "port": port,
        "online": bool(online),
        "reachable": bool(reachable),
        "statusCode": status,
        "apiEnabled": status == 200,
        "apiVersion": headers.get("zotero-api-version") if reachable else None,
        "version": headers.get("x-zotero-version") if reachable else None,
        "errorKind": error_kind,
    }


def _is_port_free(port: int, host: str = LOOPBACK_HOST) -> bool:
    try:
        return not _check_port_in_use(port, host)
    except LauncherError:
        return False


def find_free_port(
    *,
    start: int = DEFAULT_BROKER_PORT,
    avoid: tuple[int, ...] = (),
    host: str = LOOPBACK_HOST,
    attempts: int = 100,
) -> int:
    """Return the first currently free loopback port >= start not in avoid."""
    avoided = set(avoid)
    for offset in range(attempts):
        candidate = start + offset
        if candidate > 65535:
            break
        if candidate in avoided:
            continue
        if _is_port_free(candidate, host):
            return candidate
    # Fall back to an OS-assigned ephemeral port.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind((host, 0))
        return int(probe.getsockname()[1])


def resolve_broker_port(
    n8n_port: int,
    wb_port: int = DEFAULT_WB_PORT,
    *,
    requested: int | None = None,
    explicit: bool = True,
    host: str = LOOPBACK_HOST,
) -> int:
    """Resolve N8N_RUNNERS_BROKER_PORT, avoiding conflicts with existing 5678.

    Explicit --n8n-broker-port is honored as-is. Otherwise:
    - default n8n port 5678 keeps the default broker port 5679;
    - custom n8n port picks a free broker port (starting at 5679) so a running
      5678 instance's broker (5679) is never disturbed.
    """
    if requested is not None and (explicit or n8n_port == DEFAULT_N8N_PORT):
        broker_port = _validate_port(requested, "n8n Task Broker ")
        if broker_port == n8n_port:
            raise LauncherError(f"n8n Task Broker 端口不能与 n8n 端口相同（均为 {broker_port}）。")
        if broker_port == wb_port:
            raise LauncherError(f"n8n Task Broker 端口不能与工作台端口相同（均为 {broker_port}）。")
        return broker_port
    if n8n_port == DEFAULT_N8N_PORT:
        return DEFAULT_BROKER_PORT
    return find_free_port(
        start=DEFAULT_BROKER_PORT,
        avoid=(n8n_port, wb_port),
        host=host,
    )


def _inspect_workflow_file(path: Path, expected_id: str | None = None) -> dict:
    info: dict[str, object] = {
        "exists": path.is_file(),
        "validJson": False,
        "id": None,
        "idMatches": None,
        "error": None,
    }
    if not info["exists"]:
        return info
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        info["error"] = "不是有效 JSON"
        return info
    if not isinstance(data, dict) or not isinstance(data.get("nodes"), list):
        info["error"] = "缺少 nodes 数组"
        return info
    info["validJson"] = True
    workflow_id = data.get("id")
    if isinstance(workflow_id, str) and workflow_id.strip():
        info["id"] = workflow_id.strip()
    if expected_id is not None:
        info["idMatches"] = info["id"] == expected_id
        if not info["idMatches"]:
            info["error"] = f"ID 应为 {expected_id}（实际：{info['id'] or '未设置'}）"
    return info


def _port_state_label(state: str) -> str:
    return PORT_STATE_LABELS.get(state, state)


def _workbench_port_guidance(port: int, state: str, host: str = LOOPBACK_HOST) -> str:
    base = f"http://{host}:{port}"
    inspect_cmd = f"lsof -nP -iTCP:{port} -sTCP:LISTEN"
    if state == "healthy_researchflow":
        return (
            f"工作台端口 {host}:{port} 已有健康 ResearchFlow 实例在运行（首页与 /api/zotero/status 均正常）。"
            f"已保留该实例，不会重复启动或停止它；可直接访问 {base}/，或使用 --wb-port 指定其他端口。"
        )
    if state == "old_researchflow":
        return (
            f"工作台端口 {host}:{port} 被旧版 ResearchFlow 占用（首页 HTTP 200，但缺少 P4 /api/zotero/status 接口）。"
            f"请先确认进程归属且无活跃任务后再安全重启切换：{inspect_cmd}；curl -i {base}/api/zotero/status；"
            f"也可先用 --wb-port 在其他端口启动新版。"
        )
    if state == "empty_reply":
        return (
            f"工作台端口 {host}:{port} 已被占用，但 HTTP 返回空响应或连接断开（类似 curl (52)）。"
            f"请排查占用进程：{inspect_cmd}；curl -v {base}/；curl -v {base}/api/zotero/status 。"
            "确认归属并停止该进程后再启动，或改用 --wb-port。"
        )
    if state == "other_process":
        return (
            f"工作台端口 {host}:{port} 被其他非 ResearchFlow 程序占用。"
            f"请用 {inspect_cmd} 确认归属，释放端口或使用 --wb-port 指定空闲端口。"
        )
    return f"工作台端口 {host}:{port} 状态：{_port_state_label(state)}。"


def _n8n_port_guidance(port: int, state: str, host: str = LOOPBACK_HOST) -> str:
    base = f"http://{host}:{port}"
    inspect_cmd = f"lsof -nP -iTCP:{port} -sTCP:LISTEN"
    if state == "healthy_n8n":
        return (
            f"n8n 端口 {host}:{port} 已有健康 n8n 实例在运行（{base}/healthz 返回 200）。"
            "为避免干扰现有实例与数据目录，本次未启动新的 n8n；"
            "如需复用该实例可加 --skip-n8n 仅启动工作台，或使用 --n8n-port 指定独立端口启动隔离实例。"
        )
    if state == "other_process":
        return (
            f"n8n 端口 {host}:{port} 被其他程序占用（/healthz 未返回 200）。"
            f"请用 {inspect_cmd} 确认归属，释放端口或使用 --n8n-port 指定空闲端口。"
        )
    return f"n8n 端口 {host}:{port} 状态：{_port_state_label(state)}。"


def _read_log_tail(
    path: Path,
    *,
    max_bytes: int = 4096,
    max_lines: int = 4,
    max_chars: int = 400,
    secret_values: tuple[str, ...] = (),
) -> str:
    try:
        size = path.stat().st_size
        with path.open("rb") as handle:
            if size > max_bytes:
                handle.seek(size - max_bytes)
            raw = handle.read(max_bytes)
    except OSError:
        return ""
    text = raw.decode("utf-8", "replace")
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return ""
    tail = " | ".join(lines[-max_lines:])
    tail = _redact_text(tail, secret_values)
    if len(tail) > max_chars:
        tail = tail[-max_chars:]
    return tail


def _probe_n8n_version(n8n_bin: Path, root: Path) -> str | None:
    try:
        completed = subprocess.run(
            [str(n8n_bin), "--version"],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0:
        return None
    lines = [line.strip() for line in completed.stdout.splitlines() if line.strip()]
    return lines[-1] if lines else None


def load_or_create_webhook_token(
    n8n_dir: Path | str,
    *,
    env: Mapping[str, str] | None = None,
) -> str:
    """Return RESEARCHFLOW_WEBHOOK_TOKEN from env, or read/create <n8n_dir>/.webhook-token (0600)."""
    source_env = os.environ if env is None else env
    env_token = source_env.get("RESEARCHFLOW_WEBHOOK_TOKEN", "").strip()
    if env_token:
        return env_token

    target_dir = Path(n8n_dir)
    token_path = target_dir / ".webhook-token"
    if token_path.is_file():
        existing = token_path.read_text(encoding="utf-8").strip()
        if existing:
            mode = stat.S_IMODE(token_path.stat().st_mode)
            if mode != 0o600:
                os.chmod(token_path, 0o600)
            return existing

    target_dir.mkdir(parents=True, exist_ok=True)
    token = secrets.token_urlsafe(32)
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(token_path, flags, 0o600)
    try:
        os.chmod(token_path, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(token + "\n")
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        raise
    os.chmod(token_path, 0o600)
    return token


def build_n8n_env(
    n8n_dir: Path | str,
    n8n_port: int,
    token: str,
    *,
    base_env: Mapping[str, str] | None = None,
    wb_port: int = DEFAULT_WB_PORT,
    broker_port: int | None = None,
) -> dict[str, str]:
    """Build an isolated loopback-only environment for n8n without exposing LLM keys."""
    source_env = os.environ if base_env is None else base_env
    resolved_dir = str(Path(n8n_dir).resolve())
    resolved_broker = _validate_port(
        DEFAULT_BROKER_PORT if broker_port is None else broker_port,
        "n8n Task Broker ",
    )
    env: dict[str, str] = {}
    for key in SAFE_N8N_INHERITED_KEYS:
        if key in source_env:
            env[key] = source_env[key]
    env.setdefault("PATH", os.defpath)
    env.update(
        {
            "HOME": resolved_dir,
            "TMPDIR": resolved_dir,
            "N8N_USER_FOLDER": resolved_dir,
            "N8N_HOST": LOOPBACK_HOST,
            "N8N_LISTEN_ADDRESS": LOOPBACK_HOST,
            "N8N_PORT": str(n8n_port),
            "N8N_RUNNERS_BROKER_LISTEN_ADDRESS": LOOPBACK_HOST,
            "N8N_RUNNERS_BROKER_PORT": str(resolved_broker),
            "N8N_BLOCK_ENV_ACCESS_IN_NODE": "false",
            "RESEARCHFLOW_WEBHOOK_TOKEN": token,
            "RESEARCHFLOW_BACKEND_URL": f"http://{LOOPBACK_HOST}:{wb_port}",
            "N8N_DIAGNOSTICS_ENABLED": "false",
            "N8N_VERSION_NOTIFICATIONS_ENABLED": "false",
            "N8N_PERSONALIZATION_ENABLED": "false",
            "N8N_TEMPLATES_ENABLED": "false",
            "N8N_COMMUNITY_PACKAGES_ENABLED": "false",
            "N8N_LICENSE_AUTO_RENEW_ENABLED": "false",
            "NO_COLOR": "1",
        }
    )
    return env


def build_workbench_env(
    n8n_port: int,
    token: str,
    *,
    base_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Build environment for workbench/server.py sharing the local loopback webhook token."""
    source_env = os.environ if base_env is None else base_env
    env = dict(source_env)
    base_url = f"http://{LOOPBACK_HOST}:{n8n_port}"
    env.update(
        {
            "N8N_BASE_URL": base_url,
            "N8N_WEBHOOK_URL": f"{base_url}{WEBHOOK_PATH}",
            "RESEARCHFLOW_INDEX_WEBHOOK_URL": f"{base_url}/webhook/researchflow-index",
            "RESEARCHFLOW_EXTRACTION_WEBHOOK_URL": f"{base_url}/webhook/researchflow-extraction",
            "RESEARCHFLOW_COMPARISON_WEBHOOK_URL": f"{base_url}/webhook/researchflow-comparison",
            "RESEARCHFLOW_FULLTEXT_WEBHOOK_URL": f"{base_url}{FULLTEXT_WEBHOOK_PATH}",
            "RESEARCHFLOW_N8N_PORT": str(n8n_port),
            "RESEARCHFLOW_WEBHOOK_TOKEN": token,
            "PYTHONUNBUFFERED": "1",
        }
    )
    return env


def inspect_env(
    *,
    root: Path = ROOT,
    wb_port: int = DEFAULT_WB_PORT,
    n8n_port: int = DEFAULT_N8N_PORT,
    n8n_broker_port: int | None = None,
    data_dir: Path | None = None,
    n8n_dir: Path | None = None,
    env: Mapping[str, str] | None = None,
    env_file: Path | None = None,
    check_n8n_version: bool = True,
    skip_n8n: bool = False,
    probe_zotero: bool = True,
) -> dict:
    """Inspect local runtime requirements without reading or returning secret values."""
    root = Path(root).resolve()
    wb_port = _validate_port(wb_port, "工作台")
    n8n_port = _validate_port(n8n_port, "n8n ")
    process_env = os.environ if env is None else env
    resolved_env_file = env_file if env_file is not None else (root / ".env")
    resolved_data_dir = _resolve_path(data_dir if data_dir is not None else DEFAULT_DATA_DIR, root)
    resolved_n8n_dir = _resolve_path(n8n_dir if n8n_dir is not None else DEFAULT_N8N_DIR, root)

    if n8n_broker_port is None:
        if n8n_port == DEFAULT_N8N_PORT:
            broker_port = DEFAULT_BROKER_PORT
        else:
            broker_port = find_free_port(
                start=DEFAULT_BROKER_PORT,
                avoid=(n8n_port, wb_port),
            )
    else:
        broker_port = _validate_port(n8n_broker_port, "n8n Task Broker ")

    server_path = root / "workbench/server.py"
    n8n_bin = root / ".n8n-runtime/node_modules/.bin/n8n"
    workflow_path = root / "workflows/01b-screening-webhook.json"
    fulltext_workflow_path = root / "workflows/07-fulltext-sync.json"

    py_ok = sys.version_info >= (3, 9)
    server_exists = server_path.is_file()
    n8n_exists = n8n_bin.is_file() and os.access(n8n_bin, os.X_OK)
    n8n_version = _probe_n8n_version(n8n_bin, root) if (check_n8n_version and n8n_exists) else None
    workflow_exists = workflow_path.is_file()
    fulltext_workflow = _inspect_workflow_file(fulltext_workflow_path, FULLTEXT_WORKFLOW_ID)
    llm_status = _evaluate_llm_config(process_env, resolved_env_file)

    wb_state = classify_workbench_port(wb_port)
    wb_in_use = wb_state != "free"
    if skip_n8n:
        n8n_state = "skipped"
        n8n_in_use = False
    else:
        n8n_state = classify_n8n_port(n8n_port)
        n8n_in_use = n8n_state != "free"

    try:
        broker_in_use = _check_port_in_use(broker_port)
    except LauncherError:
        broker_in_use = False
    broker_state = "occupied" if broker_in_use else "free"
    if skip_n8n:
        broker_state = "skipped" if not broker_in_use else "occupied"

    if probe_zotero:
        try:
            zotero_status = probe_zotero_local()
        except Exception:  # pragma: no cover - defensive, probe must never block startup
            zotero_status = {
                "host": LOOPBACK_HOST,
                "port": ZOTERO_LOCAL_API_PORT,
                "online": False,
                "reachable": False,
                "statusCode": None,
                "apiEnabled": False,
                "apiVersion": None,
                "version": None,
                "errorKind": "no_response",
            }
    else:
        zotero_status = {
            "host": LOOPBACK_HOST,
            "port": ZOTERO_LOCAL_API_PORT,
            "online": False,
            "reachable": False,
            "statusCode": None,
            "apiEnabled": False,
            "apiVersion": None,
            "version": None,
            "errorKind": "skipped",
        }

    errors: list[str] = []
    warnings: list[str] = []

    if not py_ok:
        errors.append(f"Python 版本过低（当前 {sys.version.split()[0]}，需要 >= 3.9）。")
    if not server_exists:
        errors.append("缺少 workbench/server.py。")
    if not skip_n8n:
        if wb_port == n8n_port:
            errors.append(f"工作台与 n8n 端口不能相同（均为 {wb_port}）。")
        if broker_port in (n8n_port, wb_port):
            errors.append(
                f"n8n Task Broker 端口 {broker_port} 不能与 n8n/工作台端口相同。"
            )
        if not n8n_exists:
            errors.append("缺少可执行的 .n8n-runtime/node_modules/.bin/n8n。")
        if not workflow_exists:
            errors.append("缺少 workflows/01b-screening-webhook.json。")
        if fulltext_workflow["exists"]:
            if fulltext_workflow["error"]:
                errors.append(
                    "workflows/07-fulltext-sync.json 无效："
                    f"{fulltext_workflow['error']}。"
                )
        else:
            warnings.append(
                "缺少 workflows/07-fulltext-sync.json（P4 全文同步工作流不可用）。"
            )
        if n8n_state == "healthy_n8n":
            warnings.append(_n8n_port_guidance(n8n_port, n8n_state))
        elif n8n_state == "other_process":
            warnings.append(_n8n_port_guidance(n8n_port, n8n_state))
        if broker_in_use:
            warnings.append(
                f"n8n Task Broker 端口 {LOOPBACK_HOST}:{broker_port} 已被占用；"
                "请检查是否有其他 n8n/runner 实例，或使用 --n8n-broker-port 指定空闲端口。"
            )
    else:
        warnings.append("已指定 --skip-n8n：n8n 未启动，一键工作流不可用。")

    if wb_in_use:
        warnings.append(_workbench_port_guidance(wb_port, wb_state))
    if not llm_status["configured"]:
        warnings.append("真实 LLM 未完整配置（mock 模式可离线运行，live 模式不可用）。")
    if not zotero_status["online"]:
        if zotero_status.get("statusCode") == 403:
            warnings.append(
                "Zotero 本地 API 在线但未开启本地通信（可选：离线仍可用手工功能；如需联动请在 Zotero 设置中允许本地通信）。"
            )
        else:
            warnings.append(
                "Zotero 本地 API 未启动（可选：离线仍可用手工功能，不阻断启动）。"
            )

    return {
        "root": str(root),
        "python": {
            "version": sys.version.split()[0],
            "executable": sys.executable,
            "ok": py_ok,
        },
        "workbenchServer": {
            "path": "workbench/server.py",
            "exists": server_exists,
        },
        "dataDir": str(resolved_data_dir),
        "n8nDir": str(resolved_n8n_dir),
        "llm": llm_status,
        "n8n": {
            "path": ".n8n-runtime/node_modules/.bin/n8n",
            "exists": n8n_exists,
            "version": n8n_version,
            "skip": skip_n8n,
        },
        "workflow": {
            "path": "workflows/01b-screening-webhook.json",
            "exists": workflow_exists,
            "fulltext": {
                "path": "workflows/07-fulltext-sync.json",
                **fulltext_workflow,
            },
        },
        "ports": {
            "workbench": {
                "host": LOOPBACK_HOST,
                "port": wb_port,
                "inUse": wb_in_use,
                "state": wb_state,
                "classification": wb_state,
            },
            "n8n": {
                "host": LOOPBACK_HOST,
                "port": n8n_port,
                "inUse": n8n_in_use,
                "state": n8n_state,
                "classification": n8n_state,
                "brokerPort": broker_port,
                "brokerInUse": broker_in_use,
                "brokerState": broker_state,
            },
            "n8n_broker": {
                "host": LOOPBACK_HOST,
                "port": broker_port,
                "inUse": broker_in_use,
                "state": broker_state,
            },
        },
        "zotero": zotero_status,
        "token": {
            "envSet": bool(process_env.get("RESEARCHFLOW_WEBHOOK_TOKEN", "").strip()),
            "fileExists": (resolved_n8n_dir / ".webhook-token").is_file(),
        },
        "ok": len(errors) == 0,
        "errors": errors,
        "warnings": warnings,
    }


def format_env_report(report: Mapping[str, object]) -> str:
    py = report["python"]
    server = report["workbenchServer"]
    llm = report["llm"]
    n8n = report["n8n"]
    workflow = report["workflow"]
    ports = report["ports"]
    token = report["token"]
    report_root = Path(report.get("root", ROOT))

    def mark(ok: bool) -> str:
        return "OK" if ok else "缺失"

    lines = [
        "=== ResearchFlow 环境检查 ===",
        f"- Python：{py['version']} [{mark(py['ok'])}]",
        f"- 工作台服务：{server['path']} [{mark(server['exists'])}]",
    ]

    if llm["configured"]:
        lines.append(
            f"- 真实 LLM：已配置（来源：{llm['source']}，模型：{llm['model']}，主机：{llm['endpointHost']}，密钥已隐藏）"
        )
    else:
        host_note = llm["endpointHost"] or "未设置"
        model_note = llm["model"] or "未设置"
        reason = llm["error"] or "未配置"
        lines.append(
            f"- 真实 LLM：未配置（主机：{host_note}，模型：{model_note}，原因：{reason}）"
        )

    n8n_label = "跳过" if n8n["skip"] else mark(n8n["exists"])
    n8n_ver = f" v{n8n['version']}" if n8n["version"] else ""
    lines.append(f"- n8n 运行时：{n8n['path']}{n8n_ver} [{n8n_label}]")
    lines.append(f"- Webhook 工作流：{workflow['path']} [{mark(workflow['exists'])}]")
    fulltext = workflow.get("fulltext")
    if fulltext:
        if not fulltext.get("exists"):
            ft_label = "缺失"
        elif fulltext.get("error"):
            ft_label = f"无效：{fulltext['error']}"
        else:
            ft_label = "OK"
        ft_id = fulltext.get("id") or "未设置"
        lines.append(
            f"- P4 全文同步工作流：{fulltext['path']}（ID：{ft_id}）[{ft_label}]"
        )

    wb_port = ports["workbench"]
    wb_state = wb_port.get("state") or ("other_process" if wb_port.get("inUse") else "free")
    lines.append(
        f"- 工作台端口：{wb_port['host']}:{wb_port['port']} [{_port_state_label(wb_state)}]"
    )
    n8n_port = ports["n8n"]
    if n8n["skip"]:
        lines.append(
            f"- n8n 端口：{n8n_port['host']}:{n8n_port['port']} [已跳过]"
        )
    else:
        n8n_state = n8n_port.get("state") or ("other_process" if n8n_port.get("inUse") else "free")
        lines.append(
            f"- n8n 端口：{n8n_port['host']}:{n8n_port['port']} [{_port_state_label(n8n_state)}]"
        )
    broker = ports.get("n8n_broker")
    if broker:
        broker_state = broker.get("state") or ("occupied" if broker.get("inUse") else "free")
        lines.append(
            f"- n8n Task Broker 端口：{broker['host']}:{broker['port']} [{_port_state_label(broker_state)}]"
        )

    zotero = report.get("zotero")
    if zotero:
        if zotero.get("statusCode") == 403:
            lines.append(
                "- Zotero 本地 API：在线但本地通信未开启（可选：离线仍可用手工功能）"
            )
        elif zotero.get("online"):
            version = zotero.get("version") or "未知"
            api_version = zotero.get("apiVersion") or "未知"
            lines.append(
                f"- Zotero 本地 API：在线（Zotero {version}，API v{api_version}；仅探测状态与版本，不读取题录）"
            )
        else:
            lines.append(
                "- Zotero 本地 API：未启动（可选：离线仍可用手工功能，不阻断启动）"
            )

    token_state = (
        "环境变量已设置（值已隐藏）"
        if token["envSet"]
        else ("令牌文件已存在（值已隐藏）" if token["fileExists"] else "首次启动时将自动生成（chmod 600）")
    )
    lines.append(f"- Webhook 令牌：{token_state}")
    p2_venv = report_root / ".venv-p2/bin/python"
    p2_model = report_root / ".venv-p2/models"
    if p2_venv.is_file():
        model_note = "已缓存本地向量模型" if p2_model.is_dir() and any(p2_model.rglob("*.onnx")) else "未缓存向量模型（将降级关键词）"
        lines.append(f"- P2 全文知识库：.venv-p2 [OK]（{model_note}）")
    else:
        lines.append("- P2 全文知识库：未安装 .venv-p2（可运行 python3 -m venv .venv-p2 && .venv-p2/bin/pip install -r requirements-p2.txt）")
    index_wf = report_root / "workflows/03-index.json"
    lines.append(f"- P2 索引工作流：workflows/03-index.json [{mark(index_wf.is_file())}]")

    for warn in report["warnings"]:
        lines.append(f"[提示] {warn}")
    for err in report["errors"]:
        lines.append(f"[错误] {err}")

    lines.append(f"检查结果：{'通过' if report['ok'] else '存在缺失项'}")
    return "\n".join(lines)


def _run_n8n_cli(
    n8n_bin: Path,
    args: list[str],
    n8n_dir: Path,
    n8n_env: Mapping[str, str],
    *,
    runner=subprocess.run,
    timeout: int = 120,
    secret_values: tuple[str, ...] = (),
) -> subprocess.CompletedProcess:
    completed = runner(
        [str(n8n_bin), *args],
        cwd=n8n_dir,
        env=dict(n8n_env),
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if completed.returncode != 0:
        detail = _redact_text((completed.stderr or completed.stdout or "").strip(), secret_values)
        detail = detail.splitlines()[-1][:200] if detail else ""
        suffix = f"：{detail}" if detail else ""
        raise LauncherError(f"n8n {args[0]} 执行失败（退出码 {completed.returncode}）{suffix}")
    return completed


def import_and_activate_workflow(
    n8n_bin: Path,
    workflow_path: Path,
    n8n_dir: Path,
    n8n_env: Mapping[str, str],
    *,
    runner=subprocess.run,
    timeout: int = 120,
) -> str:
    """Import workflows/01b-screening-webhook.json with a stable ID and publish it in n8n 2.50.x."""
    n8n_dir.mkdir(parents=True, exist_ok=True)
    token = n8n_env.get("RESEARCHFLOW_WEBHOOK_TOKEN", "")
    secrets_tuple = (token,) if token else ()

    try:
        raw_workflow = json.loads(workflow_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise LauncherError(f"工作流文件不是有效 JSON：{workflow_path}（{exc}）") from None
    if not isinstance(raw_workflow, dict) or not isinstance(raw_workflow.get("nodes"), list):
        raise LauncherError(f"工作流文件格式无效：{workflow_path}")

    workflow_id = raw_workflow.get("id")
    if not (isinstance(workflow_id, str) and WORKFLOW_ID_RE.fullmatch(workflow_id)):
        workflow_id = DEFAULT_WORKFLOW_ID
        raw_workflow["id"] = workflow_id

    with TemporaryDirectory(prefix="rf-n8n-import-") as tmp:
        staged = Path(tmp) / workflow_path.name
        staged.write_text(json.dumps(raw_workflow, ensure_ascii=False), encoding="utf-8")

        _run_n8n_cli(
            n8n_bin,
            ["import:workflow", f"--input={staged}"],
            n8n_dir,
            n8n_env,
            runner=runner,
            timeout=timeout,
            secret_values=secrets_tuple,
        )

    # n8n 2.50.18 deactivates workflows on import by default and deprecates update:workflow;
    # publish:workflow --id=<id> activates the current version cleanly.
    _run_n8n_cli(
        n8n_bin,
        ["publish:workflow", f"--id={workflow_id}"],
        n8n_dir,
        n8n_env,
        runner=runner,
        timeout=timeout,
        secret_values=secrets_tuple,
    )

    listing = _run_n8n_cli(
        n8n_bin,
        ["list:workflow", "--active=true", "--onlyId"],
        n8n_dir,
        n8n_env,
        runner=runner,
        timeout=timeout,
        secret_values=secrets_tuple,
    )
    active_ids = {line.strip() for line in (listing.stdout or "").splitlines() if line.strip()}
    if workflow_id not in active_ids:
        raise LauncherError(f"工作流 {workflow_id} 发布后未出现在激活列表中，请检查 n8n 状态。")
    return workflow_id


def _http_get_status(url: str, timeout: float = 2.0) -> int | None:
    try:
        with _get_opener().open(url, timeout=timeout) as response:
            return int(response.status)
    except urllib.error.HTTPError as exc:
        code = int(exc.code)
        exc.close()
        return code
    except (OSError, ValueError):
        return None


class _ShutdownRequested(Exception):
    """Raised internally when SIGINT/SIGTERM asks the launcher to stop."""


def wait_for_n8n_health(
    n8n_port: int,
    proc: subprocess.Popen,
    *,
    timeout: float = N8N_HEALTH_TIMEOUT,
    poll_interval: float = 0.25,
    status_fn=_http_get_status,
    should_stop=None,
) -> None:
    """Wait until n8n /healthz returns 200 and /healthz/readiness is ready (or 404 on older n8n)."""
    base_url = f"http://{LOOPBACK_HOST}:{n8n_port}"
    healthz_url = f"{base_url}/healthz"
    readiness_url = f"{base_url}/healthz/readiness"
    deadline = time.monotonic() + timeout

    while time.monotonic() < deadline:
        if should_stop is not None and should_stop():
            raise _ShutdownRequested()
        exit_code = proc.poll()
        if exit_code is not None:
            raise LauncherError(f"n8n 进程提前退出（退出码 {exit_code}）。")

        if status_fn(healthz_url) == 200:
            readiness = status_fn(readiness_url)
            if readiness in (200, 404):
                return
        time.sleep(poll_interval)

    raise LauncherError(f"等待 n8n 就绪超时（{timeout:.0f}s）：{healthz_url} 未返回 200。")


def validate_n8n_webhooks(
    n8n_port: int,
    webhook_paths: list[str] | tuple[str, ...],
    *,
    timeout: float = 5.0,
    wait_timeout: float = 15.0,
    poll_interval: float = 0.5,
) -> list[str]:
    """Verify each published webhook is registered (non-404) without triggering work.

    n8n 2.50.x can return 200 on /healthz/readiness ~0.5-3s before finishing
    workflow dependency indexing and registering webhook routes, so retry 404
    responses up to wait_timeout before failing.
    """
    verified: list[str] = []
    body = b"{}"
    deadline = time.monotonic() + max(0.0, wait_timeout)
    for path in webhook_paths:
        url = f"http://{LOOPBACK_HOST}:{n8n_port}{path}"
        while True:
            status, _headers, _text, error_kind = _http_request(
                "POST",
                url,
                body=body,
                headers={"Content-Type": "application/json", "Accept": "application/json"},
                timeout=timeout,
                max_body=4096,
            )
            if status is not None and status != 404:
                verified.append(path)
                break
            if time.monotonic() >= deadline:
                if status is None:
                    raise LauncherError(
                        f"校验 Webhook 失败：{url} 无 HTTP 响应（{error_kind or 'no_response'}）。"
                    )
                raise LauncherError(
                    f"Webhook 未注册：{path}（HTTP 404）。请检查对应工作流是否已发布并激活。"
                )
            time.sleep(poll_interval)
    return verified


def wait_for_workbench_ready(
    wb_port: int,
    proc: subprocess.Popen,
    *,
    timeout: float = WORKBENCH_HEALTH_TIMEOUT,
    poll_interval: float = 0.25,
    should_stop=None,
) -> dict:
    """Wait until GET / returns the ResearchFlow page and GET /api/zotero/status is valid JSON."""
    base_url = f"http://{LOOPBACK_HOST}:{wb_port}"
    deadline = time.monotonic() + timeout
    last_state = "无响应"
    while time.monotonic() < deadline:
        if should_stop is not None and should_stop():
            raise _ShutdownRequested()
        exit_code = proc.poll()
        if exit_code is not None:
            raise LauncherError(f"科研工作台进程提前退出（退出码 {exit_code}）。")

        status, _headers, body, error_kind = _http_request(
            "GET",
            f"{base_url}/",
            headers={"Accept": "text/html,application/xhtml+xml"},
            timeout=2.0,
        )
        if status is None:
            last_state = f"首页无响应（{error_kind or 'no_response'}）"
        elif status != 200:
            last_state = f"首页返回 HTTP {status}"
        elif not body.strip() or not _looks_like_researchflow_page(body):
            last_state = "首页内容不是 ResearchFlow 页面"
        else:
            api_status, _api_headers, api_body, api_error = _http_request(
                "GET",
                f"{base_url}/api/zotero/status",
                headers={"Accept": "application/json"},
                timeout=2.0,
            )
            if api_error is None and api_status == 200:
                try:
                    payload = json.loads(api_body)
                except (TypeError, ValueError):
                    last_state = "/api/zotero/status 返回非 JSON"
                else:
                    if isinstance(payload, dict) and "serviceOnline" in payload:
                        return payload
                    last_state = "/api/zotero/status 缺少 serviceOnline"
            else:
                last_state = f"/api/zotero/status 返回 HTTP {api_status}（{api_error or 'error'}）"
        time.sleep(poll_interval)

    raise LauncherError(
        f"等待科研工作台就绪超时（{timeout:.0f}s）：{base_url}/（最后状态：{last_state}）。"
    )


def _terminate_process(proc: subprocess.Popen | None, label: str, timeout: float = 8.0) -> None:
    if proc is None or proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    except OSError:
        try:
            proc.terminate()
        except OSError:
            return

    try:
        proc.wait(timeout=timeout)
        return
    except subprocess.TimeoutExpired:
        print(f"[停止] {label} 未在 {timeout:.0f}s 内退出，正在强制结束...", flush=True)

    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        return
    except OSError:
        try:
            proc.kill()
        except OSError:
            return
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass


def _open_n8n_log(n8n_dir: Path):
    n8n_dir.mkdir(parents=True, exist_ok=True)
    log_path = n8n_dir / "n8n.log"
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
    fd = os.open(log_path, flags, 0o600)
    os.chmod(log_path, 0o600)
    return os.fdopen(fd, "ab"), log_path


def _resolve_python_executable() -> str:
    homebrew = Path("/opt/homebrew/bin/python3")
    if homebrew.is_file() and os.access(homebrew, os.X_OK):
        return str(homebrew)
    return sys.executable or shutil.which("python3") or "python3"


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    parser = argparse.ArgumentParser(description="统一启动 ResearchFlow（n8n + 本地科研工作台）")
    parser.add_argument("--wb-port", type=int, default=DEFAULT_WB_PORT, help="工作台端口（默认 8765）")
    parser.add_argument("--n8n-port", type=int, default=DEFAULT_N8N_PORT, help="n8n 端口（默认 5678）")
    parser.add_argument(
        "--n8n-broker-port",
        type=int,
        default=DEFAULT_BROKER_PORT,
        help="n8n Task Broker 端口（默认 5679；--n8n-port 非 5678 且未显式指定时自动选择空闲端口）",
    )
    parser.add_argument("--data-dir", type=Path, default=DEFAULT_DATA_DIR, help="工作台数据目录")
    parser.add_argument("--n8n-dir", type=Path, default=DEFAULT_N8N_DIR, help="n8n 隔离数据目录")
    parser.add_argument("--open", action="store_true", help="启动并校验就绪后打开浏览器")
    parser.add_argument("--check-only", action="store_true", help="仅只读检查环境，不启动服务或写文件")
    parser.add_argument("--skip-n8n", action="store_true", help="跳过启动 n8n（一键工作流将不可用）")
    args = parser.parse_args(raw_argv)
    args.n8n_broker_port_explicit = any(
        item == "--n8n-broker-port" or item.startswith("--n8n-broker-port=")
        for item in raw_argv
    )
    return args


def main(argv: list[str] | None = None) -> int:
    try:
        args = parse_args(argv)
        wb_port = _validate_port(args.wb_port, "工作台")
        n8n_port = _validate_port(args.n8n_port, "n8n ")
        broker_port = resolve_broker_port(
            n8n_port,
            wb_port,
            requested=args.n8n_broker_port,
            explicit=getattr(args, "n8n_broker_port_explicit", True),
        )
    except LauncherError as exc:
        print(f"[错误] {exc}", file=sys.stderr, flush=True)
        return 2

    data_dir = _resolve_path(args.data_dir, ROOT)
    n8n_dir = _resolve_path(args.n8n_dir, ROOT)

    if not args.check_only:
        print("[1/4] 环境自检", flush=True)
    report = inspect_env(
        root=ROOT,
        wb_port=wb_port,
        n8n_port=n8n_port,
        n8n_broker_port=broker_port,
        data_dir=data_dir,
        n8n_dir=n8n_dir,
        skip_n8n=args.skip_n8n,
    )
    print(format_env_report(report), flush=True)

    if args.check_only:
        return 0 if report["ok"] else 1

    if not report["ok"]:
        return 1

    wb_state = report["ports"]["workbench"]["state"]
    if wb_state != "free":
        print(
            f"[错误] {_workbench_port_guidance(wb_port, wb_state)}",
            file=sys.stderr,
            flush=True,
        )
        return 1
    if not args.skip_n8n:
        n8n_state = report["ports"]["n8n"]["state"]
        if n8n_state != "free":
            print(
                f"[错误] {_n8n_port_guidance(n8n_port, n8n_state)}",
                file=sys.stderr,
                flush=True,
            )
            return 1
        broker_info = report["ports"]["n8n_broker"]
        if broker_info["inUse"]:
            print(
                f"[错误] n8n Task Broker 端口 {LOOPBACK_HOST}:{broker_port} 已被占用。"
                "请释放该端口，或使用 --n8n-broker-port 指定空闲端口。",
                file=sys.stderr,
                flush=True,
            )
            return 1

    try:
        token = load_or_create_webhook_token(n8n_dir)
    except OSError as exc:
        print(f"[错误] 无法准备 Webhook 令牌：{exc}", file=sys.stderr, flush=True)
        return 1

    n8n_proc: subprocess.Popen | None = None
    wb_proc: subprocess.Popen | None = None
    n8n_log = None
    wb_log = None
    wb_log_dir: TemporaryDirectory | None = None
    wb_log_path: Path | None = None
    log_path: Path | None = None
    shutdown_requested = False

    def _handle_signal(signum, _frame):
        nonlocal shutdown_requested
        if not shutdown_requested:
            shutdown_requested = True
            sig_name = signal.Signals(signum).name
            print(f"\n[停止] 收到 {sig_name}，正在清理子进程...", flush=True)

    prev_sigint = signal.signal(signal.SIGINT, _handle_signal)
    prev_sigterm = signal.signal(signal.SIGTERM, _handle_signal)

    try:
        published: list[tuple[str, str, str, str]] = []
        if args.skip_n8n:
            print("[2/4] 已跳过工作流发布（--skip-n8n）", flush=True)
            print("[3/4] 已跳过 n8n 启动（--skip-n8n）", flush=True)
            print("[警示] n8n 未启动，一键工作流不可用", flush=True)
        else:
            n8n_bin = ROOT / ".n8n-runtime/node_modules/.bin/n8n"
            n8n_env = build_n8n_env(
                n8n_dir,
                n8n_port,
                token,
                wb_port=wb_port,
                broker_port=broker_port,
            )

            print("[2/4] 发布工作流（01b/03/04/05/06/07）", flush=True)
            for label, rel_path, required, webhook_path in WORKFLOW_SPECS:
                if shutdown_requested:
                    raise _ShutdownRequested()
                workflow_path = ROOT / rel_path
                if not workflow_path.is_file():
                    if required:
                        raise LauncherError(f"缺少工作流文件：{rel_path}")
                    print(f"[跳过] 未找到可选工作流：{rel_path}", flush=True)
                    continue
                workflow_id = import_and_activate_workflow(n8n_bin, workflow_path, n8n_dir, n8n_env)
                published.append((label, rel_path, workflow_id, webhook_path))
                print(f"[发布] {label}：{workflow_id}（{rel_path}）", flush=True)

            if shutdown_requested:
                raise _ShutdownRequested()

            print(
                f"[3/4] 等待 n8n 就绪并校验 Webhook"
                f"（{LOOPBACK_HOST}:{n8n_port}，Task Broker 端口 {broker_port}）",
                flush=True,
            )
            n8n_log, log_path = _open_n8n_log(n8n_dir)
            n8n_proc = subprocess.Popen(
                [str(n8n_bin), "start"],
                cwd=n8n_dir,
                env=n8n_env,
                stdout=n8n_log,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            try:
                wait_for_n8n_health(
                    n8n_port,
                    n8n_proc,
                    timeout=N8N_HEALTH_TIMEOUT,
                    should_stop=lambda: shutdown_requested,
                )
                validate_n8n_webhooks(
                    n8n_port,
                    [item[3] for item in published],
                )
            except LauncherError as exc:
                tail = _read_log_tail(log_path, secret_values=(token,))
                detail = f" 最近日志：{tail}" if tail else ""
                raise LauncherError(
                    f"n8n 启动就绪失败：{exc}（日志：{log_path}）{detail}。"
                    "请检查日志，或使用 --skip-n8n 仅启动工作台本地模式。"
                ) from None
            print(
                f"[就绪] n8n 已就绪并通过 Webhook 校验（{len(published)} 个工作流）："
                f"http://{LOOPBACK_HOST}:{n8n_port}（日志：{log_path}）",
                flush=True,
            )

        if shutdown_requested:
            raise _ShutdownRequested()

        print(
            f"[4/4] 启动工作台并校验首页与 /api/zotero/status"
            f"（{LOOPBACK_HOST}:{wb_port}）",
            flush=True,
        )
        p2_venv = ROOT / ".venv-p2/bin/python"
        python_exe = str(p2_venv) if p2_venv.is_file() else _resolve_python_executable()
        wb_cmd = [
            python_exe,
            str(ROOT / "workbench/server.py"),
            "--port",
            str(wb_port),
            "--data-dir",
            str(data_dir),
        ]
        wb_env = build_workbench_env(n8n_port, token)

        wb_log_dir = TemporaryDirectory(prefix="rf-wb-log-")
        wb_log_path = Path(wb_log_dir.name) / "workbench.log"
        wb_log = open(wb_log_path, "ab")
        wb_proc = subprocess.Popen(
            wb_cmd,
            cwd=ROOT,
            env=wb_env,
            stdout=wb_log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        try:
            wait_for_workbench_ready(
                wb_port,
                wb_proc,
                timeout=WORKBENCH_HEALTH_TIMEOUT,
                should_stop=lambda: shutdown_requested,
            )
        except LauncherError as exc:
            tail = _read_log_tail(wb_log_path, secret_values=(token,))
            detail = f" 最近日志：{tail}" if tail else ""
            raise LauncherError(f"科研工作台启动失败：{exc}{detail}") from None

        final_url = f"http://{LOOPBACK_HOST}:{wb_port}/"
        print(
            f"[就绪] 科研工作台首页 GET / 200 且 /api/zotero/status 合法 JSON 校验通过：{final_url}",
            flush=True,
        )
        if args.open:
            try:
                webbrowser.open(final_url)
            except Exception:
                pass

        n8n_active = n8n_proc is not None
        while not shutdown_requested:
            wb_code = wb_proc.poll()
            if wb_code is not None:
                if wb_code == 0:
                    print("[退出] 科研工作台已正常退出。", flush=True)
                    return 0
                tail = (
                    _read_log_tail(wb_log_path, secret_values=(token,))
                    if wb_log_path is not None
                    else ""
                )
                detail = f" 最近日志：{tail}" if tail else ""
                print(
                    f"[错误] 科研工作台异常退出（退出码 {wb_code}）。{detail}",
                    file=sys.stderr,
                    flush=True,
                )
                return wb_code if wb_code > 0 else 1

            if n8n_active and n8n_proc is not None:
                n8n_code = n8n_proc.poll()
                if n8n_code is not None:
                    n8n_active = False
                    log_note = f"（日志：{log_path}）" if log_path is not None else ""
                    print(
                        f"[错误] n8n 进程异常退出（退出码 {n8n_code}）{log_note}。"
                        "工作台仍可继续以本地模式运行；如需恢复一键工作流，请检查 n8n 后重启启动器"
                        "（或使用 --skip-n8n 仅启动工作台本地模式）。",
                        file=sys.stderr,
                        flush=True,
                    )

            time.sleep(0.25)

        return 0
    except _ShutdownRequested:
        return 0
    except LauncherError as exc:
        print(f"[错误] {_redact_text(str(exc), (token,))}", file=sys.stderr, flush=True)
        return 1
    except KeyboardInterrupt:
        print("\n[停止] 收到中断信号，正在清理子进程...", flush=True)
        return 130
    except Exception as exc:  # noqa: BLE001 - startup must clean up and redact
        message = _redact_text(f"{type(exc).__name__}: {exc}", (token,))
        print(f"[错误] 启动异常：{message}", file=sys.stderr, flush=True)
        return 1
    finally:
        _terminate_process(wb_proc, "科研工作台")
        _terminate_process(n8n_proc, "n8n")
        if n8n_log is not None:
            try:
                n8n_log.close()
            except OSError:
                pass
        if wb_log is not None:
            try:
                wb_log.close()
            except OSError:
                pass
        if wb_log_dir is not None:
            try:
                wb_log_dir.cleanup()
            except OSError:
                pass
        signal.signal(signal.SIGINT, prev_sigint)
        signal.signal(signal.SIGTERM, prev_sigterm)


if __name__ == "__main__":
    raise SystemExit(main())
