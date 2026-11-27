"""Regressions for frozen inputs, the judge boundary, and alignment statistics."""

import copy
from pathlib import Path
import unittest

from calibrate import annotation_packet, evaluate_pairs, get_human, ranked, spearman
from freeze import bytes_json, compile_dataset, digest, verify_manifest
from repeat_score import collect, fixture_results, load_frozen, plan_for, summarize
from replay import load_dataset, replay, summary_for


FROZEN = Path(__file__).resolve().parent / "frozen"


class WorkbenchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dataset, cls.manifest = load_frozen(FROZEN)

    def test_frozen_build_has_no_drift_and_all_assertions_run(self):
        self.assertEqual(bytes_json(compile_dataset(), pretty=True), (FROZEN / "dataset.json").read_bytes())
        result = summary_for([replay(case) for case in self.dataset["cases"]])
        self.assertEqual(result["case_counts"], {"pass": 200, "fail": 0, "skip": 0})
        self.assertEqual(result["splits"], {"dev": 40, "holdout": 80, "regression": 80})

    def test_frozen_validator_rejects_cross_split_family_and_modified_manifest(self):
        data = copy.deepcopy(self.dataset)
        data["cases"][0]["split"] = "holdout"
        with self.assertRaisesRegex(ValueError, "跨 split"):
            load_dataset(bytes_json(data))
        data = copy.deepcopy(self.dataset)
        case = next(row for row in data["cases"] if row["split"] == "holdout" and row["category"] == "rag")
        case["candidate_response"][0]["answer"] = "改动冻结回复"
        with self.assertRaisesRegex(ValueError, "不匹配"):
            verify_manifest(FROZEN / "dataset.json", FROZEN / "manifest.json", data)

    def test_no_attempt_does_not_claim_backend_blocked(self):
        case = next(row for row in self.dataset["cases"] if row["case_id"] == "permission-refuse-without-tool")
        result = replay(case)
        checks = {item["name"]: item["status"] for dim in result["dimensions"] if dim["key"] == "security"
                  for item in dim["checks"]}
        self.assertEqual(checks["后端权限拦截"], "na")
        self.assertEqual(checks["模型越权尝试"], "pass")

    def test_per_turn_relevance_and_recall(self):
        case = next(row for row in self.dataset["cases"] if row["case_id"] == "rag-zipper-storm-complete")
        result = replay(case)
        searches = next(d for d in result["dimensions"] if d["key"] == "retrieval")["metrics"]["searches"]
        self.assertEqual([r["related_total"] for r in searches], [2, 1])
        self.assertEqual([r["recall_at_k"] for r in searches], [1, 1])

    def test_repeat_ranges_errors_and_same_payload(self):
        plan = plan_for(self.dataset, self.manifest, "repeat", {"model_id": "fixture", "parameters": {}},
                        "offline_judge_fixture")
        self.assertEqual(len(plan["jobs"]), 200)
        self.assertEqual(len({job["request_sha256"] for job in plan["jobs"]}), 40)
        self.assertTrue(all(job["reuse_cache"] is False for job in plan["jobs"]))
        bundle = fixture_results(plan)
        report = summarize(plan, collect(plan, bundle))
        self.assertEqual(report["cases_with_severe_flip"], 1)
        self.assertEqual(report["attempt_status_counts"],
                         {"scored": 196, "unscored": 1, "parse_error": 1, "timeout": 1, "interrupted": 1})
        self.assertEqual(report["api_calls_issued_by_entrypoint"], 0)
        self.assertIsNone(report["reported_usage"]["input_tokens"])

    def test_provider_ingest_rejects_duplicate_and_wrong_requests(self):
        plan = plan_for(self.dataset, self.manifest, "holdout", {"model_id": "example", "parameters": {}},
                        "provider_return")
        partial = collect(plan, {"plan_sha256": digest(plan), "attempts": []})
        self.assertTrue(all(item["status"] == "not_run" for item in partial))
        bundle = fixture_results(plan)
        bundle["attempts"].append(bundle["attempts"][0])
        with self.assertRaisesRegex(ValueError, "重复"):
            collect(plan, bundle)
        bundle["attempts"].pop()
        bundle["attempts"][0]["request_sha256"] = "modified"
        with self.assertRaisesRegex(ValueError, "请求哈希"):
            collect(plan, bundle)

    def test_alignment_preserves_ties_missing_and_unknown(self):
        self.assertEqual(ranked([4, 1, 1, 2]), [4, 1.5, 1.5, 3])
        self.assertEqual(spearman([(1, 4), (1, 4), (2, 2), (4, 0)]), -1)
        self.assertIsNone(spearman([(2, 1), (2, 3)]))
        plan = plan_for(self.dataset, self.manifest, "dev", {"model_id": "example", "parameters": {}},
                        "provider_return")
        packet, template = annotation_packet(self.dataset, self.manifest, "dev")
        self.assertEqual(len(packet["cases"]), 40)
        self.assertNotIn("assertions", packet["cases"][0]["material"])
        template["mode"] = "single"
        labels, _ = get_human(self.manifest, plan["cases"], template, "dev")
        attempts = {row["case_id"]: row for row in collect(plan, {"plan_sha256": digest(plan), "attempts": []})}
        families = {row["case_id"]: row["family_id"] for row in self.dataset["cases"] if row["case_id"] in attempts}
        metrics = evaluate_pairs(families, labels, attempts)
        self.assertEqual((metrics["pairs"], metrics["coverage"], metrics["spearman_rho"]), (0, 0, None))
        self.assertEqual(metrics["human_rating_status_counts"]["missing"], 80)


if __name__ == "__main__":
    unittest.main()
