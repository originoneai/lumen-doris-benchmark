import json
from pathlib import Path
import tempfile
import unittest

from lumen_bench.doris import verify_database_name
from lumen_bench.grading import grade, load_lines, summarize
from lumen_bench.scenario import plan_run
from lumen_bench.model import CONTRACT
from lumen_bench.oracle import Query, from_journals
from lumen_bench.suite import assemble, export, package_release, prepare


class RetailContractTest(unittest.TestCase):
    def test_current_release_and_local_data_cross_checks(self):
        _, warehouse, _, gold, _, report = assemble("retail", CONTRACT["default_seed"])
        self.assertGreaterEqual(report["tables"], 150)
        self.assertEqual(report["tables"], report["connected_tables"])
        self.assertEqual(report["reference_checks"], report["sqlite_reference_checks"])
        self.assertEqual(report["etl_jobs"], report["sqlite_etl_cross_checks"])
        self.assertEqual({row["rule"] for row in gold}, {"numeric", "exact", "review"})
        self.assertTrue(warehouse.facts["return_case"].upstream)

    def test_candidate_bundle_has_no_gold_and_rebuilds_identically(self):
        with tempfile.TemporaryDirectory() as tmp:
            first = Path(tmp) / "first"
            second = Path(tmp) / "second"
            status = export("retail", CONTRACT["default_seed"], first)
            self.assertEqual(status, export("retail", CONTRACT["default_seed"], second))
            self.assertFalse((first / "candidate" / "evaluator").exists())
            tasks = load_lines(first / "candidate" / "tasks.jsonl")
            self.assertTrue(all(set(row) == {"id", "family", "objective", "role", "tags", "turns"} for row in tasks))
            self.assertTrue((first / "evaluator" / "gold.jsonl").is_file())
            self.assertEqual(json.loads((first / "manifest.json").read_text()), status)
            with self.assertRaises(FileExistsError):
                export("retail", CONTRACT["default_seed"], first)

    def test_provisioner_rejects_any_non_fixture_database(self):
        verify_database_name(CONTRACT["databases"]["retail"]["name"])
        for name in ("default", "information_schema", "lumen_bench_unapproved_v1"):
            with self.assertRaises(ValueError):
                verify_database_name(name)

    def test_retail_rpt02_turn2_covers_full_q4(self):
        _, _, _, gold, _, _ = assemble("retail", CONTRACT["default_seed"])
        turn1 = next(r for r in gold if r["case"] == "retail/RPT-02" and r["turn"] == 1 and r["check"] == "by_carrier")
        turn2 = next(r for r in gold if r["case"] == "retail/RPT-02" and r["turn"] == 2 and r["check"] == "carrier_hours")
        self.assertEqual({row["key"][0] for row in turn1["expected"]}, {row["key"][0] for row in turn2["expected"]})

    def test_retail_online_channel_class_matches_exp01(self):
        _, warehouse, _, gold, _, _ = assemble("retail", CONTRACT["default_seed"])
        online_names = {row["name"] for row in warehouse.dimensions["channel"].rows if row["class"] == "线上"}
        exp01 = next(r for r in gold if r["case"] == "retail/EXP-01" and r["turn"] == 3 and r["check"] == "dec_channel")
        self.assertEqual(online_names, {"直营商城", "直营网店", "内容电商"})
        self.assertEqual({row["key"][0] for row in exp01["expected"]}, online_names)

    def test_modeling_chains_have_genuine_many_to_one_cardinality(self):
        chains = {
            "retail": "return_case",
            "manufacturing": "quality_inspection",
            "logistics": "delivery_attempt",
            "subscription": "revenue_posting",
            "wholesale": "return_case",
        }
        for key, child in chains.items():
            with self.subTest(dataset=key, child=child):
                _, warehouse, _, _, _, _ = assemble(key, CONTRACT["default_seed"])
                rows = warehouse.facts[child].rows
                unique_parents = {row["parent_record_id"] for row in rows}
                self.assertLess(len(unique_parents), len(rows))

    def test_default_seed_ranked_queries_have_no_cutoff_ties(self):
        for key in CONTRACT["databases"]:
            domain, journals, _, cases = prepare(key, CONTRACT["default_seed"])
            for c in cases:
                for t in c.turns:
                    for ch in t.checks:
                        if isinstance(ch.query, Query) and ch.query.top:
                            full_q = Query(
                                ch.query.process, ch.query.op, ch.query.field, ch.query.where, ch.query.group, 0
                            )
                            full_res = sorted(
                                from_journals(domain, journals, full_q),
                                key=lambda r: (-float(r["value"]), r["key"]),
                            )
                            k = ch.query.top
                            if len(full_res) > k:
                                self.assertNotEqual(
                                    full_res[k - 1]["value"],
                                    full_res[k]["value"],
                                    f"cutoff tie on {key}/{c.key} {ch.key}",
                                )

    def test_package_release_reproduces_contract_sha256(self):
        contract_sums = (Path(__file__).resolve().parents[1] / "contracts" / "release-v1.sha256").read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory() as tmp:
            first = Path(tmp) / "r1"
            second = Path(tmp) / "r2"
            package_release(first, CONTRACT["default_seed"])
            package_release(second, CONTRACT["default_seed"])
            self.assertEqual((first / "SHA256SUMS.txt").read_text(encoding="utf-8"), contract_sums)
            self.assertEqual((second / "SHA256SUMS.txt").read_text(encoding="utf-8"), contract_sums)


class IndustryMatrixTest(unittest.TestCase):
    def test_each_industry_has_its_own_warehouse_and_full_coverage(self):
        databases = set()
        positive_cases = 0
        negative_cases = 0
        legacy_sizes = []
        for key in CONTRACT["databases"]:
            with self.subTest(dataset=key):
                domain, warehouse, tasks, _, _, report = assemble(key, CONTRACT["default_seed"])
                self.assertNotIn(report["database"], databases)
                databases.add(report["database"])
                self.assertGreaterEqual(report["tables"], CONTRACT["minimum_business_tables"])
                self.assertEqual(report["connected_tables"], report["tables"])
                self.assertEqual(report["reference_checks"], report["sqlite_reference_checks"])
                self.assertEqual(report["etl_jobs"], report["sqlite_etl_cross_checks"])
                self.assertGreaterEqual(len({p.source for p in domain.processes}), 5)
                self.assertEqual(len(warehouse.facts), len(domain.processes))
                self.assertTrue(
                    all(len(x["turns"]) >= 3 for x in tasks if x["family"] in {"multi_turn", "explore", "report"})
                )
                positive_cases += report["tasks"] - report["coverage"]["counterexample"]
                negative_cases += report["coverage"]["counterexample"]
                legacy_sizes.append(report["legacy_marts"])
        self.assertEqual(len(databases), 5)
        self.assertGreaterEqual(positive_cases, 110)
        self.assertGreaterEqual(negative_cases, 30)
        self.assertEqual(legacy_sizes, sorted(set(legacy_sizes)))

    def test_wholesale_retains_duplicates_bad_sql_and_obfuscated_metadata(self):
        domain, warehouse, _, _, _, report = assemble("wholesale", CONTRACT["default_seed"])
        self.assertEqual(report["commented_columns"], 0)
        self.assertGreater(report["obfuscated_field_columns"], 1000)
        self.assertGreaterEqual(report["legacy_marts"], 25)
        self.assertGreaterEqual(report["duplicate_legacy_groups"], 3)
        self.assertTrue({"test", "ceshi"} <= warehouse.tables.keys())
        self.assertTrue({"replay", "fanout", "unit_scale", "scope_loss"} <= set(report["known_issue_types"]))
        self.assertLess(sum(map(len, domain.documents.values())), 160)
        for name, sql in warehouse.etl.items():
            self.assertNotIn("event_count", sql, f"English alias leaked in wholesale ETL {name}")
            self.assertNotIn("total_", sql, f"English alias leaked in wholesale ETL {name}")
            target = warehouse.tables[name]
            for col in target.columns[len(target.keys) :]:
                self.assertIn(f"AS `{col.name}`", sql, f"ETL {name} missing target alias {col.name}")

    def test_logistics_delivery_confirmation_has_unique_parent_per_parcel(self):
        _, warehouse, _, _, _, _ = assemble("logistics", CONTRACT["default_seed"])
        rows = warehouse.facts["delivery_confirmation"].rows
        self.assertEqual(len({row["parent_record_id"] for row in rows}), len(rows))

    def test_second_seed_changes_data_and_still_supports_each_task(self):
        for key in CONTRACT["databases"]:
            with self.subTest(dataset=key):
                report = assemble(key, 7720)[-1]
                self.assertEqual(report["reference_checks"], report["sqlite_reference_checks"])


class GradingTest(unittest.TestCase):
    def test_grade_preserves_ranking_and_requires_independent_review(self):
        key = {"case": "demo", "turn": 1}
        ranking = [{"key": ["区域一"], "value": "2"}, {"key": ["区域二"], "value": "1"}]
        gold = [
            {**key, "check": "rank", "rule": "numeric", "ordered": True, "expected": ranking},
            {**key, "check": "piece", "rule": "review"},
            {**key, "check": "decision", "rule": "exact", "expected": "clarify"},
        ]
        observed = [
            {**key, "check": "rank", "value": ranking[::-1]},
            {**key, "check": "piece", "performer": "x", "reviewer": "x", "evidence": "report", "outcome": "pass"},
        ]
        self.assertEqual([r["status"] for r in grade(gold, observed)], ["fail", "review_pending", "missing"])
        observed[0]["value"] = ranking
        observed[1]["reviewer"] = "different"
        observed.append({**key, "check": "decision", "value": "clarify"})
        self.assertTrue(all(r["status"] == "pass" for r in grade(gold, observed)))


class ScenarioPackageTest(unittest.TestCase):
    def test_isolated_long_cases_bind_release_without_exposing_answers(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            bundle = base / "bundle"
            export("retail", CONTRACT["default_seed"], bundle)
            first = plan_run(bundle, base / "one", ("retail/RPT-01", "retail/EXP-01"))
            second = plan_run(bundle, base / "two", ("retail/RPT-01",))
            self.assertNotEqual(first["run"], second["run"])
            self.assertEqual(len(first["cases"]), 2)
            for item in first["cases"]:
                plan_file = base / "one" / item["plan"]
                plan = json.loads(plan_file.read_text())
                self.assertEqual(plan["status"], "planned")
                self.assertEqual(plan["fixture"]["candidate_sha256"], first["candidate_sha256"])
                self.assertEqual(len(plan["inputs"]), 3)
                self.assertEqual(plan["workflow"][-2]["actor"], "independent_reviewer")
                self.assertEqual(plan["workflow"][-1]["step"], "delivery")
                for name in plan["inputs"]:
                    prompt = (plan_file.parent / name).read_text()
                    self.assertNotIn(plan["id"], prompt)
                self.assertFalse((plan_file.parent / "evaluator").exists())
            with (bundle / "candidate" / "tasks.jsonl").open("a", encoding="utf-8") as out:
                out.write("\n")
            with self.assertRaises(ValueError):
                plan_run(bundle, base / "three")

    def test_missing_check_keeps_case_incomplete_in_score(self):
        tasks = [{"id": "retail/RPT-01", "family": "report"}]
        checks = [
            {"case": "retail/RPT-01", "status": "pass"},
            {"case": "retail/RPT-01", "status": "missing"},
        ]
        self.assertEqual(summarize(tasks, checks), {"report": {"incomplete": 1}})


if __name__ == "__main__":
    unittest.main()
