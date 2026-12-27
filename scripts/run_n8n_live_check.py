#!/usr/bin/env python3
"""Run the screening workflow in disposable local workbench and n8n instances."""

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
from http.client import HTTPConnection, HTTPException
import json
import os
from pathlib import Path
import re
import signal
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
import time

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = ROOT / "workflows/01-screening.json"
DEMO = ROOT / "examples/screening_demo/screening_demo_backup.json"
N8N = ROOT / ".n8n-runtime/node_modules/.bin/n8n"
VERSION = "2.50.18"
HOST = "127.0.0.1"
COUNTS = ("total", "screen", "queued", "running", "suggested", "needsAbstract",
          "fulltextReview", "failed", "skipped", "modelCalls", "cacheHits")
SECRET = re.compile(
    r"(?<![a-z0-9])sk-[a-z0-9._~-]+|bearer\s+\S+|(?:api[_ -]?key|authorization|token|password)\s*[:=]\s*\S+"
    r"|(?:https?|file)://\S+|(?:/(?:users|home|root|private|var|tmp|volumes)/|~/|[a-z]:[\\/]|\\\\)\S*",
    re.I,
)


class CheckError(Exception):
    """Only supply fixed, non-sensitive diagnostics."""


class SafeParser(argparse.ArgumentParser):
    def error(self, message):
        super().error(redact(message))


def redact(value):
    if isinstance(value, str):
        if re.fullmatch(r"http://127\.0\.0\.1:[0-9]{1,5}", value):
            return value
        return SECRET.sub("[REDACTED]", value)
    if isinstance(value, list):
        return [redact(v) for v in value]
    if isinstance(value, dict):
        return {redact(k): redact(v) for k, v in value.items()
                if not re.search(r"api[_ -]?key|authorization|password|token$|secret", k, re.I)}
    return value


def safe_path(path):
    # Reject literal protected paths before even resolving their components.
    if protected(path.absolute()):
        raise CheckError("拒绝访问 outputs/、本地数据目录或凭据文件。")
    resolved = path.resolve()
    if protected(resolved):
        raise CheckError("拒绝访问 outputs/、本地数据目录或凭据文件。")
    return resolved


def protected(path):
    return any(p.casefold() in {"outputs", ".data", ".n8n-data", ".env"} for p in path.parts)


def read_project(path):
    backup = json.loads(path.read_text(encoding="utf-8"))
    project = backup.get("project", {})
    if (backup.get("format") != "research-workbench" or backup.get("version") != 1
            or project.get("demo") is not True or not isinstance(project.get("screening"), list)):
        raise CheckError("仅接受 research-workbench v1 合成演示备份（demo=true）。")
    return project


def assignments(workflow):
    node, = [n for n in workflow["nodes"] if n["name"] == "设置运行参数"]
    return node["parameters"]["assignments"]["assignments"]


def write_copy(folder, base_url, project_id, request_id, mode):
    workflow = json.loads(TEMPLATE.read_text(encoding="utf-8"))
    params = {"baseUrl": base_url, "projectId": project_id, "requestId": request_id, "mode": mode}
    fields = assignments(workflow)
    if len(fields) != 4 or {f["name"] for f in fields} != params.keys():
        raise CheckError("工作流参数与契约不符。")
    for field in fields:
        field["value"] = params[field["name"]]
    path = folder / "01-screening.json"
    path.write_text(json.dumps(workflow, ensure_ascii=False), encoding="utf-8")
    actual = {f["name"]: f["value"] for f in assignments(json.loads(path.read_text(encoding="utf-8")))}
    if actual != params:
        raise CheckError("临时工作流参数校验失败。")
    return path, actual


def free_port():
    with socket.socket() as sock:
        try:
            sock.bind((HOST, 0))
        except OSError:
            raise CheckError("无法绑定本机回环端口，请检查运行环境权限。") from None
        return sock.getsockname()[1]


def api(port, path, body=None):
    # Direct loopback connections only. No proxy discovery or redirect following.
    conn = HTTPConnection(HOST, port, timeout=5)
    try:
        data = None if body is None else json.dumps(body, ensure_ascii=False).encode()
        conn.request("GET" if body is None else "POST", path, data, {"Content-Type": "application/json"})
        response = conn.getresponse()
        if path == "/api/llm/status" and response.status == 404:
            return {}
        if response.status not in (200, 201):
            raise CheckError(f"工作台 HTTP 请求失败（{response.status}）。")
        return json.load(response)
    finally:
        conn.close()


def offline_server(port, folder, model="", prompt=""):
    """Start the real HTTP handlers without invoking server.main's dotenv loader."""
    from workbench.server import WorkbenchServer

    def deny_inference(**kwargs):
        raise RuntimeError("cache miss during offline verification")

    options = {}
    if model:
        # Keep the original live cache identity, but never fall back to a provider.
        options = dict(screener=deny_inference, model_name_fn=lambda mode: model,
                       prompt_version_fn=lambda: prompt, is_live_configured_fn=lambda: True)
    with WorkbenchServer(int(port), Path(folder), **options) as server:
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


@contextmanager
def workbench(port, folder, *, live=False, cache_identity=None):
    command = [sys.executable, "-B"]
    if live:
        command += [str(ROOT / "workbench/server.py"), "--port", str(port), "--data-dir", str(folder)]
        env = dict(os.environ, RESEARCH_LLM_MAX_RETRIES="0")
    else:
        command += ["-c", "import sys; from scripts.run_n8n_live_check import offline_server; "
                    "offline_server(*sys.argv[1:])", str(port), str(folder)]
        if cache_identity:
            command += list(cache_identity)
        env = {"PATH": os.defpath, "HOME": str(folder), "PYTHONUTF8": "1"}
        if "RESEARCH_PROMPT_VERSION" in os.environ:
            env["RESEARCH_PROMPT_VERSION"] = os.environ["RESEARCH_PROMPT_VERSION"]
    with subprocess.Popen(command, cwd=ROOT, env=env, stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL, start_new_session=True) as proc:
        try:
            deadline = time.monotonic() + 15
            while proc.poll() is None and time.monotonic() < deadline:
                try:
                    api(port, "/api/projects")
                    break
                except (OSError, HTTPException):
                    time.sleep(0.1)
            else:
                raise CheckError("临时工作台启动失败，请检查本机端口权限。")
            yield
        finally:
            if proc.poll() is None:
                proc.send_signal(signal.SIGINT)
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()


def n8n(folder, *args):
    env = {
        "PATH": os.environ.get("PATH", os.defpath), "HOME": str(folder), "TMPDIR": str(folder),
        "N8N_USER_FOLDER": str(folder), "N8N_HOST": HOST, "N8N_LISTEN_ADDRESS": HOST,
        "N8N_RUNNERS_BROKER_LISTEN_ADDRESS": HOST, "N8N_DIAGNOSTICS_ENABLED": "false",
        "N8N_PERSONALIZATION_ENABLED": "false", "N8N_VERSION_NOTIFICATIONS_ENABLED": "false",
        "N8N_TEMPLATES_ENABLED": "false", "N8N_COMMUNITY_PACKAGES_ENABLED": "false",
        "N8N_LICENSE_AUTO_RENEW_ENABLED": "false", "NO_COLOR": "1",
    }
    if args[0] == "execute":
        env["N8N_RUNNERS_BROKER_PORT"] = str(free_port())
    with subprocess.Popen([str(N8N), *args], cwd=folder, env=env, start_new_session=True,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
        try:
            stdout, _ = proc.communicate(timeout=900 if args[0] == "execute" else 120)
        finally:
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
        if proc.returncode:
            raise CheckError(f"n8n {args[0]} 执行失败（退出码 {proc.returncode}）。")
    return stdout.decode("utf-8", "replace")


def import_copy(folder, path, previous=None):
    n8n(folder, "import:workflow", f"--input={path}")
    listing = n8n(folder, "list:workflow", "--onlyId")
    ids = {line.strip() for line in listing.splitlines() if re.fullmatch(r"[A-Za-z0-9_-]{16}", line.strip())}
    ids.discard(previous)
    if len(ids) != 1:
        raise CheckError("无法唯一识别新导入的工作流。")
    return ids.pop()


def execution_data(raw):
    # Some CLI versions print diagnostics before or after --rawOutput JSON.
    for match in re.finditer(r"(?m)^[ \t]*\{", raw):
        try:
            obj, _ = json.JSONDecoder().raw_decode(raw, match.end() - 1)
        except ValueError:
            continue
        if not isinstance(obj.get("data"), dict):
            continue
        result = obj["data"].get("resultData", {})
        if "runData" in result and not result.get("error"):
            return result["runData"]
    raise CheckError("未取得有效的 n8n 执行结果。")


def execute(folder, workflow_id, port, project_id, request_id, mode):
    runs = execution_data(n8n(folder, "execute", f"--id={workflow_id}", "--rawOutput"))
    summary, = runs["汇总查询任务"]
    task_id = summary["data"]["main"][0][0]["json"]["taskId"]
    if not re.fullmatch("[0-9a-f]{32}", task_id):
        raise CheckError("汇总节点未返回有效任务 ID。")
    task = api(port, "/api/tasks/" + task_id)
    if (task["taskId"], task["projectId"], task["requestId"], task["mode"]) != (
            task_id, project_id, request_id, mode):
        raise CheckError("工作流返回了其他批次。")
    return task, len(runs.get("调用单篇初筛", []))


def numeric_fields(data, names):
    return {k: data[k] for k in names if type(data.get(k)) is int and data[k] >= 0}


def usage(data):
    if not isinstance(data, dict):
        return None
    return numeric_fields(data, ("promptTokens", "completionTokens", "totalTokens", "reportedItems")) or None


def item_report(item, task):
    suggestion = item.get("suggestion") or {}
    quote = suggestion.get("quote")
    normalized = " ".join((quote or "").split())
    abstract = " ".join(item.get("abstractText", "").split())
    return {
        "reportId": item["reportId"], "route": item["route"], "status": item["status"],
        "decision": suggestion.get("decision"), "reason": suggestion.get("reason"), "quote": quote,
        "quoteLocatable": bool(normalized and normalized in abstract),
        "missingInfo": suggestion.get("missingInfo", []), "errorCode": item.get("errorCode"),
        "cacheHit": item.get("cacheHit"), "latencyMs": item.get("latencyMs"),
        "usage": usage(item.get("usage")), "model": suggestion.get("model", task.get("model")),
        "promptVersion": suggestion.get("promptVersion", task.get("promptVersion")),
    }


def reuse_result(first, again, processed):
    counts = numeric_fields(again["counts"], COUNTS)
    before = first["counts"]
    delta = {k: counts[k] - before[k] if k in counts and k in before else None
             for k in ("modelCalls", "cacheHits")}
    same = first["taskId"] == again["taskId"]
    unchanged = first["items"] == again["items"] and before == again["counts"]
    return {"passed": same and unchanged and processed == 0 and again["status"] == "completed"
            and all(v == 0 for v in delta.values()),
            "sameTask": same, "itemsAndCountsUnchanged": unchanged, "processCalls": processed,
            "counts": counts, "delta": delta}


def cache_result(first, cached, processed):
    counts = numeric_fields(cached["counts"], COUNTS)
    screened = [i for i in cached["items"] if i["route"] == "screen"]
    passed = (first["taskId"] != cached["taskId"] and first["requestId"] != cached["requestId"]
              and cached["status"] == "completed" and counts.get("modelCalls") == 0
              and counts.get("cacheHits") == counts.get("suggested") == processed == len(screened) == 5
              and all(i.get("cacheHit") is True and i["status"] == "suggested" for i in screened))
    return {"passed": passed, "requestId": cached["requestId"], "counts": counts,
            "processCalls": processed, "usage": usage(cached.get("usage"))}


def run(args, tmp, project):
    wb, nfolder = tmp / "wb-data", tmp / "n8n-data"
    wb.mkdir()
    nfolder.mkdir()
    started = datetime.now(timezone.utc).isoformat(timespec="seconds")
    if args.dry_run:
        _, params = write_copy(tmp, "http://127.0.0.1:18765", "0" * 32, args.request_id, args.mode)
        return {"dryRun": True, "parameters": params, "executedAt": started}, True

    version = n8n(nfolder, "--version").strip()
    if version != VERSION:
        raise CheckError("需要本地 n8n 2.50.18。")
    port = free_port()
    base = f"http://{HOST}:{port}"
    with workbench(port, wb, live=args.mode == "live"):
        status = api(port, "/api/llm/status")
        if args.mode == "live" and status.get("configured") is False:
            raise CheckError("工作台未配置真实模型，已停止。")
        project_id = api(port, "/api/projects", project)["id"]
        path, _ = write_copy(tmp, base, project_id, args.request_id, args.mode)
        workflow_id = import_copy(nfolder, path)
        try:
            task, processed = execute(nfolder, workflow_id, port, project_id, args.request_id, args.mode)
        except (CheckError, OSError, HTTPException, subprocess.SubprocessError, ValueError, KeyError,
                IndexError, TypeError, AttributeError):
            # CLI output can be lost after paid calls. Recover read-only evidence, never retry.
            tasks = api(port, "/api/tasks?projectId=" + project_id)["tasks"]
            matching = [t for t in tasks if t["requestId"] == args.request_id and t["mode"] == args.mode]
            if len(matching) != 1:
                raise
            task = api(port, "/api/tasks/" + matching[0]["taskId"])
            processed = None

    counts = numeric_fields(task["counts"], COUNTS)
    report = {
        "executedAt": started, "n8nVersion": version, "mode": args.mode,
        "model": task.get("model") or status.get("model"),
        "promptVersion": task.get("promptVersion") or status.get("promptVersion"),
        "requestId": args.request_id, "taskStatus": task["status"], "counts": counts,
        "processCalls": processed, "usage": usage(task.get("usage")),
        "idempotencyCheck": None, "cacheCheck": None,
        "items": [item_report(item, task) for item in task["items"]],
    }
    if processed is None:
        report["checkError"] = "N8N_EXECUTION_UNVERIFIED"
        return report, False
    ok = (task["status"] == "completed" and counts.get("screen") == counts.get("suggested") == processed)
    if args.backup.resolve() == DEMO:
        expected = json.loads(DEMO.with_name("expected_counts.json").read_text(encoding="utf-8"))
        ok &= all(counts.get(k) == v for k, v in expected["completedCounts"].items())
        ok &= counts.get("modelCalls", 5) == 5 and counts.get("cacheHits", 0) == 0
    if not (args.reuse_check or args.cache_check):
        return report, ok
    if not ok:
        report["checkError"] = "INITIAL_TASK_INCOMPLETE"
        return report, False
    # Reopen the same disposable database offline. A miss cannot spend live quota.
    try:
        identity = (task["model"], task["promptVersion"]) if args.mode == "live" else None
        with workbench(port, wb, cache_identity=identity):
            if args.reuse_check:
                again, calls = execute(nfolder, workflow_id, port, project_id, args.request_id, args.mode)
                report["idempotencyCheck"] = reuse_result(task, again, calls)
                ok &= report["idempotencyCheck"]["passed"]
            if args.cache_check:
                new_id = args.request_id[:122] + "-cache"
                if new_id == args.request_id:
                    new_id = args.request_id[:122] + "-again"
                path, _ = write_copy(tmp, base, project_id, new_id, args.mode)
                new_workflow = import_copy(nfolder, path, workflow_id)
                cached, calls = execute(nfolder, new_workflow, port, project_id, new_id, args.mode)
                report["cacheCheck"] = cache_result(task, cached, calls)
                ok &= report["cacheCheck"]["passed"]
    except (CheckError, OSError, HTTPException, subprocess.SubprocessError, ValueError, KeyError,
            IndexError, TypeError, AttributeError):
        report["checkError"] = "OFFLINE_CHECK_FAILED"
        ok = False
    return report, ok


def main(argv=None):
    parser = SafeParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--mode", choices=("mock", "live"), default="mock")
    parser.add_argument("--confirm-live", action="store_true")
    parser.add_argument("--backup", type=Path, default=DEMO)
    parser.add_argument("--request-id")
    parser.add_argument("--reuse-check", action="store_true")
    parser.add_argument("--cache-check", action="store_true")
    parser.add_argument("--out", type=Path)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    if args.mode == "live" and not args.confirm_live:
        parser.error("--mode live 需要显式 --confirm-live")
    if args.request_id is None:
        args.request_id = f"p05-check-{args.mode}-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    if not re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", args.request_id):
        parser.error("requestId 格式无效")
    try:
        backup = safe_path(args.backup)
        out = safe_path(args.out) if args.out else None
        if out:
            if out.exists() or args.out.is_symlink():
                raise CheckError("--out 必须是新文件，禁止覆盖已有文件。")
            out.parent.mkdir(parents=True, exist_ok=True)
        project = read_project(backup)
        with TemporaryDirectory(prefix="rf-n8n-") as temp:
            report, ok = run(args, Path(temp), project)
        encoded = json.dumps(redact(report), ensure_ascii=False, indent=2)
        if out:
            try:
                with out.open("x", encoding="utf-8") as stream:
                    stream.write(encoded + "\n")
            except OSError:
                print(encoded)
                raise CheckError("写入失败，已将脱敏报告输出到标准输出。") from None
        else:
            print(encoded)
        return 0 if ok else 1
    except CheckError as exc:
        print(str(exc), file=sys.stderr)
    except (OSError, HTTPException, subprocess.SubprocessError, ValueError, KeyError, TypeError,
            IndexError, AttributeError):
        print("联调失败，请检查输入、运行时、端口权限及接口格式。原始日志已隐藏。", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
