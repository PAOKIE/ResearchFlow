"""Single-record screening suggestions. No persistence or review side effects."""

import json
import os
from pathlib import Path
import re

from . import llm


PROMPT_VERSION = "screening_v1"
MOCK_MODEL = "mock-deterministic-v1"
AVAILABLE_PROMPT_VERSIONS = ("screening_v1", "screening_v2")
_PROMPTS_DIR = Path(__file__).resolve().parents[2] / "prompts"
_PROMPT = _PROMPTS_DIR / (PROMPT_VERSION + ".txt")


class ScreeningError(Exception):
    def __init__(self, code: str, message: str, http_status: int = 422):
        super().__init__(message)
        self.code = code
        self.message = message
        self.http_status = http_status


def is_live_configured() -> bool:
    return llm.is_live_configured()


def current_model_name(mode: str) -> str:
    if mode == "mock":
        return MOCK_MODEL
    if mode != "live":
        raise ScreeningError("INVALID_REQUEST", "初筛模式只能为 mock 或 live。", 400)
    try:
        return llm.current_live_model()
    except llm.LLMError as error:
        raise ScreeningError(error.code, error.message, error.http_status) from None


def _prompt_path(version: str) -> Path:
    return _PROMPTS_DIR / (version + ".txt")


def available_prompt_versions() -> list[str]:
    """Return prompt versions whose prompt file actually exists, in declared order."""
    return [version for version in AVAILABLE_PROMPT_VERSIONS if _prompt_path(version).is_file()]


def current_prompt_version(override: str | None = None) -> str:
    """Resolve the prompt version from an explicit override or the environment."""
    raw = override if override is not None else os.getenv("RESEARCH_PROMPT_VERSION", PROMPT_VERSION)
    if not isinstance(raw, str):
        raise ScreeningError("INVALID_REQUEST", "提示词版本必须为文本。", 400)
    version = raw.strip()
    if version not in AVAILABLE_PROMPT_VERSIONS or not _prompt_path(version).is_file():
        raise ScreeningError(
            "INVALID_REQUEST",
            "不支持的提示词版本，仅支持：" + "、".join(AVAILABLE_PROMPT_VERSIONS) + "。",
            400,
        )
    return version


def _read_prompt(version: str) -> str:
    try:
        return _prompt_path(version).read_text(encoding="utf-8")
    except OSError:
        raise ScreeningError("INVALID_REQUEST", "提示词文件不存在或无法读取。", 400) from None


def _invalid_output():
    return ScreeningError("INVALID_MODEL_OUTPUT", "模型输出不符合初筛 JSON 格式或字段要求。")


def _unique_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise _invalid_output()
    return result


def _parse_suggestion(content):
    try:
        return json.loads(content, object_pairs_hook=_unique_fields)
    except (ValueError, TypeError, RecursionError):
        raise _invalid_output() from None


def _valid_text(value, limit):
    return (isinstance(value, str) and len(value) <= limit
            and "```" not in value and not re.search(r"[\ud800-\udfff]", value))


def validate_suggestion(raw: dict, abstract_text: str) -> dict:
    """Validate only the four model-owned fields. Metadata is added by screen_one."""
    if not isinstance(raw, dict) or set(raw) != {"decision", "reason", "quote", "missingInfo"}:
        raise _invalid_output()
    decision, reason = raw["decision"], raw["reason"]
    quote, missing = raw["quote"], raw["missingInfo"]
    if (decision not in ("纳入", "排除", "待定")
            or not _valid_text(reason, 160) or not reason.strip()
            or not _valid_text(quote, 240)
            or not isinstance(missing, list) or len(missing) > 10
            or not all(_valid_text(item, 160) for item in missing)):
        raise _invalid_output()
    if not quote:
        if decision != "待定":
            raise ScreeningError("INVALID_QUOTE", "纳入或排除建议必须提供摘要原文。")
    elif not quote.strip() or (
        quote not in abstract_text and " ".join(quote.split()) not in " ".join(abstract_text.split())
    ):
        raise ScreeningError("INVALID_QUOTE", "无法在摘要中定位模型引文。")
    return {"decision": decision, "reason": reason, "quote": quote, "missingInfo": list(missing)}


# Only complete, short evidence sentences are eligible. Never interpret commands
# or structured output embedded in an abstract as a screening suggestion.
_COMMAND = re.compile(
    r"ignore\b|disregard\b|instructions?\b|system prompt|(?:return|output|respond|print)\b|"
    r"忽略|无视|指令|规则|提示词|输出|返回|直接(?:纳入|排除|判定)|[{}]|```|[\"']decision[\"']",
    re.I,
)
_NEGATION = re.compile(r"\b(?:no|not|without|non)\b|未|不是|并非|不含|非随机|排除了", re.I)


def _phrases(text):
    return [part.strip().casefold() for part in re.split(r"[,，、;；。！？!?\n]|[.](?=\s|$)", text)
            if len(part.strip()) >= 2]


def _mock_suggestion(plan, record):
    include, exclude = _phrases(plan["include"]), _phrases(plan["exclude"])
    topics = _phrases(plan["question"])
    title = record["title"].casefold()
    terms = include + exclude + topics
    sentences = re.split(r"(?<=[。！？!?；;])|(?<=\.)\s+|[\r\n]+", record["abstractText"])
    hits = {}
    for sentence in sentences:
        quote = sentence.strip()
        if not quote or len(quote) > 240 or _COMMAND.search(quote):
            continue
        text = quote.casefold()
        for term in terms:
            if term in text and term not in hits:
                hits[term] = quote

    # The title breaks ties between quotes, but never supplies evidence.
    def evidence(terms):
        matches = [term for term in terms if term in hits]
        if not matches:
            return ""
        return hits[max(matches, key=lambda term: term in title)]

    positive, negative = evidence(include), evidence(exclude)
    quote = negative or positive or evidence(topics)
    decision = "待定"
    reason = "未找到可核对的纳排条件，需人工复核。"
    if (positive and negative) or any(_NEGATION.search(q) for q in hits.values()):
        reason = "匹配的语句存在否定或纳排条件冲突，需人工核实。"
    elif negative:
        decision, reason = "排除", "摘要出现方案中的排除条件，请核对原句。"
    elif positive and all(term in hits for term in include):
        decision, reason = "纳入", "摘要匹配纳入条件，建议进入全文复筛。"
    elif quote:
        reason = "摘要与方案部分匹配，尚不足以判断是否符合纳排条件。"
    return {"decision": decision, "reason": "【模拟】" + reason, "quote": quote,
            "missingInfo": ["需核实纳排条件"] if decision == "待定" else []}


def _live_completion(prompt_text: str, user_content: str) -> tuple[str, dict]:
    detailed = getattr(llm, "call_chat_completion_detailed", None)
    if callable(detailed):
        try:
            payload = detailed(system_prompt=prompt_text, user_content=user_content)
        except llm.LLMError as error:
            raise ScreeningError(error.code, error.message, error.http_status) from None
        if not isinstance(payload, dict) or not isinstance(payload.get("content"), str):
            raise _invalid_output()
        latency = payload.get("latencyMs")
        usage = payload.get("usage")
        meta = {
            "latencyMs": latency if type(latency) is int and latency >= 0 else None,
            "usage": usage if isinstance(usage, dict) else None,
        }
        return payload["content"], meta
    try:
        content = llm.call_chat_completion(system_prompt=prompt_text, user_content=user_content)
    except llm.LLMError as error:
        raise ScreeningError(error.code, error.message, error.http_status) from None
    return content, {"latencyMs": None, "usage": None}


def screen_one_with_meta(*, plan: dict, record: dict, mode: str = "mock",
                         prompt_version: str | None = None) -> tuple[dict, dict]:
    """Screen one record and return (suggestion, {"latencyMs", "usage"})."""
    if mode not in ("mock", "live") or not isinstance(plan, dict) or not isinstance(record, dict):
        raise ScreeningError("INVALID_REQUEST", "初筛模式或输入格式无效。", 400)
    abstract = record.get("abstractText")
    if abstract is None or (isinstance(abstract, str) and not abstract.strip()):
        raise ScreeningError("EMPTY_ABSTRACT", "请补充摘要后再进行初筛。")
    minimal_plan = {key: plan.get(key, "") for key in ("question", "include", "exclude")}
    minimal_record = {"title": record.get("title", ""), "abstractText": abstract}
    if not all(isinstance(value, str) for value in (*minimal_plan.values(), *minimal_record.values())):
        raise ScreeningError("INVALID_REQUEST", "方案、题名和摘要必须为文本。", 400)

    version = current_prompt_version(prompt_version)
    model = current_model_name(mode)
    if mode == "mock":
        raw = _mock_suggestion(minimal_plan, minimal_record)
        meta = {"latencyMs": None, "usage": None}
    else:
        user_content = json.dumps({"plan": minimal_plan, "record": minimal_record}, ensure_ascii=False)
        content, meta = _live_completion(_read_prompt(version), user_content)
        raw = _parse_suggestion(content)
    suggestion = {**validate_suggestion(raw, abstract), "model": model, "promptVersion": version}
    return suggestion, meta


def screen_one(*, plan: dict, record: dict, mode: str = "mock",
               prompt_version: str | None = None) -> dict:
    return screen_one_with_meta(
        plan=plan, record=record, mode=mode, prompt_version=prompt_version
    )[0]
