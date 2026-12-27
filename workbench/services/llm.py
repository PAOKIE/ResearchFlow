"""Standard-library client for a server-configured Chat Completions endpoint."""

from __future__ import annotations

import errno
import http.client
import json
import math
import os
import socket
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit


_MAX_RESPONSE_BYTES = 1024 * 1024


class LLMError(Exception):
    def __init__(self, code, message, http_status=503, retryable=False):
        super().__init__(message)
        self.code = code
        self.message = message
        self.http_status = http_status
        self.retryable = retryable


def _endpoint_parts(url):
    parts = urlsplit(url)
    if (parts.scheme not in ("http", "https") or not parts.hostname
            or any(char.isspace() or not char.isprintable() for char in url)
            or "\\" in parts.netloc or parts.port == 0):
        raise ValueError
    return parts


def safe_endpoint_host() -> str | None:
    try:
        return _endpoint_parts(os.getenv("RESEARCH_LLM_BASE_URL", "").strip()).hostname
    except ValueError:
        return None


def load_llm_config(*, base_url=None, model=None, api_key=None, timeout=None, max_retries=None,
                    temperature=None):
    def setting(value, name, default=""):
        return os.getenv("RESEARCH_LLM_" + name, default) if value is None else value

    url = setting(base_url, "BASE_URL").strip()
    model = setting(model, "MODEL").strip()
    key = setting(api_key, "API_KEY").strip()
    if not (url and model and key):
        raise LLMError(
            "LLM_NOT_CONFIGURED",
            "未配置真实模型环境变量（RESEARCH_LLM_BASE_URL / RESEARCH_LLM_MODEL / RESEARCH_LLM_API_KEY）。",
            http_status=503, retryable=False,
        )
    try:
        parts = _endpoint_parts(url)
        if (parts.username is not None or parts.fragment
                or not key.isascii() or not key.isprintable()):
            raise ValueError
        seconds = float(setting(timeout, "TIMEOUT", "30"))
        retries = int(str(setting(max_retries, "MAX_RETRIES", "2")))
        temp = float(setting(temperature, "TEMPERATURE", "0.0"))
        if (not math.isfinite(seconds) or seconds <= 0 or not 0 <= retries <= 10
                or isinstance(temperature, bool) or not 0 <= temp <= 2):
            raise ValueError
    except (ValueError, TypeError, OverflowError):
        # Raise outside the handler so even __context__ contains no configuration data.
        parts = None
    if parts is None:
        raise LLMError("LLM_NOT_CONFIGURED", "模型地址、密钥、超时、重试次数或温度配置无效。")
    path = parts.path.rstrip("/")
    if not path.endswith("/chat/completions"):
        path += "/chat/completions"
    return dict(base_url=parts._replace(path=path).geturl(), model=model, api_key=key,
                timeout=seconds, max_retries=retries, temperature=temp)


def is_live_configured() -> bool:
    try:
        load_llm_config()
    except LLMError:
        return False
    return True


def current_live_model() -> str:
    return load_llm_config()["model"]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    # Never forward the bearer token or research material to a redirect target.
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def parse_usage(payload) -> dict | None:
    usage = payload.get("usage") if isinstance(payload, dict) else None
    keys = ("prompt_tokens", "completion_tokens", "total_tokens")
    if not isinstance(usage, dict) or any(type(usage.get(k)) is not int or usage[k] < 0 for k in keys):
        return None
    return {"promptTokens": usage["prompt_tokens"], "completionTokens": usage["completion_tokens"],
            "totalTokens": usage["total_tokens"]}


def _extract_completion(body):
    try:
        payload = json.loads(body.decode("utf-8"))
        choices = payload["choices"]
        if not isinstance(choices, list):
            raise ValueError
        content = choices[0]["message"]["content"]
        if isinstance(content, list):
            if not all(isinstance(part, dict) and part.get("type") == "text"
                       and isinstance(part.get("text"), str) for part in content):
                raise ValueError
            content = "".join(part["text"] for part in content)
        if not isinstance(content, str) or not content.strip():
            raise ValueError
        return content, parse_usage(payload)
    except (ValueError, TypeError, KeyError, IndexError, RecursionError):
        pass
    raise LLMError("INVALID_MODEL_OUTPUT", "模型响应缺少有效的文本内容。", 422)


def _network_error(error):
    if isinstance(error, urllib.error.URLError):
        error = error.reason
    if isinstance(error, (TimeoutError, socket.timeout)) or getattr(error, "errno", None) == errno.ETIMEDOUT:
        return LLMError("LLM_TIMEOUT", "模型调用超时，请稍后重试。", retryable=True)
    temporary = isinstance(error, (ConnectionError, http.client.IncompleteRead)) or (
        getattr(error, "errno", None) in {
            socket.EAI_AGAIN, errno.ENETUNREACH, errno.EHOSTUNREACH, errno.ENETDOWN,
        }
    )
    return LLMError("LLM_UNAVAILABLE", "无法连接模型服务，请检查网络和模型地址。", retryable=temporary)


def _request_once(opener, request, timeout):
    try:
        with opener.open(request, timeout=timeout) as response:
            body = response.read(_MAX_RESPONSE_BYTES + 1)
            if len(body) > _MAX_RESPONSE_BYTES:
                raise LLMError("INVALID_MODEL_OUTPUT", "模型响应超过大小限制。", 422)
            return _extract_completion(body)
    except urllib.error.HTTPError as error:
        error.close()
        if error.code == 429:
            failure = LLMError("LLM_RATE_LIMITED", "模型服务限流，请稍后重试。", retryable=True)
        elif 500 <= error.code < 600:
            failure = LLMError("LLM_UNAVAILABLE", "模型服务暂不可用，请稍后重试。", retryable=True)
        else:
            failure = LLMError("LLM_HTTP_ERROR", "模型服务拒绝请求，请检查地址、模型名称及凭据。")
    except (OSError, http.client.HTTPException, ValueError, OverflowError) as error:
        failure = _network_error(error)
    raise failure


def call_chat_completion_detailed(*, system_prompt, user_content, base_url=None, model=None,
                                  api_key=None, timeout=None, max_retries=None, temperature=None,
                                  sleeper=time.sleep) -> dict:
    config = load_llm_config(base_url=base_url, model=model, api_key=api_key,
                             timeout=timeout, max_retries=max_retries, temperature=temperature)
    body = {
        "model": config["model"],
        "temperature": config["temperature"],
        "stream": False,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_content},
        ],
    }
    request = urllib.request.Request(
        config["base_url"], data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": "Bearer " + config["api_key"]},
        method="POST",
    )
    opener = urllib.request.build_opener(_NoRedirect)
    started = time.monotonic()
    for attempt in range(config["max_retries"] + 1):
        try:
            content, usage = _request_once(opener, request, config["timeout"])
            return {"content": content, "model": config["model"], "usage": usage,
                    "latencyMs": int((time.monotonic() - started) * 1000)}
        except LLMError as error:
            if not error.retryable or attempt == config["max_retries"]:
                raise
        sleeper(min(0.25 * 2 ** attempt, 4.0))


def call_chat_completion(*, system_prompt, user_content, base_url=None, model=None,
                         api_key=None, timeout=None, max_retries=None, temperature=None,
                         sleeper=time.sleep) -> str:
    return call_chat_completion_detailed(
        system_prompt=system_prompt, user_content=user_content, base_url=base_url, model=model,
        api_key=api_key, timeout=timeout, max_retries=max_retries, temperature=temperature, sleeper=sleeper,
    )["content"]
