"""Local-only n8n webhook orchestrator with strict loopback and token boundaries."""

from __future__ import annotations

from datetime import datetime, timezone
import http.client
import json
import math
import os
import urllib.error
import urllib.request
from urllib.parse import urlsplit


DEFAULT_BASE_URL = "http://127.0.0.1:5678"
DEFAULT_WEBHOOK_URL = "http://127.0.0.1:5678/webhook/researchflow-screen"
DEFAULT_TIMEOUT_SECONDS = 5.0
HEALTH_TIMEOUT_SECONDS = 2.0
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

WORKFLOW_ERRORS = {
    "INVALID_WEBHOOK_HOST": "Webhook 地址仅允许本机回环地址（127.0.0.1 / localhost / ::1）。",
    "N8N_TOKEN_MISSING": "缺少 Webhook 鉴权令牌（RESEARCHFLOW_WEBHOOK_TOKEN）。",
    "N8N_UNAVAILABLE": "n8n 服务未启动或不可达。",
    "N8N_AUTH_FAILED": "n8n Webhook 鉴权失败，请检查服务间令牌配置。",
    "N8N_WEBHOOK_NOT_ACTIVE": "n8n Webhook 工作流未激活或路径不存在。",
    "N8N_TRIGGER_FAILED": "触发 n8n Webhook 失败。",
}


class OrchestratorError(Exception):
    def __init__(self, code: str, message: str | None = None, http_status: int = 503):
        text = message or WORKFLOW_ERRORS.get(code, WORKFLOW_ERRORS["N8N_UNAVAILABLE"])
        super().__init__(text)
        self.code = code
        self.message = text
        self.http_status = http_status


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    # Never forward the webhook token or task metadata to a redirect target.
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def validate_loopback_url(url: str):
    """Validate that a URL uses http/https and points strictly to loopback."""
    if (not isinstance(url, str) or not url
            or any(char.isspace() or not char.isprintable() for char in url)):
        raise OrchestratorError("INVALID_WEBHOOK_HOST", http_status=400)
    parts = urlsplit(url)
    hostname = parts.hostname.lower() if parts.hostname else ""
    try:
        port = parts.port
    except ValueError:
        port = 0
    if (parts.scheme not in ("http", "https")
            or hostname not in LOOPBACK_HOSTS
            or "\\" in parts.netloc
            or parts.username is not None
            or parts.password is not None
            or parts.fragment
            or port == 0):
        raise OrchestratorError("INVALID_WEBHOOK_HOST", http_status=400)
    return parts


def _safe_host_port(parts) -> str:
    hostname = parts.hostname.lower()
    if ":" in hostname:
        hostname = f"[{hostname}]"
    try:
        port = parts.port
    except ValueError:
        port = None
    return f"{hostname}:{port}" if port is not None else hostname


def _parse_timeout(raw, default: float = DEFAULT_TIMEOUT_SECONDS) -> float:
    if raw is None or raw == "":
        return default
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(value) or value <= 0:
        return default
    return value


def _is_valid_token(token: str) -> bool:
    return bool(token) and token.isascii() and token.isprintable()


def _build_local_opener():
    # Bypass system proxies so loopback calls stay strictly on 127.0.0.1/localhost/::1.
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)


def _default_health_check(url: str, timeout: float = HEALTH_TIMEOUT_SECONDS) -> bool:
    request = urllib.request.Request(url, method="GET")
    opener = _build_local_opener()
    try:
        with opener.open(request, timeout=timeout) as response:
            response.read(256)
            return 200 <= response.status < 300
    except urllib.error.HTTPError as error:
        error.close()
        return False
    except (urllib.error.URLError, OSError, http.client.HTTPException, ValueError):
        return False


def _default_trigger_post(webhook_url: str, payload: dict, headers: dict, timeout: float) -> dict:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        webhook_url,
        data=body,
        headers={"Content-Type": "application/json", **headers},
        method="POST",
    )
    opener = _build_local_opener()
    failure = None
    try:
        with opener.open(request, timeout=timeout) as response:
            response.read(1024)
            status_code = response.status
            if 200 <= status_code < 300:
                return {"ok": True, "status": status_code}
            if status_code in (401, 403):
                failure = OrchestratorError("N8N_AUTH_FAILED", http_status=503)
            elif status_code == 404:
                failure = OrchestratorError("N8N_WEBHOOK_NOT_ACTIVE", http_status=503)
            else:
                failure = OrchestratorError("N8N_UNAVAILABLE", http_status=503)
    except urllib.error.HTTPError as error:
        status_code = error.code
        error.close()
        if status_code in (401, 403):
            failure = OrchestratorError("N8N_AUTH_FAILED", http_status=503)
        elif status_code == 404:
            failure = OrchestratorError("N8N_WEBHOOK_NOT_ACTIVE", http_status=503)
        else:
            failure = OrchestratorError("N8N_UNAVAILABLE", http_status=503)
    except (urllib.error.URLError, OSError, http.client.HTTPException, ValueError):
        failure = OrchestratorError("N8N_UNAVAILABLE", http_status=503)
    # Raise outside the handler so exception context cannot leak headers or tokens.
    raise failure


class WorkflowOrchestrator:
    """Read-only health probe and authenticated loopback webhook trigger for n8n."""

    def __init__(self, *, health_fn=None, trigger_fn=None, base_url=None, webhook_url=None,
                 token=None, timeout=None):
        self._health_fn = health_fn
        self._trigger_fn = trigger_fn
        self._base_url = base_url
        self._webhook_url = webhook_url
        self._token = token
        self._timeout = timeout

    def _get_base_url(self) -> str:
        return (os.getenv("N8N_BASE_URL", DEFAULT_BASE_URL) if self._base_url is None else self._base_url).strip()

    def _get_webhook_url(self) -> str:
        return (
            os.getenv("N8N_WEBHOOK_URL", DEFAULT_WEBHOOK_URL) if self._webhook_url is None else self._webhook_url
        ).strip()

    def _get_token(self) -> str:
        raw = os.getenv("RESEARCHFLOW_WEBHOOK_TOKEN", "") if self._token is None else self._token
        return raw.strip() if isinstance(raw, str) else ""

    def _get_timeout(self) -> float:
        raw = os.getenv("N8N_WORKFLOW_TIMEOUT", "") if self._timeout is None else self._timeout
        return _parse_timeout(raw, DEFAULT_TIMEOUT_SECONDS)

    def workflow_status(self, *, check_health: bool = True) -> dict:
        base_url = self._get_base_url()
        webhook_url = self._get_webhook_url()
        token = self._get_token()

        webhook_host = None
        webhook_path = None
        webhook_configured = False
        error_code = None
        error = None

        try:
            webhook_parts = validate_loopback_url(webhook_url)
            webhook_host = _safe_host_port(webhook_parts)
            webhook_path = webhook_parts.path or "/"
            if _is_valid_token(token):
                webhook_configured = True
            else:
                error_code = "N8N_TOKEN_MISSING"
                error = WORKFLOW_ERRORS["N8N_TOKEN_MISSING"]
        except OrchestratorError as exc:
            error_code = exc.code
            error = exc.message

        n8n_reachable = False
        if check_health:
            try:
                base_parts = validate_loopback_url(base_url)
            except OrchestratorError as exc:
                if error_code is None:
                    error_code = exc.code
                    error = exc.message
            else:
                health_url = f"{base_parts.scheme}://{_safe_host_port(base_parts)}{base_parts.path.rstrip('/')}/healthz"
                probe = self._health_fn or _default_health_check
                try:
                    n8n_reachable = bool(probe(url=health_url, timeout=HEALTH_TIMEOUT_SECONDS))
                except Exception:
                    n8n_reachable = False
                if not n8n_reachable and error_code is None:
                    error_code = "N8N_UNAVAILABLE"
                    error = WORKFLOW_ERRORS["N8N_UNAVAILABLE"]

        return {
            "n8nReachable": n8n_reachable,
            "webhookConfigured": webhook_configured,
            "webhookHost": webhook_host,
            "webhookPath": webhook_path,
            "triggerMode": "n8n_webhook",
            "errorCode": error_code,
            "error": error,
            "checkedAt": _now_iso(),
        }

    def trigger_webhook(self, *, task_id: str, project_id: str, mode: str,
                        callback_base_url: str) -> dict:
        webhook_url = self._get_webhook_url()
        validate_loopback_url(webhook_url)
        validate_loopback_url(callback_base_url)

        token = self._get_token()
        if not _is_valid_token(token):
            raise OrchestratorError("N8N_AUTH_FAILED", WORKFLOW_ERRORS["N8N_TOKEN_MISSING"], http_status=503)

        payload = {
            "taskId": task_id,
            "projectId": project_id,
            "mode": mode,
            "callbackBaseUrl": callback_base_url,
        }
        headers = {"X-ResearchFlow-Token": token}
        timeout = self._get_timeout()
        sender = self._trigger_fn or _default_trigger_post

        failure = None
        try:
            result = sender(webhook_url=webhook_url, payload=payload, headers=headers, timeout=timeout)
        except OrchestratorError as exc:
            failure = exc
        except Exception:
            failure = OrchestratorError("N8N_UNAVAILABLE", http_status=503)
        if failure is not None:
            raise failure
        if isinstance(result, dict):
            return {"ok": bool(result.get("ok", True)), "status": result.get("status", 200)}
        return {"ok": True, "status": 200}


def workflow_status(*, check_health: bool = True, health_fn=None) -> dict:
    return WorkflowOrchestrator(health_fn=health_fn).workflow_status(check_health=check_health)


def trigger_webhook(*, task_id: str, project_id: str, mode: str, callback_base_url: str,
                    trigger_fn=None) -> dict:
    return WorkflowOrchestrator(trigger_fn=trigger_fn).trigger_webhook(
        task_id=task_id, project_id=project_id, mode=mode, callback_base_url=callback_base_url,
    )
