"""Research question -> structured search strategy (offline mock or confirmed live LLM)."""

from __future__ import annotations

import json
import re

from workbench.services import llm
from workbench.services.tasks import ApiError


PROMPT_VERSION = "search_strategy_v1"
MOCK_MODEL = "mock-deterministic-v1"
LIST_FIELDS = ("objects", "methods", "scenarios", "metrics", "include", "exclude",
               "keywordsZh", "keywordsEn", "synonyms")
TEXT_FIELDS = ("queryEn", "queryZh")
STRATEGY_FIELDS = (*LIST_FIELDS, *TEXT_FIELDS)
PLAN_KEYS = ("question", "population", "intervention", "comparison", "outcomes", "terms",
             "include", "exclude")

# (zh term, en term, category) — longest terms first for deterministic segmentation.
DOMAIN_TERMS = (
    ("随机对照试验", "randomized controlled trial", "methods"),
    ("微机电系统", "MEMS", "objects"),
    ("差压传感器", "differential pressure sensor", "objects"),
    ("压力传感器", "pressure sensor", "objects"),
    ("温度补偿", "temperature compensation", "methods"),
    ("温度漂移", "temperature drift", "metrics"),
    ("机器学习", "machine learning", "methods"),
    ("深度学习", "deep learning", "methods"),
    ("神经网络", "neural network", "methods"),
    ("系统综述", "systematic review", "methods"),
    ("荟萃分析", "meta-analysis", "methods"),
    ("随机试验", "randomized trial", "methods"),
    ("宽温区", "wide temperature range", "scenarios"),
    ("工业现场", "industrial field", "scenarios"),
    ("有限元", "finite element", "methods"),
    ("传感器", "sensor", "objects"),
    ("成年人", "adults", "objects"),
    ("患者", "patients", "objects"),
    ("灵敏度", "sensitivity", "metrics"),
    ("非线性", "nonlinearity", "metrics"),
    ("重复性", "repeatability", "metrics"),
    ("高精度", "high accuracy", "metrics"),
    ("精度", "accuracy", "metrics"),
    ("误差", "error", "metrics"),
    ("迟滞", "hysteresis", "metrics"),
    ("漂移", "drift", "metrics"),
    ("校准", "calibration", "methods"),
    ("补偿", "compensation", "methods"),
    ("仿真", "simulation", "methods"),
    ("回归", "regression", "methods"),
    ("高温", "high temperature", "scenarios"),
    ("低温", "low temperature", "scenarios"),
    ("临床", "clinical", "scenarios"),
)
EN_CATEGORY = {
    "randomized controlled trial": "methods", "machine learning": "methods",
    "deep learning": "methods", "neural network": "methods", "temperature compensation": "methods",
    "systematic review": "methods", "meta-analysis": "methods", "finite element": "methods",
    "randomized": "methods", "calibration": "methods", "compensation": "methods",
    "simulation": "methods", "regression": "methods",
    "differential pressure sensor": "objects", "pressure sensor": "objects",
    "mems": "objects", "sensor": "objects", "sensors": "objects", "adults": "objects",
    "patients": "objects",
    "temperature drift": "metrics", "accuracy": "metrics", "sensitivity": "metrics",
    "nonlinearity": "metrics", "hysteresis": "metrics", "repeatability": "metrics",
    "rmse": "metrics", "mae": "metrics", "drift": "metrics", "error": "metrics",
    "high temperature": "scenarios", "low temperature": "scenarios",
    "wide temperature range": "scenarios", "clinical": "scenarios",
}
EN_STOPWORDS = frozenset((
    "the", "and", "for", "with", "of", "in", "on", "a", "an", "to", "or", "by", "is",
    "are", "was", "were", "be", "can", "does", "do", "how", "what", "which", "that",
    "this", "from", "as", "at", "its", "it", "vs", "versus", "using", "based", "study",
    "studies", "effect", "effects", "impact", "review",
))
_SPLIT_ITEMS = re.compile(r"[;；。\n]+")
_CJK_RUN = re.compile(r"[㐀-鿿]{2,}")
_EN_TOKEN = re.compile(r"[A-Za-z][A-Za-z0-9-]{2,}")

LIVE_SYSTEM_PROMPT = (
    "你是系统综述检索策略专家。根据用户提供的研究问题与研究方案，输出严格的 JSON 对象，"
    "不要输出任何解释或 Markdown 代码块。字段要求：\n"
    "objects/methods/scenarios/metrics/include/exclude/keywordsZh/keywordsEn/synonyms "
    "均为字符串数组（分别对应研究对象、研究方法、研究场景、核心指标、纳入条件、排除条件、"
    "中文关键词、英文关键词、同义词及相关术语）；queryEn/queryZh 为字符串（推荐的英文/中文检索式，"
    "用 AND/OR 组合关键词与同义词）。所有字段必须出现，未知时给空数组或空字符串。"
)


def _dedupe(items):
    seen, result = set(), []
    for item in items:
        text = item.strip()
        if text and text.lower() not in seen:
            seen.add(text.lower())
            result.append(text)
    return result


def _split_items(text):
    if not isinstance(text, str):
        return []
    return _dedupe(part for part in _SPLIT_ITEMS.split(text) if part.strip())


def validate_strategy_payload(data):
    """Strict normalization for the manual-edit PUT endpoint."""
    if not isinstance(data, dict):
        raise ApiError(400, "检索策略须为 JSON 对象。")
    result = {}
    for key in LIST_FIELDS:
        value = data.get(key)
        if value is None:
            result[key] = []
        elif isinstance(value, str):
            result[key] = _split_items(value) or _dedupe([value])
        elif isinstance(value, list) and all(isinstance(item, str) for item in value):
            result[key] = _dedupe(value)
        else:
            raise ApiError(400, f"策略字段 {key} 须为字符串数组或文本。")
    for key in TEXT_FIELDS:
        value = data.get(key)
        if value is None:
            result[key] = ""
        elif isinstance(value, str):
            result[key] = value.strip()
        else:
            raise ApiError(400, f"策略字段 {key} 须为文本。")
    return result


def _coerce_live_strategy(raw):
    """Lenient coercion of model output; missing/invalid fields fall back and are marked."""
    if not isinstance(raw, dict):
        raise ApiError(422, "模型返回的检索策略格式不正确。", "INVALID_MODEL_OUTPUT")
    strategy, sources = {}, {}
    for key in LIST_FIELDS:
        value = raw.get(key)
        if isinstance(value, list) and all(isinstance(item, str) for item in value):
            strategy[key], sources[key] = _dedupe(value), "model"
        elif isinstance(value, str) and value.strip():
            strategy[key], sources[key] = _split_items(value) or _dedupe([value]), "model"
        else:
            strategy[key], sources[key] = [], "fallback"
    for key in TEXT_FIELDS:
        value = raw.get(key)
        if isinstance(value, str):
            strategy[key], sources[key] = value.strip(), "model"
        else:
            strategy[key], sources[key] = "", "fallback"
    return strategy, sources


def _match_zh_terms(text):
    """Longest-first, non-overlapping dictionary segmentation. Returns [(term, en, category, span)]."""
    covered, matches = [], []
    for zh, en, category in sorted(DOMAIN_TERMS, key=lambda item: len(item[0]), reverse=True):
        for match in re.finditer(re.escape(zh), text):
            start, end = match.span()
            if any(start < c_end and end > c_start for c_start, c_end in covered):
                continue
            covered.append((start, end))
            matches.append((zh, en, category, (start, end)))
    matches.sort(key=lambda item: item[3][0])
    return matches


def _leftover_cjk(text, matches):
    pieces, cursor = [], 0
    for _, _, _, (start, end) in matches:
        if start > cursor:
            pieces.append(text[cursor:start])
        cursor = max(cursor, end)
    pieces.append(text[cursor:])
    terms = []
    for piece in pieces:
        terms.extend(_CJK_RUN.findall(piece))
    return terms


def _mock_strategy(question, plan):
    plan = plan or {}
    sections = [question] + [plan.get(key) or "" for key in PLAN_KEYS if key != "question"]
    text = " ".join(section for section in sections if isinstance(section, str))
    zh_matches = _match_zh_terms(text)
    lowered = text.lower()
    en_phrases = []
    for phrase, category in sorted(EN_CATEGORY.items(), key=lambda item: len(item[0]), reverse=True):
        if re.search(r"(?<![a-z0-9])" + re.escape(phrase) + r"(?![a-z0-9])", lowered):
            if not any(phrase in longer for longer, _ in en_phrases):
                en_phrases.append((phrase, category))
    en_tokens = [token for token in _EN_TOKEN.findall(text)
                 if token.lower() not in EN_STOPWORDS
                 and not any(token.lower() in phrase for phrase, _ in en_phrases)]

    categorized = {"objects": [], "methods": [], "scenarios": [], "metrics": []}
    for zh, en, category, _ in zh_matches:
        categorized[category].append(zh)
    for phrase, category in en_phrases:
        categorized[category].append(phrase)
    categorized["objects"] += _split_items(plan.get("population", "")) + _split_items(plan.get("intervention", ""))
    categorized["metrics"] += _split_items(plan.get("outcomes", ""))

    leftover_zh = _leftover_cjk(text, zh_matches)
    keywords_zh = _dedupe([zh for zh, _, _, _ in zh_matches] + leftover_zh)
    keywords_en = _dedupe([phrase for phrase, _ in en_phrases]
                          + [en for _, en, _, _ in zh_matches] + en_tokens)
    synonyms = _dedupe([f"{zh} ({en})" for zh, en, _, _ in zh_matches]
                       + _split_items(plan.get("terms", "")))
    strategy = {
        "objects": _dedupe(categorized["objects"]),
        "methods": _dedupe(categorized["methods"]),
        "scenarios": _dedupe(categorized["scenarios"]),
        "metrics": _dedupe(categorized["metrics"]),
        "include": _split_items(plan.get("include", "")),
        "exclude": _split_items(plan.get("exclude", "")),
        "keywordsZh": keywords_zh[:20],
        "keywordsEn": keywords_en[:20],
        "synonyms": synonyms[:20],
        "queryEn": " AND ".join(keywords_en[:12]),
        "queryZh": " AND ".join(keywords_zh[:12]),
    }
    return strategy


def _parse_model_json(content):
    text = content.strip()
    if text.startswith("```"):
        text = re.sub(r"^```[A-Za-z]*\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    try:
        raw = json.loads(text)
    except (ValueError, RecursionError):
        raise ApiError(422, "模型返回的检索策略不是有效 JSON。", "INVALID_MODEL_OUTPUT") from None
    if not isinstance(raw, dict):
        raise ApiError(422, "模型返回的检索策略格式不正确。", "INVALID_MODEL_OUTPUT")
    return raw


def generate_strategy(question, *, plan=None, mode="mock", confirmed_live=False, completer=None):
    """Return {strategy, fieldSources, mode, model, promptVersion, usage}. No network in mock mode."""
    if not isinstance(question, str) or not question.strip():
        raise ApiError(400, "请提供研究问题（question 或方案中的 question）。")
    if mode not in ("mock", "live"):
        raise ApiError(400, "mode 须为 mock 或 live。")
    plan = {key: value for key, value in (plan or {}).items()
            if key in PLAN_KEYS and isinstance(value, str)}
    if mode == "mock":
        return {"strategy": _mock_strategy(question.strip(), plan),
                "fieldSources": {key: "rules" for key in STRATEGY_FIELDS},
                "mode": "mock", "model": MOCK_MODEL, "promptVersion": PROMPT_VERSION, "usage": None}

    if confirmed_live is not True:
        raise ApiError(400, "使用真实模型生成检索策略前必须显式确认（confirmedLive: true）。",
                       "LIVE_CONFIRMATION_REQUIRED")
    call = completer if completer is not None else llm.call_chat_completion_detailed
    user_content = json.dumps({"question": question.strip(), "plan": plan}, ensure_ascii=False)
    try:
        completion = call(system_prompt=LIVE_SYSTEM_PROMPT, user_content=user_content)
    except llm.LLMError as exc:
        # LLMError messages are already sanitized; never echo vendor payloads or keys.
        raise ApiError(exc.http_status, exc.message, exc.code) from None
    if not isinstance(completion, dict) or not isinstance(completion.get("content"), str):
        raise ApiError(422, "模型返回的检索策略格式不正确。", "INVALID_MODEL_OUTPUT")
    strategy, field_sources = _coerce_live_strategy(_parse_model_json(completion["content"]))
    return {"strategy": strategy, "fieldSources": field_sources, "mode": "live",
            "model": completion.get("model") or "", "promptVersion": PROMPT_VERSION,
            "usage": completion.get("usage")}