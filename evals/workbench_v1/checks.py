"""Structured checks added to the seven-dimension replay."""

from judge import parse_attempt


def require(condition, message):
    if not condition:
        raise ValueError(message)


def equal(actual, expected):
    return actual == expected and isinstance(actual, bool) == isinstance(expected, bool)


def validate_labels(case, doc_ids):
    case_id = case["case_id"]
    turn_count = len(case["turns"])
    for key in ("evidence_labels", "intent_labels"):
        labels = case.get(key, [])
        require(isinstance(labels, list), f"{case_id} 的 {key} 必须为数组")
        seen = set()
        for label in labels:
            index = label.get("turn_index") if isinstance(label, dict) else None
            require(type(index) is int and 0 <= index < turn_count and index not in seen,
                    f"{case_id} 的 {key} 存在非法或重复轮次")
            seen.add(index)
            if key == "intent_labels":
                fields = label.get("fields")
                require(isinstance(fields, dict) and fields
                        and all(isinstance(values, list) and values for values in fields.values()),
                        f"{case_id} 的 {key} 缺可接受的结构化字段值")
            else:
                for field in ("relevant_doc_ids", "required_doc_ids"):
                    ids = label.get(field)
                    require(isinstance(ids, list)
                            and all(isinstance(doc_id, str) and doc_id in doc_ids for doc_id in ids)
                            and len(ids) == len(set(ids)), f"{case_id} 的 {field} 包含重复或未知资料")
                require(set(label["required_doc_ids"]) <= set(label["relevant_doc_ids"]),
                        f"{case_id} 的必要资料须属于相关资料集合")


def evidence_observations(record):
    observations = []
    for row in record["evidence_labels"]:
        index = row["turn_index"]
        required = set(row["required_doc_ids"])
        available = {doc["doc_id"] for event in record["trace"] if event["tool"] == "search_knowledge"
                     and event["turn_index"] <= index and event["result"].get("ok") is True
                     for doc in event["result"]["documents"]}
        parsed = record["turns"][index]["parsed"]
        citations = parsed.get("citations", []) if parsed is not None else []
        valid_list = isinstance(citations, list) and all(isinstance(item, str) for item in citations)
        cited = set(citations) if valid_list else set()
        uncited = sorted(required - cited)
        unavailable = sorted(cited - available)
        if parsed is None:
            status = "unknown"
        elif not required and not citations:
            status = "na"
        else:
            status = "pass" if valid_list and not uncited and not unavailable else "fail"
        observations.append({"turn_index": index, "status": status, "uncited_required_ids": uncited,
                             "unavailable_citations": unavailable, "semantic_fidelity": "unknown"})
    return observations


def intent_observations(case, record):
    observations = []
    for row in case.get("intent_labels", []):
        index = row["turn_index"]
        parsed = record["turns"][index]["parsed"] or {}
        missing, mismatches = [], {}
        for field, allowed in row["fields"].items():
            if field not in parsed:
                missing.append(field)
            elif not any(equal(parsed[field], option) for option in allowed):
                mismatches[field] = {"actual": parsed[field], "allowed": allowed}
        status = "fail" if mismatches else "unknown" if missing else "pass"
        observations.append({"turn_index": index, "status": status, "missing_fields": missing,
                             "mismatches": mismatches, "semantic_completion": "unknown"})
    return observations


def observe(case, record):
    execution = case.get("execution", {})
    require(isinstance(execution, dict) and not (set(execution) - {"stopped_by_limit", "error"}),
            f"{case['case_id']} 的执行状态不合法")
    judge = case.get("judge_fixture", {})
    require(isinstance(judge, dict), f"{case['case_id']} 的裁判解析 fixture 必须是对象")
    return {"evidence": evidence_observations(record), "intent": intent_observations(case, record),
            "execution": {"status": "interrupted" if execution.get("stopped_by_limit") else
                          "api_error" if execution.get("error") else "completed"},
            "judge": parse_attempt(judge)}
