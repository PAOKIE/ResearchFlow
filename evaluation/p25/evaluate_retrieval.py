#!/usr/bin/env python3
"""P2.5 retrieval evaluation: Recall@1/3/5, MRR, nDCG@5, multi-evidence coverage.

Runs purely against synthetic fixtures with a temporary data_dir, local
extractive mode only, zero paid API calls.

Definitions (binary relevance by expected doc#page pairs):
- Recall@k: fraction of expected evidence pairs found in the first k returned chunks.
- MRR: reciprocal rank of the first relevant returned chunk (0 if none).
- nDCG@5: binary-relevance DCG@5 / IDCG@5 (duplicate page hits do not double count).
- multiEvidenceCoverage@5: mean fraction of expected pairs retrieved in top-5,
  computed only over queries with >= 2 expected evidence pairs; also report
  full coverage rate.

Usage:
    .venv-p2/bin/python evaluation/p25/evaluate_retrieval.py --split all --variant baseline
"""

from __future__ import annotations

import argparse
import json
import math
import sys
import time
from collections import defaultdict
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from common import (  # noqa: E402
    REPORTS_DIR,
    WARNING,
    ensure_fixtures,
    load_queries,
    timestamp_tag,
    write_json,
)
from runner import (  # noqa: E402
    DEFAULT_TOP_K,
    run_queries,
    setup_p25_project,
    temporary_stack,
    variant_definitions,
)
from p25_adapter import ServiceUnavailable  # noqa: E402

LABEL = "合成夹具小样本检索指标（不作为通用科研准确率）"


def _pair(doc: Any, page: Any) -> tuple[Any, Any]:
    page_value = page
    if isinstance(page, float) and page.is_integer():
        page_value = int(page)
    return (doc, page_value)


def compute_query_retrieval(record: dict, top_k: int = 5) -> dict:
    expected_pairs = record.get("expectedPairs") or []
    expected = [_pair(p.get("doc"), p.get("page")) for p in expected_pairs]
    expected_set = set(expected)
    chunks = (record.get("search") or {}).get("chunks") or []
    ranked_pairs = [_pair(c.get("doc"), c.get("page")) for c in chunks[:top_k]]

    query_metrics: dict[str, Any] = {
        "answerable": bool(record.get("answerable", True)),
        "expectedCount": len(expected_set),
        "expectedPairs": [
            {"doc": doc, "page": page, "reportId": p.get("reportId")}
            for (doc, page), p in zip(
                [_pair(p.get("doc"), p.get("page")) for p in expected_pairs],
                expected_pairs,
            )
        ],
        "retrievedTopK": [
            {
                "rank": index + 1,
                "doc": pair[0],
                "page": pair[1],
                "chunkId": chunk.get("chunkId"),
                "score": chunk.get("score"),
                "rerankScore": chunk.get("rerankScore"),
            }
            for index, (pair, chunk) in enumerate(zip(ranked_pairs, chunks[:top_k]))
        ],
    }
    if not expected_set:
        query_metrics.update({
            "recallAt1": None, "recallAt3": None, "recallAt5": None,
            "hitAt1": None, "hitAt3": None, "hitAt5": None,
            "mrr": None, "ndcgAt5": None, "multiEvidenceCoverageAt5": None,
        })
        return query_metrics

    def recall_at(k: int) -> float:
        found = expected_set.intersection(set(ranked_pairs[:k]))
        return len(found) / len(expected_set)

    def hit_at(k: int) -> float:
        return 1.0 if any(pair in expected_set for pair in ranked_pairs[:k]) else 0.0

    # MRR: first relevant returned chunk position (1-indexed)
    rr = 0.0
    for index, pair in enumerate(ranked_pairs):
        if pair in expected_set:
            rr = 1.0 / (index + 1)
            break

    # Binary nDCG@5 without double-counting duplicate page hits
    dcg = 0.0
    seen_relevant: set = set()
    for index, pair in enumerate(ranked_pairs):
        if pair in expected_set and pair not in seen_relevant:
            seen_relevant.add(pair)
            dcg += 1.0 / math.log2(index + 2)
    ideal_hits = min(len(expected_set), top_k)
    idcg = sum(1.0 / math.log2(index + 2) for index in range(ideal_hits))
    ndcg = (dcg / idcg) if idcg else 0.0

    coverage = None
    if len(expected_set) >= 2:
        found = expected_set.intersection(set(ranked_pairs))
        coverage = len(found) / len(expected_set)

    query_metrics.update({
        "recallAt1": round(recall_at(1), 6),
        "recallAt3": round(recall_at(3), 6),
        "recallAt5": round(recall_at(5), 6),
        "hitAt1": hit_at(1),
        "hitAt3": hit_at(3),
        "hitAt5": hit_at(5),
        "mrr": round(rr, 6),
        "ndcgAt5": round(ndcg, 6),
        "multiEvidenceCoverageAt5": round(coverage, 6) if coverage is not None else None,
    })
    return query_metrics


def _mean(values: list[float]) -> float | None:
    clean = [float(v) for v in values if isinstance(v, (int, float)) and not isinstance(v, bool)]
    if not clean:
        return None
    return round(sum(clean) / len(clean), 6)


def compute_retrieval_metrics(records: list[dict], top_k: int = 5) -> dict:
    per_query = []
    for record in records:
        item = {
            "id": record.get("id"),
            "split": record.get("split"),
            "category": record.get("category"),
            "query": record.get("query"),
            "answerable": record.get("answerable"),
            "searchOk": bool((record.get("search") or {}).get("ok")),
            "searchError": (record.get("search") or {}).get("error"),
            "latencyMs": (record.get("search") or {}).get("latencyMs"),
            "optionsApplied": (record.get("search") or {}).get("callMeta", {}).get("optionsApplied", []),
            "optionsUnsupported": (record.get("search") or {}).get("callMeta", {}).get("optionsUnsupported", []),
            "rerankerModeActual": ((record.get("search") or {}).get("meta") or {}).get("rerankerModeActual"),
            "rerankFallbackReason": ((record.get("search") or {}).get("meta") or {}).get("rerankFallbackReason"),
        }
        item.update(compute_query_retrieval(record, top_k=top_k))
        per_query.append(item)

    answerable_items = [
        item for item in per_query
        if item["answerable"] and item["expectedCount"] > 0
    ]
    multi_items = [
        item for item in answerable_items
        if item["expectedCount"] >= 2 and item["multiEvidenceCoverageAt5"] is not None
    ]

    def metric(name: str, label: str, items: list[dict], key: str) -> dict:
        values = [
            item[key] for item in items
            if isinstance(item.get(key), (int, float)) and not isinstance(item.get(key), bool)
        ]
        return {
            "label": label,
            "value": _mean(values),
            "queries": len(values),
            "note": "宏平均（逐题平均），二值相关性按 expectedPairs(doc#page)",
        }

    metrics = {
        "recallAt1": metric("recallAt1", "Recall@1", answerable_items, "recallAt1"),
        "recallAt3": metric("recallAt3", "Recall@3", answerable_items, "recallAt3"),
        "recallAt5": metric("recallAt5", "Recall@5", answerable_items, "recallAt5"),
        "mrr": metric("mrr", "MRR", answerable_items, "mrr"),
        "ndcgAt5": metric("ndcgAt5", "nDCG@5", answerable_items, "ndcgAt5"),
        "multiEvidenceCoverageAt5": {
            "label": "多证据覆盖率@5（仅 >=2 个期望证据的题）",
            "value": _mean([item["multiEvidenceCoverageAt5"] for item in multi_items]),
            "queries": len(multi_items),
            "note": "Top-5 中命中的期望证据对数量 / 期望证据对总数 的逐题平均",
        },
        "multiEvidenceFullCoverageRate": {
            "label": "多证据完全覆盖率@5（全部期望证据均命中）",
            "value": (
                round(
                    sum(1 for item in multi_items if item["multiEvidenceCoverageAt5"] >= 0.999)
                    / len(multi_items),
                    6,
                )
                if multi_items else None
            ),
            "numerator": sum(1 for item in multi_items if item["multiEvidenceCoverageAt5"] >= 0.999),
            "denominator": len(multi_items),
        },
        "hitAt1": metric("hitAt1", "Top-1 命中率（任一期望证据）", answerable_items, "hitAt1"),
        "hitAt3": metric("hitAt3", "Top-3 命中率（任一期望证据）", answerable_items, "hitAt3"),
        "hitAt5": metric("hitAt5", "Top-5 命中率（任一期望证据）", answerable_items, "hitAt5"),
    }
    # by category
    by_category: dict[str, dict] = {}
    grouped: dict[str, list[dict]] = defaultdict(list)
    for item in answerable_items:
        grouped[str(item.get("category"))].append(item)
    for category, items in sorted(grouped.items()):
        multi_cat = [i for i in items if i["expectedCount"] >= 2 and i["multiEvidenceCoverageAt5"] is not None]
        by_category[category] = {
            "queries": len(items),
            "recallAt1": _mean([i["recallAt1"] for i in items]),
            "recallAt3": _mean([i["recallAt3"] for i in items]),
            "recallAt5": _mean([i["recallAt5"] for i in items]),
            "mrr": _mean([i["mrr"] for i in items]),
            "ndcgAt5": _mean([i["ndcgAt5"] for i in items]),
            "multiEvidenceCoverageAt5": _mean([i["multiEvidenceCoverageAt5"] for i in multi_cat]),
            "multiEvidenceQueries": len(multi_cat),
        }
    # by split
    by_split: dict[str, dict] = {}
    split_grouped: dict[str, list[dict]] = defaultdict(list)
    for item in answerable_items:
        split_grouped[str(item.get("split"))].append(item)
    for split, items in sorted(split_grouped.items()):
        by_split[split] = {
            "queries": len(items),
            "recallAt1": _mean([i["recallAt1"] for i in items]),
            "recallAt3": _mean([i["recallAt3"] for i in items]),
            "recallAt5": _mean([i["recallAt5"] for i in items]),
            "mrr": _mean([i["mrr"] for i in items]),
            "ndcgAt5": _mean([i["ndcgAt5"] for i in items]),
        }
    search_errors = [
        {"id": record.get("id"), "error": (record.get("search") or {}).get("error")}
        for record in records if not (record.get("search") or {}).get("ok")
    ]
    return {
        "metrics": metrics,
        "byCategory": by_category,
        "bySplit": by_split,
        "counts": {
            "totalQueries": len(per_query),
            "answerableQueriesWithGroundTruth": len(answerable_items),
            "multiEvidenceQueries": len(multi_items),
            "unanswerableQueries": sum(1 for item in per_query if not item["answerable"]),
            "searchErrors": len(search_errors),
        },
        "searchErrors": search_errors,
        "perQuery": per_query,
    }


def build_report(
    records: list[dict],
    *,
    variant: dict,
    split: str,
    top_k: int,
    capabilities: dict,
    project: dict,
    duration_seconds: float,
    dataset_meta: dict | None = None,
) -> dict:
    computed = compute_retrieval_metrics(records, top_k=top_k)
    return {
        "meta": {
            "evaluation": "p25_retrieval",
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "durationSeconds": round(duration_seconds, 2),
            "datasetId": "p25_synthetic_queries_v1",
            "split": split,
            "topK": top_k,
            "variant": variant.get("name"),
            "variantLabel": variant.get("label"),
            "variantDescription": variant.get("description"),
            "optionsRequested": {
                "search": variant.get("searchOptions") or {},
                "ask": variant.get("askOptions") or {},
            },
            "answerMode": "extractive (local, 0 paid API calls)",
            "paidApiCalls": 0,
            "labelSource": "synthetic_fixture_ground_truth",
            "warning": WARNING,
            "syntheticSmallSample": True,
            "temporaryDataDir": True,
            "capabilities": capabilities,
            "fixtures": {
                filename: {
                    "documentId": info.get("documentId"),
                    "reportId": info.get("reportId"),
                    "pageCount": info.get("pageCount"),
                }
                for filename, info in (project.get("documents") or {}).items()
            },
            "indexResult": project.get("indexResult"),
            "indexTimeMs": project.get("indexTimeMs"),
            "datasetMeta": dataset_meta or {},
        },
        **computed,
        "limitations": [
            LABEL,
            "检索相关性仅按合成夹具的 expectedPairs（文档 + 物理页）判定，不评价答案语义正确率。",
            "若 P2.5 新参数（use_expansion / reranker_mode / candidate_k）尚未被服务方法签名接受，"
            "optionsUnsupported 会如实记录，该消融方案结果等同于其可用基线，绝不伪造提升。",
            "样本为 8 份合成 PDF（38 页）与 60 题合成查询，不能外推到真实科研文献。",
        ],
    }


def render_markdown(report: dict) -> str:
    meta = report["meta"]
    metrics = report["metrics"]
    counts = report["counts"]
    lines: list[str] = []
    lines.append("# P2.5 检索评测报告")
    lines.append("")
    lines.append(f"> **{WARNING}**")
    lines.append("")
    lines.append(f"- 方案：`{meta['variant']}` — {meta.get('variantLabel')}")
    lines.append(f"- 数据集：`{meta['datasetId']}` · split=`{meta['split']}` · Top-K={meta['topK']}")
    lines.append(f"- 时间：{meta['timestamp']}；耗时：{meta['durationSeconds']}s；付费 API 调用：{meta['paidApiCalls']}")
    lines.append(f"- 请求参数（search）：`{json.dumps(meta['optionsRequested'].get('search'), ensure_ascii=False)}`")
    lines.append(f"- 标签来源：`{meta['labelSource']}`；有限样本说明：合成夹具小样本")
    lines.append("")
    lines.append("## 核心检索指标")
    lines.append("")
    lines.append("| 指标 | 结果 | 题数 | 口径 |")
    lines.append("| --- | --- | --- | --- |")
    for key, value in metrics.items():
        raw = value.get("value")
        shown = "n/a" if raw is None else f"{raw:.4f}"
        lines.append(f"| {value.get('label', key)} | {shown} | {value.get('queries', '-')} | {value.get('note', '')} |")
    lines.append("")
    lines.append(f"- 答案题（含标准证据）：{counts['answerableQueriesWithGroundTruth']}；"
                 f"多证据题：{counts['multiEvidenceQueries']}；无答案题：{counts['unanswerableQueries']}；"
                 f"检索错误：{counts['searchErrors']}")
    lines.append("")
    lines.append("## 分类指标（可回答题）")
    lines.append("")
    lines.append("| 类别 | 题数 | Recall@1 | Recall@3 | Recall@5 | MRR | nDCG@5 | 多证据覆盖率@5 |")
    lines.append("| --- | --- | --- | --- | --- | --- | --- | --- |")
    for category, row in report["byCategory"].items():
        def fmt(value):
            return "n/a" if value is None else f"{value:.4f}"
        lines.append(
            f"| {category} | {row['queries']} | {fmt(row['recallAt1'])} | {fmt(row['recallAt3'])} | "
            f"{fmt(row['recallAt5'])} | {fmt(row['mrr'])} | {fmt(row['ndcgAt5'])} | "
            f"{fmt(row['multiEvidenceCoverageAt5'])} |"
        )
    lines.append("")
    lines.append("## 逐题明细")
    lines.append("")
    lines.append("| ID | split | 类别 | Recall@5 | MRR | nDCG@5 | 多证据覆盖 | Top-5 返回（doc#page） |")
    lines.append("| --- | --- | --- | --- | --- | --- | --- | --- |")
    for item in report["perQuery"]:
        def fmt(value):
            return "n/a" if value is None else f"{value:.3f}"
        returned = ", ".join(
            f"{p.get('doc') or '?'}#{p.get('page')}" for p in item.get("retrievedTopK") or []
        ) or "无"
        if item.get("searchError"):
            returned = f"ERROR: {item['searchError']}"
        lines.append(
            f"| {item['id']} | {item.get('split')} | {item.get('category')} | "
            f"{fmt(item.get('recallAt5'))} | {fmt(item.get('mrr'))} | {fmt(item.get('ndcgAt5'))} | "
            f"{fmt(item.get('multiEvidenceCoverageAt5'))} | {returned} |"
        )
    lines.append("")
    if report.get("searchErrors"):
        lines.append("## 检索错误")
        lines.append("")
        for error in report["searchErrors"]:
            lines.append(f"- {error['id']}: {error['error']}")
        lines.append("")
    lines.append("## 限制与口径")
    lines.append("")
    for limitation in report.get("limitations", []):
        lines.append(f"- {limitation}")
    lines.append("")
    return "\n".join(lines)


def run(
    *,
    split: str,
    variant_name: str,
    top_k: int = DEFAULT_TOP_K,
    candidate_k: int = 20,
    out_dir: Path = REPORTS_DIR,
    json_out: Path | None = None,
    md_out: Path | None = None,
) -> dict:
    ensure_fixtures()
    queries = load_queries(split)
    variants = variant_definitions(candidate_k=candidate_k)
    if variant_name not in variants:
        raise ValueError(f"unknown variant: {variant_name}; choices={sorted(variants)}")
    variant = variants[variant_name]
    started = time.time()
    with temporary_stack(prefix=f"p25_retrieval_{variant_name}_") as (stack, data_dir, _tmp):
        capabilities = stack.module_status()
        project = setup_p25_project(stack)
        records = run_queries(
            stack, project, queries, variant,
            top_k=top_k, include_ask=False, measure_embedding=False,
        )
        report = build_report(
            records, variant=variant, split=split, top_k=top_k,
            capabilities=capabilities, project=project,
            duration_seconds=time.time() - started,
        )
    out_dir.mkdir(parents=True, exist_ok=True)
    tag = timestamp_tag()
    json_path = json_out or (out_dir / f"retrieval_{split}_{variant_name}_{tag}.json")
    md_path = md_out or (out_dir / f"retrieval_{split}_{variant_name}_{tag}.md")
    # Stable latest copies for convenience
    write_json(json_path, report)
    md_path.write_text(render_markdown(report), encoding="utf-8")
    latest_json = out_dir / f"retrieval_{split}_{variant_name}_latest.json"
    latest_md = out_dir / f"retrieval_{split}_{variant_name}_latest.md"
    write_json(latest_json, report)
    latest_md.write_text(render_markdown(report), encoding="utf-8")
    return {
        "json": str(json_path),
        "markdown": str(md_path),
        "metrics": {
            key: value.get("value") for key, value in report["metrics"].items()
        },
        "counts": report["counts"],
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="P2.5 synthetic retrieval evaluation")
    parser.add_argument("--split", choices=["dev", "holdout", "all"], default="all")
    parser.add_argument("--variant", default="baseline",
                        choices=sorted(variant_definitions().keys()))
    parser.add_argument("--top-k", type=int, default=DEFAULT_TOP_K)
    parser.add_argument("--candidate-k", type=int, default=20)
    parser.add_argument("--out-dir", type=Path, default=REPORTS_DIR)
    parser.add_argument("--json-out", type=Path, default=None)
    parser.add_argument("--md-out", type=Path, default=None)
    args = parser.parse_args(argv)
    try:
        summary = run(
            split=args.split, variant_name=args.variant, top_k=args.top_k,
            candidate_k=args.candidate_k, out_dir=args.out_dir,
            json_out=args.json_out, md_out=args.md_out,
        )
    except ServiceUnavailable as exc:
        print(f"P2.5 服务不可用: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
