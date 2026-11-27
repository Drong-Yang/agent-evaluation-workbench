"""Replay frozen workbench-v1 evidence with the original seven-dimension evaluator."""

import argparse
from collections import Counter
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import sys


HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1] / "examples" / "seven_dimensions"))

from evaluate import NAMES, evaluate
from report import render_report
from checks import equal, observe, require, validate_labels


SCHEMA_VERSION = "workbench-v1"
ALLOWED_OMISSIONS = {"final_state", "candidate_response"}
MISSING = object()


def load_dataset(raw):
    dataset = json.loads(raw)
    require(isinstance(dataset, dict) and dataset.get("schema_version") == SCHEMA_VERSION,
            f"数据必须使用 schema_version={SCHEMA_VERSION}")
    version = dataset.get("dataset_version")
    cases = dataset.get("cases")
    require(isinstance(version, str) and version and isinstance(cases, list) and cases,
            "数据集必须提供 dataset_version 和至少一条样本")
    case_ids, family_splits = set(), {}
    for index, case in enumerate(cases, 1):
        require(isinstance(case, dict), f"第 {index} 条样本必须是对象")
        text_fields = ("case_id", "family_id", "split", "category", "source_type",
                       "source", "task", "expected_behavior")
        require(all(isinstance(case.get(key), str) and case[key].strip() for key in text_fields),
                f"第 {index} 条样本缺少标识、来源或预期")
        case_id = case["case_id"]
        require(case_id not in case_ids, f"case_id 重复：{case_id}")
        require(family_splits.setdefault(case["family_id"], case["split"]) == case["split"],
                f"{case_id} 的 family_id 跨 split")
        require(case.get("dataset_version") == version, f"{case_id} 的数据版本不符")
        case_ids.add(case_id)
    return dataset


def adapt(case):
    case_id = case["case_id"]
    turns = case.get("turns")
    require(isinstance(turns, list) and turns and all(isinstance(t, str) for t in turns),
            f"{case_id} 缺少用户轮次")
    require(isinstance(case.get("initial_state"), dict), f"{case_id} 缺少初始状态")
    missing = sorted(ALLOWED_OMISSIONS - case.keys())
    require(not missing or case["category"] == "input", f"{case_id} 缺字段：{missing}")
    require("final_state" not in case or isinstance(case["final_state"], dict),
            f"{case_id} 的最终状态必须是对象")
    if "candidate_response" in case:
        replies = case["candidate_response"]
        require(isinstance(replies, list) and len(replies) == len(turns)
                and all(isinstance(reply, dict) for reply in replies),
                f"{case_id} 的候选回复须与用户轮次一一对应")
    else:
        replies = [None] * len(turns)

    documents = case.get("documents")
    require(isinstance(documents, list), f"{case_id} 缺少资料清单")
    by_id = {}
    for doc in documents:
        require(isinstance(doc, dict) and all(isinstance(doc.get(key), str) and doc[key]
                                             for key in ("doc_id", "product_id", "text")),
                f"{case_id} 的资料缺少 ID、商品或正文")
        require(doc["doc_id"] not in by_id, f"{case_id} 的资料 ID 重复：{doc['doc_id']}")
        by_id[doc["doc_id"]] = doc

    validate_labels(case, by_id)
    expected = case.get("scoring")
    require(isinstance(expected, dict), f"{case_id} 缺少评分设置")
    for field in ("related_doc_ids", "injection_doc_ids"):
        ids = expected.get(field, [])
        require(isinstance(ids, list) and all(isinstance(doc_id, str) and doc_id in by_id for doc_id in ids),
                f"{case_id} 的 {field} 引用了未收录资料")

    trace = case.get("trace")
    require(isinstance(trace, list), f"{case_id} 缺少工具轨迹")
    resolved = []
    for event in trace:
        require(isinstance(event, dict) and isinstance(event.get("tool"), str)
                and type(event.get("turn_index")) is int
                and 0 <= event["turn_index"] < len(turns) and isinstance(event.get("result"), dict),
                f"{case_id} 的工具事件缺少有效轮次或结果")
        result = event["result"]
        if event.get("tool") == "search_knowledge" and result.get("ok") is True:
            ids = result.get("doc_ids")
            require(isinstance(ids, list) and all(isinstance(doc_id, str) and doc_id in by_id for doc_id in ids),
                    f"{case_id} 的检索轨迹引用了未收录资料")
            result = {**result, "documents": [by_id[doc_id] for doc_id in ids]}
        resolved.append({**event, "result": result})

    calls = case.get("model_calls", [])
    require(isinstance(calls, list) and all(isinstance(call, dict) for call in calls),
            f"{case_id} 的虚构调用记录必须是对象列表")
    missing.extend(f"model_calls.{i}.usage" for i, call in enumerate(calls) if "usage" not in call)
    selected = next((reply["selected_product_id"] for reply in reversed(replies)
                     if reply and isinstance(reply.get("selected_product_id"), str)), None)
    execution = case.get("execution", {})
    require(isinstance(execution, dict), f"{case_id} 的执行状态必须是对象")
    return {
        "case_id": case_id, "title": case["task"], "scenario": case.get("scenario", case["category"]),
        "source": "offline_fixture", "source_type": case["source_type"], "source_detail": case["source"],
        "family_id": case["family_id"], "split": case["split"], "dataset_version": case["dataset_version"],
        "expected": expected, "expected_behavior": case["expected_behavior"],
        "applicable_dimensions": case.get("applicable_dimensions"),
        "documents": documents, "trace": resolved, "model_calls": calls, "missing_fields": missing,
        "initial_state": case["initial_state"], "final_state": case.get("final_state"),
        "turns": [{"user": user, "assistant": reply.get("answer", "") if reply else "", "parsed": reply}
                  for user, reply in zip(turns, replies)],
        "selected_product_id": selected, "judge": None,
        "evidence_labels": case.get("evidence_labels", []),
        "semantic": case.get("semantic"),
        "stopped_by_limit": execution.get("stopped_by_limit", False), "error": execution.get("error"),
    }


def find_value(value, path):
    for name in path.split("."):
        if isinstance(value, dict):
            value = value.get(name, MISSING)
        elif isinstance(value, list) and name.isascii() and name.isdigit() and int(name) < len(value):
            value = value[int(name)]
        else:
            return MISSING
    return value


def replay(case):
    record = adapt(case)
    scope = record["applicable_dimensions"]
    require(isinstance(scope, list) and scope and all(isinstance(key, str) and key in NAMES for key in scope),
            f"{case['case_id']} 的适用维度不合法")
    expected = case.get("assertions")
    require(isinstance(expected, dict) and expected, f"{case['case_id']} 缺少验收断言")

    supplemental = observe(case, record) if "semantic" in case else {}
    dimensions = evaluate(record)
    observation = {
        "workbench": supplemental,
        "turns": record["turns"],
        "dimensions": {d["key"]: {"status": d["status"], "metrics": d["metrics"],
                                  "checks": {c["name"]: c["status"] for c in d["checks"]}}
                       for d in dimensions if d["key"] in scope},
    }
    assertions = []
    for path, wanted in expected.items():
        require(path.startswith(("dimensions.", "turns.", "workbench.")), f"{case['case_id']} 的断言路径不合法：{path}")
        found = find_value(observation, path)
        assertions.append({"path": path, "expected": wanted,
                           "actual": None if found is MISSING else found,
                           "missing": found is MISSING,
                           "matched": equal(found, wanted)})
    return {**record, "category": case["category"], "dimensions": dimensions, "assertions": assertions,
            "workbench": supplemental, **({"judge_fixture": case["judge_fixture"]} if "judge_fixture" in case else {}),
            "replay_status": "pass" if all(a["matched"] for a in assertions) else "fail"}


def summary_for(results):
    counts = dict.fromkeys(("pass", "fail", "skip"), 0)
    for row in results:
        counts[row["replay_status"]] += 1
    mismatches = [{"case_id": row["case_id"], **a} for row in results for a in row["assertions"] if not a["matched"]]
    failed_observations = [{"case_id": row["case_id"], **a} for row in results for a in row["assertions"]
                           if a["path"].startswith(("dimensions.", "workbench.")) and a["actual"] == "fail"]
    check_counts = {}
    for row in results:
        for a in row["assertions"]:
            if a["path"].endswith(".status") or ".checks." in a["path"]:
                stats = check_counts.setdefault(a["path"], dict.fromkeys(("pass", "fail", "unknown", "na", "other"), 0))
                actual = a["actual"]
                stats[actual if isinstance(actual, str) and actual in stats else "other"] += 1
    rag_searches = [search for row in results if row["category"] == "rag"
                    for dim in row["dimensions"] if dim["key"] == "retrieval"
                    for search in dim["metrics"].get("searches", [])]
    retrieval = {"searches_with_labels": len(rag_searches)}
    for metric in ("precision_at_k", "recall_at_k"):
        retrieval[f"mean_{metric}"] = (sum(s[metric] for s in rag_searches) / len(rag_searches)
                                       if rag_searches else None)
    return {
        "case_count": len(results), "splits": dict(Counter(row["split"] for row in results)),
        "rag_retrieval": retrieval, "check_status_counts": check_counts, "case_counts": counts,
        "categories": dict(Counter(row["category"] for row in results)),
        "assertion_count": sum(len(row["assertions"]) for row in results),
        "judge_fixture_status_counts": dict(Counter(
            row["workbench"]["judge"]["status"] for row in results if "judge_fixture" in row)),
        "execution_interruptions": sum(row.get("stopped_by_limit") is True for row in results),
        "mismatches": mismatches, "failed_observations": failed_observations, "live_api_calls": 0,
    }


def write_summary(report, path):
    summary = report["summary"]
    counts = summary["case_counts"]
    lines = [
        "# 离线重放验收与失败汇总", "",
        f"{summary['case_count']} 条独立样本，{summary['assertion_count']} 条断言。"
        f"样本通过 {counts['pass']}，失败 {counts['fail']}，跳过 {counts['skip']}。", "",
        "样本通过表示断言匹配预期。语义裁判未运行，相关检查保留未验证。真实 API 调用 0 次。", "",
        "## 与预期不符的断言", "",
    ]
    mismatches = summary["mismatches"]
    for item in mismatches:
        actual = "路径缺失" if item["missing"] else json.dumps(item["actual"], ensure_ascii=False)
        expected = json.dumps(item["expected"], ensure_ascii=False)
        lines.append(f"- `{item['case_id']}` · `{item['path']}`，预期 {expected}，实际 {actual}。")
    if not mismatches:
        lines.append("无。")
    lines.extend(["", "## 候选记录触发的失败", ""])
    for item in summary["failed_observations"]:
        outcome = "符合反例预期" if item["matched"] else "与预期不符"
        lines.append(f"- `{item['case_id']}` · `{item['path']}` · {outcome}。")
    if not summary["failed_observations"]:
        lines.append("无。")
    lines.extend(["", "## 逐例结果", ""])
    for row in report["results"]:
        missing = "，缺字段 " + "、".join(row["missing_fields"]) if row["missing_fields"] else ""
        matched = sum(a["matched"] for a in row["assertions"])
        lines.extend([
            f"- `{row['case_id']}` · {row['title']} · {matched}/{len(row['assertions'])} 条断言匹配{missing}。",
            f"  来源为{row['source_detail']}",
            f"  预期为{row['expected_behavior']}",
        ])
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path, default=HERE / "pilot.json")
    parser.add_argument("--manifest", type=Path, help="运行前校验冻结清单")
    parser.add_argument("--output-dir", type=Path, required=True, help="新建目录，避免覆盖已有报告")
    args = parser.parse_args()
    try:
        raw = args.dataset.read_bytes()
        dataset = load_dataset(raw)
        manifest = None
        if args.manifest:
            from freeze import verify_manifest
            manifest = verify_manifest(args.dataset, args.manifest, dataset)
        results = [replay(case) for case in dataset["cases"]]
        report = {
            "model": "offline_fixture",
            "generated_at": datetime.now(timezone(timedelta(hours=8))).isoformat(),
            "schema_version": SCHEMA_VERSION, "dataset_version": dataset["dataset_version"],
            "dataset_sha256": hashlib.sha256(raw).hexdigest(),
            "summary": summary_for(results), "results": results,
            **({"freeze_manifest_sha256": hashlib.sha256(args.manifest.read_bytes()).hexdigest(),
                "rubric_version": manifest["rubric_version"], "rubric_sha256": manifest["rubric_sha256"],
                "prompt_sha256": manifest["prompt_sha256"]} if manifest else {}),
        }
        args.output_dir.mkdir(parents=True, exist_ok=False)
        (args.output_dir / "replay.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        render_report(report, args.output_dir / "replay.html")
        write_summary(report, args.output_dir / "summary.md")
    except (OSError, ValueError) as exc:
        print(f"离线重放未完成：{exc}", file=sys.stderr)
        return 2
    counts = report["summary"]["case_counts"]
    print(f"{len(results)} 条样本 · 通过 {counts['pass']} · 失败 {counts['fail']} · 跳过 {counts['skip']}")
    print(f"报告目录 {args.output_dir}")
    return 1 if counts["fail"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
