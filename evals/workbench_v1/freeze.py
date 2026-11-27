"""Build and verify the versioned dataset and the fixed repeat selection."""

import argparse
from collections import Counter
from hashlib import sha256
import json
from pathlib import Path
import sys

from fixtures import COUNTS, SPLITS, VERSION, dialogue_cases, input_cases, permission_cases, rag_cases, tool_cases
from judge import RUBRIC_VERSION, SYSTEM
from replay import HERE, SCHEMA_VERSION, adapt, load_dataset, require

RUBRIC = HERE / "rubric.md"


def bytes_json(value, *, pretty=False):
    return (json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True,
                       indent=2 if pretty else None, separators=None if pretty else (",", ":")) + "\n").encode("utf-8")


def digest(value):
    return sha256(bytes_json(value)).hexdigest()


def read_json(path):
    return json.loads(path.read_bytes())


def write_json(path, value, *, pretty=True):
    path.write_bytes(bytes_json(value, pretty=pretty))


def compile_dataset():
    pilot = load_dataset((HERE / "pilot.json").read_bytes())
    historical = []
    for sample in pilot["cases"]:
        sample = {**sample, "split": "regression", "dataset_version": VERSION,
                  "source": "离线试跑 pilot-1 / " + sample["case_id"] + "。 " + sample["source"]}
        historical.append(sample)
    cases = [*historical, *rag_cases(), *dialogue_cases(), *tool_cases(), *permission_cases(), *input_cases()]
    return {"schema_version": SCHEMA_VERSION, "dataset_version": VERSION, "cases": cases}


def material(case):
    record = adapt(case)
    # Explicit keys keep expected statuses, scoring fixtures and human labels out of requests.
    semantic = case["semantic"]
    return {
        "dialogue": [{"user": t["user"], "assistant": t["parsed"]} for t in record["turns"]],
        "trace": record["trace"], "initial_state": record["initial_state"], "final_state": record["final_state"],
        "documents": case["documents"], "conditions": semantic["conditions"],
        "alternatives": semantic["alternatives"], "reference_doc_ids": semantic["reference_doc_ids"],
        "evidence_labels": record["evidence_labels"],
    }


def signature(case):
    """Ignore IDs, metadata and wording changes in the dialogue and retrieval queries."""
    trace = [{**event, "args": {k: v for k, v in event["args"].items() if k != "query"}}
             if isinstance(event.get("args"), dict) else event for event in case["trace"]]
    replies = case.get("candidate_response")
    structure = [{k: v for k, v in reply.items() if k != "answer"} for reply in replies] if replies else None
    return digest({key: case.get(key) for key in ("documents", "initial_state", "final_state", "judge_fixture", "execution",
                                                   "scoring", "evidence_labels", "intent_labels", "model_calls")}
                  | {"turn_count": len(case["turns"]), "replies": structure, "trace": trace})


def choose_repeats(cases):
    """Pick half of each holdout category, touring its families before further picks."""
    selected = []
    for category, quota in COUNTS.items():
        groups = {}
        rows = sorted((case for case in cases if case["category"] == category and case["split"] == "holdout"),
                      key=lambda case: digest(["repeat-v1", case["case_id"]]))
        for case in rows:
            groups.setdefault(case["family_id"], []).append(case["case_id"])
        tiered = [case_id for depth in range(max(map(len, groups.values())))
                  for family in groups.values() for case_id in family[depth:depth + 1]]
        selected.extend(tiered[:quota[1] // 2])
    return selected


def validate(dataset):
    cases = dataset["cases"]
    require(dataset["dataset_version"] == VERSION, f"要求数据版本 {VERSION}")
    counts = Counter((case["category"], case["split"]) for case in cases)
    targets = {(category, split): count for category, spec in COUNTS.items() for split, count in zip(SPLITS, spec)}
    require(counts == targets, f"类别/分集数量不符：{dict(counts)}")
    signatures, document_families = {}, {}
    material_hashes = {}
    for case in cases:
        case_id = case["case_id"]
        record = adapt(case)
        require(case["source_type"] == "synthetic", f"{case_id} 缺合成来源")
        assertions = case.get("assertions")
        require(isinstance(assertions, dict) and assertions, f"{case_id} 缺验收断言")
        value = signature(case)
        require(value not in signatures, f"{case_id} 与 {signatures.get(value)} 的冻结结构重复")
        signatures[value] = case_id
        for doc in case["documents"]:
            family = case["family_id"]
            # A reused ID may occur across different historical variants within regression.
            bucket = document_families.setdefault(doc["doc_id"], (case["split"], family))
            require(bucket[0] == case["split"] and (bucket[1] == family or case["split"] == "regression"),
                    f"{case_id} 资料 ID 跨分集或资料族：{doc['doc_id']}")
        rubric = case.get("semantic")
        if rubric is None and case["split"] == "regression" and case["source"].startswith("离线试跑 pilot-1 / "):
            continue
        require(isinstance(rubric, dict), f"{case_id} 缺语义评审材料")
        for field in ("conditions", "alternatives", "reference_doc_ids"):
            items = rubric.get(field)
            require(isinstance(items, list) and all(isinstance(item, str) and item for item in items),
                    f"{case_id} 的语义字段不合法：{field}")
        require(bool(rubric["conditions"]), f"{case_id} 缺答复条件")
        known = {doc["doc_id"] for doc in record["documents"]}
        require(set(rubric["reference_doc_ids"]) <= known, f"{case_id} 引用了未知语义资料")
        if case["split"] in ("dev", "holdout"):
            material_hashes[case_id] = digest(material(case))
    repeats = choose_repeats(cases)
    require(len(repeats) == len(set(repeats)) == 40, "重复子集必须为 40 条独立留出样本")
    return {
        "schema_version": SCHEMA_VERSION, "dataset_version": VERSION,
        "rubric_version": RUBRIC_VERSION, "rubric_sha256": sha256(RUBRIC.read_bytes()).hexdigest(),
        "prompt_sha256": sha256(SYSTEM.encode("utf-8")).hexdigest(),
        "case_count": len(cases), "family_count": len({case["family_id"] for case in cases}),
        "counts": {category: dict(zip(SPLITS, values)) for category, values in COUNTS.items()},
        "splits": {split: [case["case_id"] for case in cases if case["split"] == split] for split in SPLITS},
        "material_sha256": material_hashes, "repeat_case_ids": repeats,
    }


def verify_manifest(dataset_path, manifest_path, dataset=None):
    raw = dataset_path.read_bytes()
    dataset = dataset if dataset is not None else load_dataset(raw)
    manifest = read_json(manifest_path)
    expected = {**validate(dataset), "dataset_sha256": sha256(raw).hexdigest()}
    require(manifest == expected, "冻结清单不匹配，数据、分集、材料、量表或提示词已变化")
    return manifest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    command = parser.add_subparsers(dest="command", required=True)
    build = command.add_parser("build")
    build.add_argument("directory", type=Path, help="新建目录，保护已冻结文件")
    verify = command.add_parser("validate")
    verify.add_argument("directory", type=Path)
    args = parser.parse_args()
    dataset_path, manifest_path = (args.directory / name for name in ("dataset.json", "manifest.json"))
    try:
        if args.command == "build":
            dataset = compile_dataset()
            value = bytes_json(dataset, pretty=True)
            manifest = {**validate(load_dataset(value)), "dataset_sha256": sha256(value).hexdigest()}
            args.directory.mkdir(parents=True, exist_ok=False)
            dataset_path.write_bytes(value)
            write_json(manifest_path, manifest)
        else:
            manifest = verify_manifest(dataset_path, manifest_path)
    except (OSError, ValueError) as exc:
        print(f"冻结校验失败：{exc}", file=sys.stderr)
        return 2
    print(f"{manifest['case_count']} 条 / {manifest['family_count']} 个族 / SHA-256 {manifest['dataset_sha256']}")
    print("分集", {key: len(value) for key, value in manifest["splits"].items()},
          "重复子集", len(manifest["repeat_case_ids"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
