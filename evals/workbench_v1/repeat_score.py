"""Prepare, exercise, and aggregate fixed-input judge batches without sending requests."""

import argparse
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys

from freeze import RUBRIC, digest, material, read_json, verify_manifest, write_json
from judge import DIMENSIONS, SYSTEM, parse_attempt
from replay import HERE, load_dataset, require

STAGES = {"dev": 1, "holdout": 1, "repeat": 5}
RESPONSE_FIELDS = {"case_id", "repeat_index", "request_sha256", "response", "error",
                   "interrupted", "usage", "elapsed_ms"}


def load_frozen(path):
    dataset_path = path / "dataset.json"
    dataset = load_dataset(dataset_path.read_bytes())
    return dataset, verify_manifest(dataset_path, path / "manifest.json", dataset)


def validate_config(config):
    require(isinstance(config, dict) and set(config) == {"model_id", "parameters"}
            and isinstance(config["model_id"], str) and config["model_id"].strip()
            and isinstance(config["parameters"], dict), "配置须提供 model_id 和 parameters")
    return config


def plan_for(dataset, manifest, stage, config, source):
    validate_config(config)
    selected = manifest["repeat_case_ids"] if stage == "repeat" else manifest["splits"][stage]
    by_id = {case["case_id"]: case for case in dataset["cases"]}
    header = {key: manifest[key] for key in ("dataset_sha256", "dataset_version", "schema_version",
                                             "rubric_version", "rubric_sha256", "prompt_sha256")}
    prompt = {"system": SYSTEM, "rubric": RUBRIC.read_text(encoding="utf-8")}
    cases, jobs = {}, []
    for case_id in selected:
        evidence = material(by_id[case_id])
        require(digest(evidence) == manifest["material_sha256"][case_id], f"{case_id} 的评审材料哈希不符")
        request_hash = digest({"config": config, "prompt": prompt, "case_id": case_id, "material": evidence})
        cases[case_id] = {"material_sha256": digest(evidence), "material": evidence}
        jobs.extend({"case_id": case_id, "repeat_index": index, "request_sha256": request_hash,
                     "reuse_cache": False} for index in range(1, STAGES[stage] + 1))
    return {**header, "stage": stage, "source": source, "config": config,
            "prompt": prompt, "cases": cases, "jobs": jobs}


def fixture_results(plan):
    """Predetermined local responses exercise result handling, including intentional failures."""
    attempts = []
    case_ids = list(plan["cases"])
    for job in plan["jobs"]:
        case_pos = case_ids.index(job["case_id"])
        index = job["repeat_index"]
        row = {key: job[key] for key in ("case_id", "repeat_index", "request_sha256")}
        score = 2 + case_pos % 2
        if case_pos == 0:
            score = 0 if index < 3 else 4
        ratings = {dimension: {"status": "scored", "score": score, "reason": "本地解析与汇总 fixture"}
                   for dimension in DIMENSIONS}
        if case_pos == 1 and index == 4:
            row["error"] = "timeout"
        elif case_pos == 1 and index == 5:
            row["response"] = "{invalid-json"
        elif case_pos == 2 and index == 5:
            row["interrupted"] = True
        else:
            if case_pos == 3 and index == 5:
                ratings = {d: {"status": "unknown", "score": None, "reason": "本地未知测试值"} for d in DIMENSIONS}
            if case_pos == 4:
                ratings["evidence"] = {"status": "na", "score": None, "reason": "本地不适用测试值"}
            row["response"] = json.dumps(ratings, ensure_ascii=False)
        attempts.append(row)
    return {"plan_sha256": digest(plan), "attempts": attempts}


def collect(plan, bundle):
    require(isinstance(bundle, dict) and bundle.get("plan_sha256") == digest(plan),
            "响应包与计划哈希不匹配")
    incoming = bundle.get("attempts")
    require(isinstance(incoming, list), "响应包缺 attempts")
    allowed = {(job["case_id"], job["repeat_index"]): job for job in plan["jobs"]}
    results = {}
    for row in incoming:
        require(isinstance(row, dict) and not (row.keys() - RESPONSE_FIELDS)
                and isinstance(row.get("case_id"), str) and type(row.get("repeat_index")) is int,
                "裁判响应字段无效")
        key = row["case_id"], row["repeat_index"]
        require(key in allowed and key not in results, f"未知或重复响应 {key}")
        require(row.get("request_sha256") == allowed[key]["request_sha256"], f"请求哈希不匹配 {key}")
        require(sum(row.get(field) is not None for field in ("response", "error"))
                + (row.get("interrupted") is True) <= 1, f"响应、错误与中断冲突 {key}")
        for field in ("response", "error"):
            require(row.get(field) is None or isinstance(row[field], str), f"{field} 类型错误 {key}")
        require(row.get("interrupted") is None or type(row["interrupted"]) is bool, f"无效的中断标记 {key}")
        usage = row.get("usage")
        if usage is not None:
            require(isinstance(usage, dict)
                    and all(type(usage.get(field)) is int and usage[field] >= 0
                            for field in ("input_tokens", "output_tokens")), f"用量字段不合法 {key}")
        elapsed = row.get("elapsed_ms")
        require(elapsed is None or (type(elapsed) in (int, float) and 0 <= elapsed < float("inf")),
                f"耗时不合法 {key}")
        results[key] = {**row, **parse_attempt(row), "usage": usage, "elapsed_ms": elapsed}
    empty = {"status": "not_run", "ratings": None, "usage": None, "elapsed_ms": None}
    return [{**job, **results.get(key, empty)} for key, job in allowed.items()]


def dimension_stats(attempts, dimension):
    grades = [a["ratings"][dimension] if a["ratings"] else None for a in attempts]
    scores = [g["score"] for g in grades if g and g["status"] == "scored"]
    span = max(scores) - min(scores) if len(scores) >= 2 else None
    return {
        "valid_repeats": len(scores), "range": span,
        "severe_flip": len(scores) >= 2 and min(scores) <= 1 and max(scores) >= 3,
        "boundary_flip": len(scores) >= 2 and min(scores) < 3 <= max(scores),
        "labels": [g if g else {"status": attempt["status"], "score": None}
                   for g, attempt in zip(grades, attempts)],
    }


def summarize(plan, attempts):
    grouped = defaultdict(list)
    for attempt in attempts:
        grouped[attempt["case_id"]].append(attempt)
    rows = []
    for case_id, group in grouped.items():
        dimensions = {d: dimension_stats(group, d) for d in DIMENSIONS}
        ranges = [d["range"] for d in dimensions.values() if d["range"] is not None]
        rows.append({
            "case_id": case_id, "material_sha256": plan["cases"][case_id]["material_sha256"],
            "planned_repeats": len(group), "valid_repeats": sum(a["status"] == "scored" for a in group),
            "dimensions": dimensions, "max_observed_range": max(ranges) if ranges else None,
            "severe_flip": any(d["severe_flip"] for d in dimensions.values()),
            "boundary_flip": any(d["boundary_flip"] for d in dimensions.values()),
        })
    eligible = sum(row["max_observed_range"] is not None for row in rows)
    within = sum(row["max_observed_range"] is not None and row["max_observed_range"] <= 1 for row in rows)
    statuses = dict(Counter(a["status"] for a in attempts))
    supplied = len(attempts) - statuses.get("not_run", 0)
    with_usage = [a["usage"] for a in attempts if a["usage"] is not None]
    with_elapsed = [a["elapsed_ms"] for a in attempts if a["elapsed_ms"] is not None]
    observed_dimensions = Counter(label["status"] for row in rows for d in row["dimensions"].values()
                                  for label in d["labels"])
    return {
        "stage": plan["stage"], "source": plan["source"], "config": plan["config"],
        "generated_at": datetime.now(timezone(timedelta(hours=8))).isoformat(),
        "dataset_sha256": plan["dataset_sha256"], "prompt_sha256": plan["prompt_sha256"],
        "rubric_version": plan["rubric_version"], "rubric_sha256": plan["rubric_sha256"],
        "case_count": len(rows), "planned_attempts": len(attempts), "returned_attempts": supplied,
        "api_calls_issued_by_entrypoint": 0, "attempt_status_counts": statuses,
        "dimension_status_counts": dict(observed_dimensions), "cases_with_range": eligible,
        "cases_range_at_most_one": within, "range_coverage": eligible / len(rows),
        "observed_within_one_rate": within / eligible if eligible else None,
        "cases_with_severe_flip": sum(row["severe_flip"] for row in rows),
        "cases_with_boundary_flip": sum(row["boundary_flip"] for row in rows),
        "reported_usage": {
            "attempts": len(with_usage),
            "input_tokens": sum(v["input_tokens"] for v in with_usage) if with_usage else None,
            "output_tokens": sum(v["output_tokens"] for v in with_usage) if with_usage else None,
        },
        "reported_latency": {"attempts": len(with_elapsed),
                             "mean_ms": sum(with_elapsed) / len(with_elapsed) if with_elapsed else None},
        "cases": rows, "attempts": attempts,
    }


def output_report(directory, report):
    directory.mkdir(parents=True, exist_ok=False)
    write_json(directory / "scores.json", report)
    counts = "，".join(f"{key} {count}" for key, count in report["attempt_status_counts"].items())
    text = [
        "# 固定材料评分批次", "",
        f"阶段 {report['stage']}，来源 {report['source']}。本入口发出的真实 API 请求为 0。",
        f"{report['case_count']} 条独立样本，计划 {report['planned_attempts']} 次，收到 {report['returned_attempts']} 次记录。",
        f"尝试状态为 {counts}。",
        f"极差可算 {report['cases_with_range']} 条，其中极差 ≤1 有 {report['cases_range_at_most_one']} 条；"
        f"严重翻转 {report['cases_with_severe_flip']} 条。", "",
    ]
    if report["source"] == "offline_judge_fixture":
        text += ["本批使用本地固定输出验证解析与统计，真实裁判稳定性待验收。", ""]
    text.append("逐例的每轮标签、极差和翻转记录见 [scores.json](scores.json)。")
    (directory / "summary.md").write_text("\n".join(text) + "\n", encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--frozen", type=Path, default=HERE / "frozen")
    commands = parser.add_subparsers(dest="command", required=True)
    fixture = commands.add_parser("fixture")
    fixture.add_argument("output", type=Path)
    prepare = commands.add_parser("prepare")
    prepare.add_argument("stage", choices=STAGES)
    prepare.add_argument("--config", type=Path, required=True)
    prepare.add_argument("output", type=Path, help="新建目录")
    ingest = commands.add_parser("ingest")
    ingest.add_argument("plan", type=Path)
    ingest.add_argument("bundle", type=Path)
    ingest.add_argument("output", type=Path)
    args = parser.parse_args()
    try:
        dataset, manifest = load_frozen(args.frozen)
        if args.command == "prepare":
            plan = plan_for(dataset, manifest, args.stage, read_json(args.config), "provider_return")
            args.output.mkdir(parents=True, exist_ok=False)
            write_json(args.output / "plan.json", plan)
            write_json(args.output / "responses.template.json", {"plan_sha256": digest(plan), "attempts": []})
            print(f"{len(plan['cases'])} 条 / {len(plan['jobs'])} 个评分任务")
            return 0
        if args.command == "fixture":
            plan = plan_for(dataset, manifest, "repeat", {"model_id": "local-fixture", "parameters": {}},
                            "offline_judge_fixture")
            bundle = fixture_results(plan)
        else:
            plan = read_json(args.plan)
            require(isinstance(plan, dict) and isinstance(plan.get("stage"), str) and plan["stage"] in STAGES,
                    "评分计划阶段非法")
            expected = plan_for(dataset, manifest, plan["stage"], plan.get("config"), "provider_return")
            require(plan == expected, "评分计划已被修改或来源非法")
            bundle = read_json(args.bundle)
        report = summarize(plan, collect(plan, bundle))
        output_report(args.output, report)
        print(f"{report['case_count']} 条 / {report['returned_attempts']} 次记录 / {report['source']}")
    except (OSError, ValueError) as exc:
        print(f"评分批次处理失败：{exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
