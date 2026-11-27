"""Export blind-review packets and compare real human and judge 0–4 ratings."""

import argparse
from collections import Counter, defaultdict
import math
from pathlib import Path
from random import Random
import sys

from freeze import RUBRIC, material, read_json, write_json
from judge import DIMENSIONS, parse_rating
from repeat_score import collect, load_frozen, plan_for
from replay import HERE, require

THRESHOLDS = {"minimum_pairs": 60, "minimum_coverage": .95, "minimum_spearman": .80}


def ranked(values):
    order = sorted(range(len(values)), key=values.__getitem__)
    output = [0.0] * len(values)
    pos = 0
    while pos < len(order):
        end = pos + 1
        while end < len(order) and values[order[end]] == values[order[pos]]:
            end += 1
        rank = (pos + 1 + end) / 2
        for index in order[pos:end]:
            output[index] = rank
        pos = end
    return output


def spearman(pairs):
    if len(pairs) < 2:
        return None
    a, b = (ranked([pair[i] for pair in pairs]) for i in (0, 1))
    mid = (len(pairs) + 1) / 2
    da, db = [x - mid for x in a], [x - mid for x in b]
    denominator = math.sqrt(sum(x * x for x in da) * sum(y * y for y in db))
    return sum(x * y for x, y in zip(da, db)) / denominator if denominator else None


def intervals(pairs, case_families, draws=1000):
    groups = defaultdict(list)
    for case_id, h, j in pairs:
        groups[case_families[case_id]].append((h, j))
    if len(groups) < 2:
        return {"lower": None, "upper": None, "usable_draws": 0, "family_count": len(groups)}
    families = list(groups.values())
    random = Random(410)
    values = []
    for _ in range(draws):
        sampled = random.choices(families, k=len(families))
        value = spearman([pair for group in sampled for pair in group])
        if value is not None:
            values.append(value)
    values.sort()
    return {
        "lower": values[int((len(values) - 1) * .025)] if values else None,
        "upper": values[int((len(values) - 1) * .975)] if values else None,
        "usable_draws": len(values), "family_count": len(groups),
    }


def evaluate_pairs(case_families, human, judge, dimension=None):
    pairs, included = [], 0
    human_counts, judge_counts = Counter(), Counter()
    for case_id in case_families:
        h = human.get(case_id)
        attempt = judge[case_id]
        j = attempt["ratings"]
        scope = (dimension,) if dimension else DIMENSIONS
        for key in scope:
            human_counts[h[key]["status"] if h else "missing"] += 1
            judge_counts[j[key]["status"] if j else attempt["status"]] += 1
        eligible = [key for key in scope if h is None or h[key]["status"] != "na"]
        if not eligible:
            continue
        included += 1
        if h and j and all(h[key]["status"] == j[key]["status"] == "scored" for key in eligible):
            pairs.append((case_id, *(sum(r[key]["score"] for key in eligible) / len(eligible) for r in (h, j))))
    n = len(pairs)
    return {
        "eligible_cases": included, "pairs": n, "coverage": n / included if included else None,
        "human_rating_status_counts": dict(human_counts), "judge_rating_status_counts": dict(judge_counts),
        "spearman_rho": spearman([(h, j) for _, h, j in pairs]),
        "family_bootstrap_95": intervals(pairs, case_families),
        "exact_rate": sum(h == j for _, h, j in pairs) / n if n else None,
        "within_one_rate": sum(abs(h - j) <= 1 for _, h, j in pairs) / n if n else None,
        "severe_disagreements": [case_id for case_id, h, j in pairs if min(h, j) <= 1 and max(h, j) >= 3],
        "paired_scores": [{"case_id": case_id, "human": h, "judge": j} for case_id, h, j in pairs],
    }


def get_human(manifest, case_ids, bundle, stage):
    require(isinstance(bundle, dict) and all(bundle.get(key) == manifest[key]
            for key in ("dataset_sha256", "rubric_version", "rubric_sha256"))
            and bundle.get("stage") == stage, "人工标注版本或分集不匹配")
    mode = bundle.get("mode")
    require(mode in ("single", "dual"), "人工标注 mode 须为 single 或 dual")
    reviews, adjudications = bundle.get("reviews"), bundle.get("adjudications")
    require(isinstance(reviews, list) and isinstance(adjudications, list), "缺少 reviews 或 adjudications")
    by_case, final = defaultdict(dict), {}
    for entries, is_final in ((reviews, False), (adjudications, True)):
        for row in entries:
            require(isinstance(row, dict) and isinstance(row.get("case_id"), str)
                    and row["case_id"] in case_ids and isinstance(row.get("reviewer_id"), str)
                    and row["reviewer_id"].strip() and row.get("confidence") in ("low", "medium", "high"),
                    "人工标注缺合法样本、评审人或置信度")
            case_id, reviewer = row["case_id"], row["reviewer_id"]
            ratings = parse_rating(row.get("ratings"))
            if is_final:
                require(mode == "dual" and len(by_case[case_id]) >= 2 and case_id not in final,
                        f"{case_id} 缺两份独立评分或裁决重复")
                final[case_id] = ratings
            else:
                require(reviewer not in by_case[case_id], f"{case_id} 的评审人重复")
                by_case[case_id][reviewer] = ratings
    if mode == "single":
        require(all(len(entries) == 1 for entries in by_case.values()) and not adjudications,
                "单评模式应为每题一份评审")
        final = {case_id: next(iter(entries.values())) for case_id, entries in by_case.items()}
    exact, valid = 0, 0
    for entries in by_case.values():
        if len(entries) == 2:
            left, right = entries.values()
            for key in DIMENSIONS:
                if left[key]["status"] == right[key]["status"] == "scored":
                    valid += 1
                    exact += left[key]["score"] == right[key]["score"]
    return final, {"mode": mode, "reviewed_cases": len(by_case), "final_cases": len(final),
                   "dual_valid_dimension_pairs": valid, "dual_exact_rate": exact / valid if valid else None}


def annotation_packet(dataset, manifest, stage):
    selected = set(manifest["splits"][stage])
    stamp = {key: manifest[key] for key in ("dataset_sha256", "rubric_version", "rubric_sha256")}
    cases = [{"case_id": case["case_id"], "material_sha256": manifest["material_sha256"][case["case_id"]],
              "material": material(case)} for case in dataset["cases"] if case["case_id"] in selected]
    return {**stamp, "stage": stage, "rubric": RUBRIC.read_text(encoding="utf-8"), "cases": cases}, {
        **stamp, "stage": stage, "mode": None, "reviews": [], "adjudications": []}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--frozen", type=Path, default=HERE / "frozen")
    commands = parser.add_subparsers(dest="command", required=True)
    export = commands.add_parser("export")
    export.add_argument("stage", choices=("dev", "holdout"))
    export.add_argument("output", type=Path)
    compare = commands.add_parser("compare")
    compare.add_argument("human", type=Path)
    compare.add_argument("plan", type=Path)
    compare.add_argument("bundle", type=Path)
    compare.add_argument("output", type=Path)
    args = parser.parse_args()
    try:
        dataset, manifest = load_frozen(args.frozen)
        if args.command == "export":
            packet, template = annotation_packet(dataset, manifest, args.stage)
            args.output.mkdir(parents=True, exist_ok=False)
            write_json(args.output / "packet.json", packet)
            write_json(args.output / "human_labels.template.json", template)
        else:
            plan = read_json(args.plan)
            require(isinstance(plan, dict) and plan.get("stage") in ("dev", "holdout"), "标注对齐要求单次评分计划")
            stage = plan["stage"]
            require(plan == plan_for(dataset, manifest, stage, plan.get("config"), "provider_return"),
                    "评分计划与冻结材料不一致")
            labels, review_summary = get_human(manifest, plan["cases"], read_json(args.human), stage)
            attempts = {a["case_id"]: a for a in collect(plan, read_json(args.bundle))}
            families = {c["case_id"]: c["family_id"] for c in dataset["cases"] if c["case_id"] in plan["cases"]}
            main_metrics = evaluate_pairs(families, labels, attempts)
            comparable = stage == "holdout" and main_metrics["spearman_rho"] is not None
            gate = ("pass" if main_metrics["pairs"] >= THRESHOLDS["minimum_pairs"]
                    and main_metrics["coverage"] >= THRESHOLDS["minimum_coverage"]
                    and main_metrics["spearman_rho"] >= THRESHOLDS["minimum_spearman"]
                    else "fail") if comparable else "pending"
            args.output.mkdir(parents=True, exist_ok=False)
            write_json(args.output / "alignment.json", {
                "stage": stage, "status": gate, "thresholds": THRESHOLDS,
                "config": plan["config"], "dataset_sha256": plan["dataset_sha256"],
                "rubric_version": plan["rubric_version"], "rubric_sha256": plan["rubric_sha256"],
                "prompt_sha256": plan["prompt_sha256"], "review": review_summary,
                "main": main_metrics, "dimensions": {d: evaluate_pairs(families, labels, attempts, d) for d in DIMENSIONS},
            })
            print(f"{stage} / 有效配对 {main_metrics['pairs']} / {gate}")
    except (OSError, ValueError) as exc:
        print(f"人工对齐处理失败：{exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
