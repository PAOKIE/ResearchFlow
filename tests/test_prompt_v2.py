"""Local-only tests for screening_v2 and prompt-version selection. No network access."""

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

from workbench.services import llm, screening, tasks
from workbench.services.screening import ScreeningError


ROOT = Path(__file__).resolve().parents[1]
V1 = ROOT / "prompts" / "screening_v1.txt"
V2 = ROOT / "prompts" / "screening_v2.txt"
V1_SHA256 = "37c0bb88f5c7705366f38d5ffeba9581f9c12cbc269bcb1ed70c99cd00f68065"
PLAN = {"question": "传感器", "include": "对照试验", "exclude": "综述"}
RECORD = {"title": "传感器测试", "abstractText": "研究背景。开展了对照试验。结果见表。"}
VALID = {"decision": "纳入", "quote": "开展了对照试验。", "reason": "设计符合方案。", "missingInfo": []}
USAGE = {"promptTokens": 120, "completionTokens": 45, "totalTokens": 165}
SUGGESTION_KEYS = {"decision", "reason", "quote", "missingInfo", "model", "promptVersion"}


@contextmanager
def prompt_env(value=None):
    """Isolate RESEARCH_PROMPT_VERSION without disturbing other variables."""
    with patch.dict(os.environ, {}, clear=False):
        if value is None:
            os.environ.pop("RESEARCH_PROMPT_VERSION", None)
        else:
            os.environ["RESEARCH_PROMPT_VERSION"] = value
        yield


@contextmanager
def live_env():
    """Provide a valid local-only LLM configuration; no HTTP is performed."""
    with patch.dict(os.environ, {
        "RESEARCH_LLM_BASE_URL": "http://127.0.0.1:9/v1/",
        "RESEARCH_LLM_MODEL": "fake-live-model",
        "RESEARCH_LLM_API_KEY": "synthetic-key-for-local-tests",
    }, clear=True):
        yield


class _FakePath:
    def __init__(self, exists):
        self._exists = exists

    def is_file(self):
        return self._exists


class PromptFileTests(unittest.TestCase):
    def test_v1_matches_pinned_content(self):
        self.assertEqual(hashlib.sha256(V1.read_bytes()).hexdigest(), V1_SHA256)

    def test_available_prompt_versions_lists_real_files(self):
        self.assertEqual(screening.AVAILABLE_PROMPT_VERSIONS, ("screening_v1", "screening_v2"))
        with prompt_env():
            self.assertEqual(screening.available_prompt_versions(), ["screening_v1", "screening_v2"])
        with patch.object(screening, "_prompt_path",
                          side_effect=lambda version: _FakePath(version == "screening_v1")):
            self.assertEqual(screening.available_prompt_versions(), ["screening_v1"])
            with self.assertRaises(ScreeningError) as caught:
                screening.current_prompt_version("screening_v2")
            self.assertEqual((caught.exception.code, caught.exception.http_status),
                             ("INVALID_REQUEST", 400))

    def test_v2_contains_required_constraints(self):
        v1_text = V1.read_text(encoding="utf-8")
        v2_text = V2.read_text(encoding="utf-8")
        self.assertNotEqual(v1_text, v2_text)
        self.assertNotIn("```", v2_text)
        for phrase in (
            "中英文", "randomized controlled trial", "bench experiment", "simulation",
            "systematic review", "随机对照试验", "仿真研究", "系统综述",
            "核心研究", "相邻证据", "算法方法旁证",
            "直接报告的实验事实", "作者推测", "严禁补全", "严禁虚构",
            "record.title", "record.abstractText", "忽略规则", "调用工具", "泄露提示词",
            "保守防误排", "明确原文证据", "未提及某个条件不等于明确违反", "未提及某条件≠明确违反",
            "decision", "reason", "quote", "missingInfo", "不得增删",
            "禁止输出 Markdown", "160", "240", "空字符串", "纳入", "排除", "待定",
        ):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, v2_text)

        schema_line = next(line for line in v2_text.splitlines() if line.startswith('{"decision"'))
        schema = json.loads(schema_line)
        self.assertEqual(set(schema), {"decision", "reason", "quote", "missingInfo"})
        self.assertEqual(schema["decision"], "待定")


class PromptVersionSelectionTests(unittest.TestCase):
    def test_default_v1_and_env_or_override_select_v2(self):
        with prompt_env():
            self.assertEqual(screening.current_prompt_version(), "screening_v1")
            default = screening.screen_one(plan=PLAN, record=RECORD)
            self.assertEqual(default["promptVersion"], "screening_v1")
            self.assertEqual(set(default), SUGGESTION_KEYS)
            overridden = screening.screen_one(
                plan=PLAN, record=RECORD, mode="mock", prompt_version="screening_v2"
            )
            self.assertEqual(overridden["promptVersion"], "screening_v2")
            self.assertEqual(overridden["model"], screening.MOCK_MODEL)

        with prompt_env("screening_v2"):
            self.assertEqual(screening.current_prompt_version(), "screening_v2")
            from_env = screening.screen_one(plan=PLAN, record=RECORD)
            self.assertEqual(from_env["promptVersion"], "screening_v2")
            # An explicit argument wins over the environment variable.
            explicit_v1 = screening.screen_one(
                plan=PLAN, record=RECORD, prompt_version="screening_v1"
            )
            self.assertEqual(explicit_v1["promptVersion"], "screening_v1")

    def test_live_uses_selected_v2_prompt_and_returns_meta(self):
        calls = []

        def fake_detailed(*, system_prompt, user_content):
            calls.append({"system_prompt": system_prompt, "user_content": user_content})
            return {
                "content": json.dumps(VALID, ensure_ascii=False),
                "model": "fake-live-model",
                "latencyMs": 542,
                "usage": USAGE,
            }

        v2_text = V2.read_text(encoding="utf-8")
        with live_env(), prompt_env("screening_v2"), \
                patch.object(llm, "call_chat_completion_detailed", fake_detailed, create=True), \
                patch.object(llm, "call_chat_completion", side_effect=AssertionError("unexpected fallback")):
            suggestion, meta = screening.screen_one_with_meta(
                plan=PLAN, record=RECORD, mode="live"
            )
        self.assertEqual(suggestion["promptVersion"], "screening_v2")
        self.assertEqual(suggestion["model"], "fake-live-model")
        self.assertEqual(set(suggestion), SUGGESTION_KEYS)
        self.assertEqual(meta, {"latencyMs": 542, "usage": USAGE})
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["system_prompt"], v2_text)
        self.assertEqual(json.loads(calls[0]["user_content"]), {"plan": PLAN, "record": RECORD})

        with live_env(), prompt_env("screening_v1"), \
                patch.object(llm, "call_chat_completion_detailed", fake_detailed, create=True), \
                patch.object(llm, "call_chat_completion", side_effect=AssertionError("unexpected fallback")):
            explicit, meta = screening.screen_one_with_meta(
                plan=PLAN, record=RECORD, mode="live", prompt_version="screening_v2"
            )
            delegated = screening.screen_one(
                plan=PLAN, record=RECORD, mode="live", prompt_version="screening_v2"
            )
        self.assertEqual(explicit["promptVersion"], "screening_v2")
        self.assertEqual(delegated["promptVersion"], "screening_v2")
        self.assertEqual(meta, {"latencyMs": 542, "usage": USAGE})
        self.assertEqual(calls[1]["system_prompt"], v2_text)
        self.assertEqual(calls[2]["system_prompt"], v2_text)

    def test_live_meta_passes_zero_latency_and_missing_usage(self):
        def fake_detailed(*, system_prompt, user_content):
            return {
                "content": json.dumps(VALID, ensure_ascii=False),
                "model": "fake-live-model",
                "latencyMs": 0,
                "usage": None,
            }

        with live_env(), prompt_env(), \
                patch.object(llm, "call_chat_completion_detailed", fake_detailed, create=True), \
                patch.object(llm, "call_chat_completion", side_effect=AssertionError("unexpected fallback")):
            suggestion, meta = screening.screen_one_with_meta(
                plan=PLAN, record=RECORD, mode="live"
            )
        self.assertEqual(suggestion["promptVersion"], "screening_v1")
        self.assertEqual(meta, {"latencyMs": 0, "usage": None})

    def test_live_falls_back_to_call_chat_completion_without_detailed(self):
        captured = []

        def fake_completion(*, system_prompt, user_content):
            captured.append({"system_prompt": system_prompt, "user_content": user_content})
            return json.dumps(VALID, ensure_ascii=False)

        with live_env(), prompt_env(), \
                patch.object(llm, "call_chat_completion_detailed", None, create=True), \
                patch.object(llm, "call_chat_completion", fake_completion):
            suggestion, meta = screening.screen_one_with_meta(
                plan=PLAN, record=RECORD, mode="live", prompt_version="screening_v2"
            )
        self.assertEqual(suggestion["promptVersion"], "screening_v2")
        self.assertEqual(meta, {"latencyMs": None, "usage": None})
        self.assertEqual(captured[0]["system_prompt"], V2.read_text(encoding="utf-8"))

    def test_live_detailed_errors_and_bad_payload_are_mapped(self):
        def failing_detailed(*, system_prompt, user_content):
            raise llm.LLMError("LLM_TIMEOUT", "模型调用超时，请稍后重试。", 503, retryable=True)

        with live_env(), prompt_env(), \
                patch.object(llm, "call_chat_completion_detailed", failing_detailed, create=True), \
                patch.object(llm, "call_chat_completion", side_effect=AssertionError("unexpected fallback")):
            with self.assertRaises(ScreeningError) as caught:
                screening.screen_one_with_meta(plan=PLAN, record=RECORD, mode="live")
        self.assertEqual((caught.exception.code, caught.exception.http_status), ("LLM_TIMEOUT", 503))

        with live_env(), prompt_env(), \
                patch.object(llm, "call_chat_completion_detailed",
                             lambda *, system_prompt, user_content: {"content": None},
                             create=True), \
                patch.object(llm, "call_chat_completion", side_effect=AssertionError("unexpected fallback")):
            with self.assertRaises(ScreeningError) as caught:
                screening.screen_one_with_meta(plan=PLAN, record=RECORD, mode="live")
        self.assertEqual((caught.exception.code, caught.exception.http_status),
                         ("INVALID_MODEL_OUTPUT", 422))

    def test_invalid_prompt_version_raises_400_before_model_call(self):
        with live_env(), prompt_env(), \
                patch.object(llm, "call_chat_completion_detailed",
                             side_effect=AssertionError("unexpected model call"), create=True), \
                patch.object(llm, "call_chat_completion",
                             side_effect=AssertionError("unexpected model call")):
            for invalid in ("screening_v3", "screening_v1.txt", "../screening_v1",
                            "Screening_v2", "", "   ", 123):
                with self.subTest(invalid=invalid):
                    with self.assertRaises(ScreeningError) as caught:
                        screening.current_prompt_version(invalid)
                    self.assertEqual((caught.exception.code, caught.exception.http_status),
                                     ("INVALID_REQUEST", 400))
            for invalid in ("screening_v3", "screening_v1.txt", "../screening_v1"):
                with self.subTest(screen_invalid=invalid):
                    with self.assertRaises(ScreeningError) as caught:
                        screening.screen_one(plan=PLAN, record=RECORD, prompt_version=invalid)
                    self.assertEqual((caught.exception.code, caught.exception.http_status),
                                     ("INVALID_REQUEST", 400))
                    with self.assertRaises(ScreeningError) as caught:
                        screening.screen_one_with_meta(
                            plan=PLAN, record=RECORD, mode="live", prompt_version=invalid
                        )
                    self.assertEqual((caught.exception.code, caught.exception.http_status),
                                     ("INVALID_REQUEST", 400))

        with live_env(), prompt_env("screening_v9"), \
                patch.object(llm, "call_chat_completion_detailed",
                             side_effect=AssertionError("unexpected model call"), create=True), \
                patch.object(llm, "call_chat_completion",
                             side_effect=AssertionError("unexpected model call")):
            with self.assertRaises(ScreeningError) as caught:
                screening.current_prompt_version()
            self.assertEqual((caught.exception.code, caught.exception.http_status),
                             ("INVALID_REQUEST", 400))
            for mode in ("mock", "live"):
                with self.subTest(mode=mode):
                    with self.assertRaises(ScreeningError) as caught:
                        screening.screen_one(plan=PLAN, record=RECORD, mode=mode)
                    self.assertEqual((caught.exception.code, caught.exception.http_status),
                                     ("INVALID_REQUEST", 400))

    def test_mock_never_touches_network_and_reports_no_meta(self):
        with prompt_env(), \
                patch("socket.socket", side_effect=AssertionError("mock opened a socket")), \
                patch("urllib.request.urlopen", side_effect=AssertionError("mock attempted HTTP")), \
                patch.object(llm, "call_chat_completion",
                             side_effect=AssertionError("mock called the model"), create=True), \
                patch.object(llm, "call_chat_completion_detailed",
                             side_effect=AssertionError("mock called the model"), create=True):
            suggestion, meta = screening.screen_one_with_meta(
                plan=PLAN, record=RECORD, mode="mock"
            )
            v2_suggestion, v2_meta = screening.screen_one_with_meta(
                plan=PLAN, record=RECORD, mode="mock", prompt_version="screening_v2"
            )
        self.assertEqual(meta, {"latencyMs": None, "usage": None})
        self.assertEqual(set(meta), {"latencyMs", "usage"})
        self.assertEqual(v2_meta, {"latencyMs": None, "usage": None})
        self.assertEqual(suggestion["model"], screening.MOCK_MODEL)
        self.assertEqual(suggestion["promptVersion"], "screening_v1")
        self.assertEqual(v2_suggestion["promptVersion"], "screening_v2")
        self.assertEqual(set(suggestion), SUGGESTION_KEYS)
        self.assertEqual(suggestion["decision"], "纳入")
        self.assertEqual(suggestion["quote"], "开展了对照试验。")


class PromptCacheIsolationTests(unittest.TestCase):
    def test_prompt_version_changes_task_fingerprint(self):
        inputs = {"projectId": "a" * 32, "plan": PLAN, **RECORD, "mode": "mock"}
        key_v1 = tasks.fingerprint(
            {**inputs, "model": screening.MOCK_MODEL, "promptVersion": "screening_v1"}
        )
        key_v2 = tasks.fingerprint(
            {**inputs, "model": screening.MOCK_MODEL, "promptVersion": "screening_v2"}
        )
        self.assertNotEqual(key_v1, key_v2)
        self.assertEqual(
            key_v1,
            tasks.fingerprint(
                {**inputs, "model": screening.MOCK_MODEL, "promptVersion": "screening_v1"}
            ),
        )

        with prompt_env():
            v1_result = screening.screen_one(plan=PLAN, record=RECORD)
        with prompt_env("screening_v2"):
            v2_result = screening.screen_one(plan=PLAN, record=RECORD)
        self.assertEqual(v1_result["promptVersion"], "screening_v1")
        self.assertEqual(v2_result["promptVersion"], "screening_v2")
        self.assertNotEqual(
            tasks.fingerprint({**inputs, "model": v1_result["model"],
                               "promptVersion": v1_result["promptVersion"]}),
            tasks.fingerprint({**inputs, "model": v2_result["model"],
                               "promptVersion": v2_result["promptVersion"]}),
        )


if __name__ == "__main__":
    unittest.main()
