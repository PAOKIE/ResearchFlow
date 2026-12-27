"""Evaluate synthetic screening references locally, or opt in to a bounded live run."""

import argparse
from collections import Counter
import json
import os
from pathlib import Path
import sys


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DATASET = ROOT / "evaluation/datasets/synthetic_eval_v1.json"
DEMO = ROOT / "examples/screening_demo"
DECISIONS = ("纳入", "排除", "待定")
TOKENS = ("promptTokens", "completionTokens", "totalTokens")
MOCK_NOTICE = "离线模拟基线（非真实模型指标）"


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def references(path):
    if path is None:
        # The demo contains conflicting reviewer opinions. Only the fixture's
        # expectedDecisions defines the five synthetic reference labels.
        records = read_json(DEMO / "screening_demo_backup.json")["project"]["screening"]
        labels = read_json(DEMO / "expected_counts.json")["expectedDecisions"]
        samples = [{**r, "referenceDecision": labels[r["reportId"]], "expectedRoute": "screen"}
                   for r in records if r["reportId"] in labels]
        return "screening_demo", None, samples

    data = read_json(path)
    samples = data["samples"]
    if not isinstance(samples, list) or not samples:
        raise ValueError("数据集 samples 不能为空")
    for row in samples:
        if row["labelSource"] != "synthetic_reference":
            raise ValueError("仅接受 synthetic_reference 合成标签")
        screen = bool(row["abstractText"].strip())
        if (row["expectedRoute"] != ("screen" if screen else "needs_abstract")
                or row["referenceDecision"] not in (DECISIONS if screen else (None,))):
            raise ValueError("参考路由、摘要或参考决定不一致")
    return path.stem, data.get("plan"), samples


def run_screening(plan, samples, live, limit):
    if not isinstance(plan, dict) or not all(
            isinstance(plan.get(k), str) and plan[k].strip()
            for k in ("question", "include", "exclude")):
        raise ValueError("需要完整研究方案")
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from workbench.services import screening

    items = []
    # The adapter reads this setting on each call. A failed attempt also
    # consumes a slot. Restore the caller's setting even on an exception.
    retries = "RESEARCH_LLM_MAX_RETRIES"
    previous = os.environ.get(retries)
    if live:
        os.environ[retries] = "0"
    try:
        if live and not screening.is_live_configured():
            raise ValueError("未配置真实模型，已停止")
        for row in samples:
            if row["expectedRoute"] != "screen":
                continue
            if live and len(items) >= limit:
                break
            record = {"title": row["title"], "abstractText": row["abstractText"]}
            item = {"id": row["id"]}
            try:
                if live:
                    suggestion, meta = screening.screen_one_with_meta(
                        plan=plan, record=record, mode="live")
                    item.update(meta)
                else:
                    suggestion = screening.screen_one(plan=plan, record=record, mode="mock")
                item.update(status="suggested", suggestion=suggestion)
            except screening.ScreeningError as error:
                if error.code in ("INVALID_REQUEST", "LLM_NOT_CONFIGURED", "EMPTY_ABSTRACT"):
                    raise ValueError(error.code) from None
                item.update(status="failed", errorCode=error.code)
            items.append(item)
    finally:
        if live:
            if previous is None:
                os.environ.pop(retries, None)
            else:
                os.environ[retries] = previous
    return {"mode": "live" if live else "mock", "items": items}


def index_references(samples):
    index = {}
    for row in samples:
        if not isinstance(row["id"], str) or not row["id"].strip() or row["id"] in index:
            raise ValueError("数据集 ID 缺失或重复")
        for key in {row["id"], row.get("reportId")} - {None, ""}:
            if key in index:
                raise ValueError("数据集 ID 存在歧义")
            index[key] = row
    return index


def aligned_items(items, index):
    seen = set()
    for item in items:
        if (item.get("route", "screen") != "screen"
                or item.get("status") in ("queued", "running", "needs_abstract",
                                          "fulltext_review", "skipped")):
            continue
        suggestion = item.get("suggestion") or {}
        ids = [item.get("reportId"), item.get("recordId"), item.get("id"),
               suggestion.get("reportId"), suggestion.get("recordId")]
        matches = [index[key] for key in ids if key in index]
        if not matches or len({r["id"] for r in matches}) != 1:
            raise ValueError("初筛条目无法唯一对齐，请核对 --dataset 和报告 ID")
        row = matches[0]
        if row["id"] in seen or row["expectedRoute"] != "screen":
            raise ValueError("重复初筛条目或参考路由不一致")
        if item.get("abstractText") is not None and item["abstractText"] != row["abstractText"]:
            raise ValueError("报告摘要与参考原文不一致")
        seen.add(row["id"])
        yield row, item, suggestion or item


def classify(item, suggestion, abstract):
    """Recheck the source text even when the export claims quoteLocatable."""
    error = item.get("errorCode") or item.get("code")
    if error or item.get("status") == "failed":
        return error or "UNKNOWN_FAILURE", None, False
    decision, quote = suggestion.get("decision"), suggestion.get("quote")
    if decision not in DECISIONS or not isinstance(quote, str):
        return "INVALID_MODEL_OUTPUT", None, False
    if quote == "" and decision == "待定":
        return None, decision, True
    normalized = " ".join(quote.split())
    if not normalized or normalized not in " ".join(abstract.split()):
        return "INVALID_QUOTE", None, False
    return None, decision, False


def nonnegative_int(value):
    return type(value) is int and value >= 0


def valid_usage(usage):
    return isinstance(usage, dict) and all(nonnegative_int(usage.get(k)) for k in TOKENS)


def summarize_usage(usages, summary, requests):
    # Prefer item data unless the task reports more observations. Never add
    # a task total to its constituent items.
    if valid_usage(summary):
        reported = summary.get("reportedItems")
        if nonnegative_int(reported) and len(usages) < reported <= requests:
            return {k: summary[k] for k in (*TOKENS, "reportedItems")}
    if not usages:
        return None
    return {**{k: sum(u[k] for u in usages) for k in TOKENS}, "reportedItems": len(usages)}


def evaluate(mode, dataset, samples, index, run):
    if isinstance(run, list):
        run = {"items": run}
    items = run["items"]
    if not isinstance(items, list):
        raise ValueError("需要 items 数组")
    rows = list(aligned_items(items, index))
    if not rows:
        raise ValueError("没有已完成的初筛条目")
    metadata = [run]
    for _, item, suggestion in rows:
        metadata.extend((item, suggestion))
    models = sorted({obj["model"] for obj in metadata if obj.get("model")})
    versions = sorted({obj["promptVersion"] for obj in metadata if obj.get("promptVersion")})
    mock = (any(obj.get("mode") in ("mock", "offline-mock") for obj in metadata)
            or any(model.startswith("mock-") for model in models))
    n = len(rows)
    counts = Counter()
    errors = Counter()
    latencies = []
    usages = []
    details = []
    for row, item, suggestion in rows:
        error, decision, empty = classify(item, suggestion, row["abstractText"])
        cached = item.get("cacheHit") is True
        counts["cacheHits"] += cached
        if error:
            errors[error] += 1
        received = error in (None, "INVALID_MODEL_OUTPUT", "INVALID_QUOTE")
        if not cached and not mock:
            counts["requests"] += 1
            counts["responses"] += received
            latency = item.get("latencyMs")
            if nonnegative_int(latency):
                latencies.append(latency)
            if valid_usage(item.get("usage")):
                usages.append(item["usage"])
        counts["outputs"] += received
        counts["parsed"] += error in (None, "INVALID_QUOTE")
        counts["emptyPending"] += empty
        ref = row["referenceDecision"]
        if decision:
            counts["valid"] += 1
            counts["agree"] += decision == ref
            counts["pending"] += decision == "待定"
            counts["atRisk"] += ref in ("纳入", "待定")
            counts["falseExclude"] += ref in ("纳入", "待定") and decision == "排除"
        details.append({"id": row.get("reportId") or row["id"], "referenceDecision": ref,
                        "decision": decision, "errorCode": error, "cacheHit": cached,
                        "emptyPendingQuote": empty})

    def metric(numerator, denominator, value, note):
        return dict(numerator=numerator, denominator=denominator, sampleSize=n,
                    value=value, note=note)

    def rate(num, den, note):
        return metric(num, den, num / den if den else None, note)

    total = summarize_usage(usages, run.get("usage"), counts["requests"])
    reported = total["reportedItems"] if total else 0
    metrics = {
        "apiRequestSuccessRate": rate(counts["responses"], counts["requests"],
                                      "收到响应的非缓存请求占比，模拟模式无 API 请求。"),
        "jsonParseSuccessRate": rate(counts["parsed"], counts["outputs"],
                                     "返回结果中通过结构解析的比例，模拟模式检查本地对象。"),
        "quoteLocatableRate": rate(counts["valid"], counts["parsed"],
                                   "连续原文或合规的待定空引文，空引文另列。"),
        "labelAgreementRate": rate(counts["agree"], counts["valid"],
                                   "有效建议与合成参考标签一致的比例。"),
        "falseExcludeCount": metric(counts["falseExclude"], counts["atRisk"],
                                    counts["falseExclude"], "参考纳入或待定的有效建议中误排的篇数。"),
        "pendingRate": rate(counts["pending"], counts["valid"], "有效建议中待定的比例。"),
        "avgLatencyMs": rate(sum(latencies) if latencies else None, len(latencies),
                             "仅使用非缓存请求上报的毫秒数。" if latencies else "未提供"),
        "totalUsage": metric(total["totalTokens"] if total else None, reported, total,
                             f"仅汇总已上报的 {reported}/{counts['requests']} 条请求。" if total else "未提供"),
    }
    warnings = []
    if n < 20:
        warnings.append(f"样本量较小（N={n}），本结果仅用于流程与接口连通性验证，不得宣称模型具备普遍科研准确率。")
    if mode == "from-report" and not mock and run.get("mode") != "live":
        warnings.append("输入未标明 live 模式，无法确认推理来源。")
    return {
        "mode": mode, "description": MOCK_NOTICE if mock else (
            "已保存的初筛结果（离线复算）" if mode == "from-report" else "真实模型初筛"),
        "sourceMode": "mock" if mock else run.get("mode"),
        "models": models, "promptVersions": versions,
        "dataset": dataset, "labelSource": "synthetic_reference", "sampleSize": n,
        "warnings": warnings, "metrics": metrics,
        "counts": {"referenceScreen": sum(r["expectedRoute"] == "screen" for r in samples),
                   "referenceNeedsAbstract": sum(r["expectedRoute"] == "needs_abstract" for r in samples),
                   "cacheHits": counts["cacheHits"], "validSuggestions": counts["valid"],
                   "locatedQuotes": counts["valid"] - counts["emptyPending"],
                   "emptyPendingQuotes": counts["emptyPending"], "errors": dict(errors)},
        "results": details,
    }


def markdown(report):
    lines = ["# " + report["description"], ""]
    lines.extend(f"> **{warning}**\n" for warning in report["warnings"])
    lines += [f"合成参考标签，初筛样本量 {report['sampleSize']}。", "",
              "| 指标 | 分子 | 分母 | 样本量 | 值 | 说明 |", "|---|---:|---:|---:|---|---|"]
    for name, metric in report["metrics"].items():
        values = [json.dumps(metric[k], ensure_ascii=False)
                  for k in ("numerator", "denominator", "sampleSize", "value")]
        lines.append("| " + " | ".join([name, *values, metric["note"]]) + " |")
    counts = report["counts"]
    lines += ["", f"定位到原文 {counts['locatedQuotes']} 条，合规待定空引文 {counts['emptyPendingQuotes']} 条。"]
    return "\n".join(lines) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--mode", required=True, choices=("offline-mock", "from-report", "live"))
    parser.add_argument("--dataset", type=Path)
    parser.add_argument("--input", type=Path)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--markdown", "--md-out", type=Path)
    parser.add_argument("--confirm-live", action="store_true")
    parser.add_argument("--max-calls", type=int)
    args = parser.parse_args(argv)
    live = args.mode == "live"
    if live and not (args.confirm_live and args.max_calls and args.max_calls > 0):
        parser.error("拒绝调用外部模型，live 必须同时显式传入 --confirm-live 和 --max-calls N（正整数）")
    if (args.mode == "from-report") != bool(args.input):
        parser.error("仅 from-report 模式需要并接受 --input")
    path = args.dataset or (None if args.input else DEFAULT_DATASET)
    try:
        name, plan, samples = references(path)
        index = index_references(samples)
        destinations = [p.resolve() for p in (args.out, args.markdown) if p]
        if len(set(destinations)) != len(destinations) or any(
                p and p.resolve() in destinations for p in (path, args.input)):
            parser.error("输出路径不得重复或覆盖输入")
        if args.input:
            run = read_json(args.input)
        else:
            run = run_screening(plan, samples, live, args.max_calls)
        report = evaluate(args.mode, name, samples, index, run)
        encoded = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
        if not args.out:
            sys.stdout.write(encoded)
        for dest, content in ((args.out, encoded), (args.markdown, markdown(report))):
            if dest:
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(content, encoding="utf-8")
    except (OSError, KeyError, TypeError, AttributeError, ValueError) as exc:
        parser.error(f"评测失败，检查 JSON、字段及文件路径（{exc}）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
