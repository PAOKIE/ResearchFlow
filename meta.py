#!/usr/bin/env python3
"""Validate an exported Meta input sheet and run the requested analysis in R."""

import argparse
import csv
from datetime import datetime
import math
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from uuid import uuid4


COLUMNS = (
    "analysis_id", "study_id", "study_label", "comparison", "outcome",
    "timepoint", "measure", "yi", "sei", "source", "verified", "notes",
)
MEASURES = {"MD", "SMD", "RD", "RR", "OR", "HR"}


def read_analysis(path, analysis_id):
    rows = []
    validation_errors = []
    seen_studies = set()
    with path.open(encoding="utf-8-sig", newline="") as source:
        reader = csv.DictReader(source, strict=True)
        if reader.fieldnames is None:
            raise ValueError("CSV 为空。请导出 Meta 分析输入的 UTF-8 CSV。")
        if len(reader.fieldnames) != len(set(reader.fieldnames)):
            raise ValueError("CSV 有重复列名。请保留 Meta 分析输入的原始列名。")
        missing = set(COLUMNS) - set(reader.fieldnames)
        if missing:
            raise ValueError(f"CSV 缺少列 {', '.join(sorted(missing))}。")

        for raw in reader:
            line = reader.line_num
            if None in raw or any(raw[field] is None for field in COLUMNS):
                raise ValueError(f"第 {line} 行的列数与表头不符。")
            row = {field: raw[field].strip() for field in COLUMNS}
            if not any(row.values()):
                continue
            if not row["analysis_id"]:
                validation_errors.append(f"第 {line} 行缺少 analysis_id。")
                continue
            if row["analysis_id"] != analysis_id:
                continue

            required = ("study_id", "comparison", "outcome", "timepoint", "source")
            absent = [field for field in required if not row[field]]
            if absent:
                validation_errors.append(f"第 {line} 行缺少 {', '.join(absent)}。")
            study_id = row["study_id"]
            if study_id in seen_studies:
                validation_errors.append(f"第 {line} 行的 study_id 重复（{study_id}）。")
            if study_id:
                seen_studies.add(study_id)
            row["measure"] = row["measure"].upper()
            if row["measure"] not in MEASURES:
                validation_errors.append(f"第 {line} 行的 measure 须为 {', '.join(sorted(MEASURES))} 之一。")
            if row["verified"].lower() != "yes":
                validation_errors.append(f"第 {line} 行尚未人工核对（verified 须为 yes）。")
            try:
                effect, se = float(row["yi"]), float(row["sei"])
                variance = se * se
                if not (math.isfinite(effect) and math.isfinite(variance) and se > 0 and variance > 0):
                    raise ValueError
                row["yi"], row["sei"] = effect, se
            except ValueError:
                validation_errors.append(f"第 {line} 行需要有限数值的 yi 和正的 sei（标准误）。")
            rows.append(row)

    if not rows:
        validation_errors.append(f"找不到分析组 {analysis_id!r}。")
    elif len(rows) < 2:
        validation_errors.append("合并至少需要两项独立研究。")
    for field in ("comparison", "outcome", "timepoint", "measure"):
        if len({row[field] for row in rows}) > 1:
            validation_errors.append(f"同一分析组的 {field} 不一致。请按方案分组。")
    if validation_errors:
        raise ValueError("\n".join(validation_errors))
    return rows


def run_analysis(rows, output_root, method, inference, level, *, executable=None, timeout=None):
    executable = executable or shutil.which("Rscript")
    if executable is None:
        raise ValueError("找不到 Rscript。安装 R 和 metafor 后再运行拟合。")
    script = Path(__file__).with_name("fit_meta.R")
    output_root.mkdir(parents=True, exist_ok=True)
    analysis_id = rows[0]["analysis_id"]
    folder_id = re.sub(r"[^A-Za-z0-9_-]+", "_", analysis_id).strip("_")[:60] or "analysis"
    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    destination = output_root / f"{folder_id}-{timestamp}-{uuid4().hex[:8]}"
    with TemporaryDirectory(prefix=".meta-", dir=output_root) as temporary:
        staging = Path(temporary) / "result"
        staging.mkdir()
        input_path = staging / "analysis_input.csv"
        with input_path.open("w", encoding="utf-8", newline="") as output:
            writer = csv.DictWriter(output, fieldnames=COLUMNS)
            writer.writeheader()
            writer.writerows(rows)
        subprocess.run(
            [executable, "--vanilla", str(script), str(staging), method, inference, str(level)],
            check=True,
            timeout=timeout,
            capture_output=timeout is not None,
            text=timeout is not None,
        )
        staging.rename(destination)
    return destination


def main():
    parser = argparse.ArgumentParser(description="校验 Meta输入 CSV，并以 metafor 执行一个分析组。")
    parser.add_argument("csv", type=Path, help="从 Meta 分析输入导出的 UTF-8 CSV")
    parser.add_argument("--analysis", required=True, help="要运行的 analysis_id")
    parser.add_argument("--check", action="store_true", help="只验证输入，不需要 R")
    parser.add_argument("--method", choices=("REML", "EE"), help="REML 随机效应或 EE 共同效应")
    parser.add_argument("--inference", choices=("knha", "z"), help="置信区间推断方法")
    parser.add_argument("--level", type=float, default=95, help="置信水平，默认 95")
    parser.add_argument("--out", type=Path, default=Path("analysis-results"), help="结果目录")
    args = parser.parse_args()
    if not args.analysis.strip():
        parser.error("--analysis 不能为空。")
    if not 0 < args.level < 100:
        parser.error("--level 必须大于 0 且小于 100。")
    if not args.check and (args.method is None or args.inference is None):
        parser.error("拟合时请按研究方案指定 --method 和 --inference。")

    try:
        rows = read_analysis(args.csv, args.analysis.strip())
        print(f"输入检查通过。分析组 {rows[0]['analysis_id']} 有 {len(rows)} 项研究，效应量为 {rows[0]['measure']}。", flush=True)
        if not args.check:
            destination = run_analysis(rows, args.out, args.method, args.inference, args.level)
            print(f"结果已保存至 {destination.resolve()}")
    except (OSError, ValueError, csv.Error, subprocess.CalledProcessError) as error:
        print(str(error), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
