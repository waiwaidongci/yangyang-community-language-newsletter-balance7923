"""Joint newsletter settlement: attribution, two optimization figures,
finance ledger chain and the 16-way concurrent retry contract.
"""
from concurrent.futures import ThreadPoolExecutor
import json
from http.client import HTTPConnection
from pathlib import Path
import subprocess
import sys
import time
from tempfile import TemporaryDirectory
import unittest
from threading import Thread

from service.application import Application
from service.domain import joint_settlement as joint
from service.domain.workflow import ACTIONS, REPLAY_ACTIONS, configure
from service.errors import ServiceError
from service.http_api import ApiServer

ROOT = Path(__file__).resolve().parents[1]

# The canonical 三社六稿 cycle. Columns are the edges of the society triangle:
# c1 is supplied by 甲(primary)/丙(substitute), c2 by 乙(primary)/甲(sub),
# c3 by 丙(primary)/乙(sub). Every pair of societies covers all three columns.
CANONICAL_DRAFTS = [
    {"id": "A1", "society": "甲", "column": "c1", "role": "primary"},
    {"id": "C1", "society": "丙", "column": "c1", "role": "substitute"},
    {"id": "B2", "society": "乙", "column": "c2", "role": "primary"},
    {"id": "A2", "society": "甲", "column": "c2", "role": "substitute"},
    {"id": "C3", "society": "丙", "column": "c3", "role": "primary"},
    {"id": "B3", "society": "乙", "column": "c3", "role": "substitute"},
]

PRIMARY_LAYOUT = {"c1": "A1", "c2": "B2", "c3": "C3"}
SWAPPED_LAYOUT = {"c1": "C1", "c2": "B2", "c3": "C3"}  # 稿号换了，丙顶甲署名


def canonical_payload(issue="joint-canonical", layout=SWAPPED_LAYOUT, next_issue="joint-next"):
    data = {
        "issue": issue,
        "fee": 90,
        "budget": 90,
        "societies": ["甲", "乙", "丙"],
        "columns": ["c1", "c2", "c3"],
        "required_columns": ["c1", "c2", "c3"],
        "drafts": [dict(draft) for draft in CANONICAL_DRAFTS],
        "layout": dict(layout),
    }
    if next_issue is not None:
        data["next_issue"] = next_issue
    return data


def percentile(values, fraction):
    ordered = sorted(values)
    index = min(len(ordered) - 1, round(fraction * (len(ordered) - 1)))
    return ordered[index]


class JointSettlementWorkbench(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "joint.sqlite3"
        self.app = Application(self.path, configure, ACTIONS, REPLAY_ACTIONS)

    def dispatch(self, action, data, key=None):
        return self.app.dispatch(action, data, key)[0]

    def db_counts(self):
        with self.app.storage.connection() as db:
            issues = db.execute("SELECT count(*) FROM joint_issues").fetchone()[0]
            payments = db.execute("SELECT count(*) FROM joint_payments").fetchone()[0]
            advances = db.execute("SELECT count(*) FROM joint_advances").fetchone()[0]
            fee_total = db.execute(
                "SELECT coalesce(sum(amount),0) FROM joint_payments WHERE component='fee'").fetchone()[0]
            retention_total = db.execute(
                "SELECT coalesce(sum(amount),0) FROM joint_payments WHERE component='retention'").fetchone()[0]
            advance_total = db.execute(
                "SELECT coalesce(sum(amount),0) FROM joint_advances").fetchone()[0]
        return {"issues": issues, "payments": payments, "advances": advances,
                "fee_total": fee_total, "retention_total": retention_total,
                "advance_total": advance_total}


class DomainRulesTests(JointSettlementWorkbench):
    def test_canonical_cycle_lets_every_pair_complete_the_frame(self):
        result = self.dispatch("preview-joint-settlement", canonical_payload())
        self.assertEqual(result["counts"],
                         {"societies": 3, "drafts": 6, "verified_drafts": 6,
                          "columns": 3, "required_columns": 3})
        by_pair = {tuple(item["societies"]): item for item in result["pair_coverage"]
                   if len(item["societies"]) == 2}
        self.assertEqual(set(by_pair), {("甲", "乙"), ("甲", "丙"), ("乙", "丙")})
        for pair in by_pair.values():
            self.assertTrue(pair["can_complete"])
            self.assertEqual(pair["feasible_layouts"], 2)
        for item in result["pair_coverage"]:
            if len(item["societies"]) == 1:
                self.assertFalse(item["can_complete"])

    def test_swap_manuscript_number_moves_byline_to_registry_society(self):
        # A client may even assert the old nominal byline; attribution is
        # derived from the verified manuscript registry and must win.
        payload = canonical_payload()
        payload["byline"] = ["甲", "乙", "丙"]
        result = self.dispatch("settle-joint-issue", payload)
        self.assertEqual(result["status"], "settled")
        self.assertEqual(result["byline"], ["丙", "乙"])
        self.assertEqual(result["byline_text"], "丙、乙")
        self.assertNotIn("甲", result["byline"])
        self.assertEqual(result["signatories"], ["丙", "乙"])
        # 丙's C1 is the all-round substitute (supplies c1 and c3) actually on page.
        self.assertEqual(result["substitute_societies"], ["丙"])
        self.assertEqual(result["on_page_all_round_substitutes"], ["丙"])
        self.assertIn("丙", result["all_round_substitutes"])
        c1 = next(row for row in result["layout"] if row["column"] == "c1")
        self.assertEqual((c1["draft_id"], c1["society"], c1["role"]), ("C1", "丙", "substitute"))
        payments = {item["society"]: item for item in result["payments"]}
        self.assertEqual(payments["丙"]["fee_amount"], 60)
        self.assertEqual(payments["乙"]["fee_amount"], 30)
        self.assertEqual(payments["甲"]["fee_amount"], 0)

    def test_primary_layout_pays_equal_contribution_equal_pay(self):
        result = self.dispatch("settle-joint-issue",
                               canonical_payload(issue="primary-issue", layout=PRIMARY_LAYOUT,
                                                 next_issue=None))
        self.assertEqual(result["byline"], ["甲", "乙", "丙"])
        self.assertEqual(result["substitute_societies"], [])
        self.assertEqual(result["minimum_borrow"], 0)
        self.assertEqual(result["max_price_gap"], 30)
        self.assertEqual(result["contract"]["unit_base"], 30)
        self.assertEqual(result["contract"]["remainder_drafts"], 0)
        self.assertEqual({item["society"]: item["actual_paid"] for item in result["payments"]},
                         {"甲": 30, "乙": 30, "丙": 30})
        self.assertEqual(result["totals"]["fee_paid"], 90)
        self.assertEqual(result["totals"]["total_disbursed"], 90)

    def test_two_settlement_figures_for_swapped_issue(self):
        result = self.dispatch("preview-joint-settlement", canonical_payload())
        self.assertEqual(result["max_price_gap"], 30)
        self.assertEqual(result["minimum_borrow"], 30)
        # The same figures are available under the aliased field names.
        self.assertEqual(result["maximum_price_gap"], 30)
        self.assertEqual(result["alternative_price_gap"], 30)
        self.assertEqual(result["borrow_required"], 30)
        self.assertEqual(result["next_issue_borrow"], 30)
        for group in result["alternative"]["groups"]:
            if group["kind"] == "alternative":
                self.assertEqual(group["budget"], 90)
                self.assertEqual(sum(group["chosen_payments"].values()), 90)
                self.assertEqual(len(group["layouts"]), 2)

    def test_alternatives_keep_each_90_pool_split(self):
        result = self.dispatch("preview-joint-settlement", canonical_payload())
        for chosen in result["alternative"]["chosen"]:
            self.assertEqual(sum(chosen["payments"].values()), 90)
            amounts = sorted(chosen["payments"].values())
            self.assertEqual(amounts, [30, 60])

    def test_changing_frame_required_columns_and_verified_set_is_general(self):
        # A two-column frame: each society alone supplies both columns, so each
        # can publish a solo 另刊 for 90; the primary joint pays 甲 all 90 and
        # the retention floor (90 // 2 = 45) borrows 45 for 乙.
        payload = {
            "issue": "two-column",
            "fee": 90,
            "societies": ["甲", "乙"],
            "columns": ["a", "b"],
            "drafts": [
                {"id": "JA", "society": "甲", "column": "a", "role": "primary"},
                {"id": "JB", "society": "甲", "column": "b", "role": "primary"},
                {"id": "YA", "society": "乙", "column": "a", "role": "substitute"},
                {"id": "YB", "society": "乙", "column": "b", "role": "substitute"},
            ],
            "layout": {"a": "JA", "b": "JB"},
            "next_issue": "two-column-next",
        }
        result = self.dispatch("settle-joint-issue", payload)
        self.assertEqual(result["max_price_gap"], 0)
        self.assertEqual(result["minimum_borrow"], 45)
        paid = {item["society"]: item["actual_paid"] for item in result["payments"]}
        self.assertEqual(paid, {"甲": 90, "乙": 45})

        # A three-column frame with only two mandatory columns changes the span.
        partial = canonical_payload(issue="partial-required", layout={"c1": "A1", "c2": "B2"},
                                     next_issue=None)
        partial["required_columns"] = ["c1", "c2"]
        partial["drafts"] = [d for d in CANONICAL_DRAFTS if d["column"] in ("c1", "c2")]
        result = self.dispatch("preview-joint-settlement", partial)
        self.assertEqual(len(result["layout"]), 2)
        self.assertEqual(sum(row["share_amount"] for row in result["layout"]), 90)

        # An unverified manuscript can never occupy a required column.
        bad = canonical_payload(issue="unverified")
        bad["drafts"] = [dict(d, verified=False) if d["id"] in ("A1", "C1") else d
                         for d in CANONICAL_DRAFTS]
        with self.assertRaises(ServiceError) as failure:
            self.dispatch("settle-joint-issue", bad)
        self.assertEqual(failure.exception.status, 422)

    def test_input_aliases_and_chinese_identifiers(self):
        payload = {
            "期号": "中文期号-1",
            "稿酬": 90,
            "预算": 90,
            "各社": ["甲", "乙", "丙"],
            "版幅": ["栏一", "栏二", "栏三"],
            "必登栏": ["栏一", "栏二", "栏三"],
            "核验稿": [
                {"稿号": "稿甲一", "供稿社": "甲", "栏": "栏一", "角色": "主供"},
                {"稿号": "稿丙一", "供稿社": "丙", "栏": "栏一", "角色": "替补"},
                {"稿号": "稿乙二", "供稿社": "乙", "栏": "栏二", "角色": "主供"},
                {"稿号": "稿甲二", "供稿社": "甲", "栏": "栏二", "角色": "替补"},
                {"稿号": "稿丙三", "供稿社": "丙", "栏": "栏三", "角色": "主供"},
                {"稿号": "稿乙三", "供稿社": "乙", "栏": "栏三", "角色": "替补"},
            ],
            "上版": {"栏一": "稿丙一", "栏二": "稿乙二", "栏三": "稿丙三"},
            "下期期号": "中文期号-2",
        }
        result = self.dispatch("settle-joint-settlement", payload)
        self.assertEqual(result["issue"], "中文期号-1")
        self.assertEqual(result["byline"], ["丙", "乙"])
        self.assertEqual(result["minimum_borrow"], 30)
        signable = self.dispatch("next-issue-signable",
                                 {"期号": "中文期号-2", "预算": 90})
        self.assertEqual(signable["signable_amount"], 60)


class FinanceChainTests(JointSettlementWorkbench):
    def test_finance_queries_actual_paid_by_issue_and_deducts_advances(self):
        settled = self.dispatch("settle-joint-issue", canonical_payload())
        # The signed equal-contribution contract split of the 90-yuan fee.
        self.assertEqual(settled["contract_paid_by_society"], {"甲": 0, "乙": 30, "丙": 60})
        finance = self.dispatch("joint-issue-payments", {"issue": "joint-canonical"})
        # Cash actually received includes the 30 retention top-up borrowed next period.
        self.assertEqual(finance["paid"], {"甲": 30, "乙": 30, "丙": 60})
        self.assertEqual(finance["contract_paid_by_society"], {"甲": 0, "乙": 30, "丙": 60})
        self.assertEqual(finance["total_contract_paid"], 90)
        self.assertEqual(finance["total_actual_paid"], 120)
        self.assertEqual(finance["total_fee"], 90)
        self.assertEqual(finance["total_retention"], 30)
        self.assertEqual(len(finance["advances"]), 1)
        self.assertEqual(finance["advances"][0]["charge_issue"], "joint-next")
        self.assertEqual(finance["advances"][0]["society"], "甲")

        signable = self.dispatch("joint-signable-budget",
                                 {"issue": "joint-next", "budget": 90})
        self.assertEqual((signable["budget"], signable["actual_advances"],
                          signable["signable_amount"]), (90, 30, 60))

    def test_manual_advance_is_idempotent_and_accumulates(self):
        first = self.dispatch("record-joint-advance", {
            "advance_id": "manual-1", "issue": "finance", "society": "乙",
            "amount": 10, "charge_issue": "budget-period"})
        self.assertTrue(first["created"])
        second = self.dispatch("record-joint-advance", {
            "advance_id": "manual-1", "issue": "finance", "society": "乙",
            "amount": 10, "charge_issue": "budget-period"})
        self.assertTrue(second["duplicate"])
        # Same payload without an id derives a deterministic id and replays once.
        body = {"issue": "finance", "society": "丙", "amount": 20,
                "charge_issue": "budget-period"}
        one = self.dispatch("record-joint-prepayment", body)
        two = self.dispatch("record-joint-prepayment", body)
        self.assertTrue(one["created"])
        self.assertTrue(two["duplicate"])
        signable = self.dispatch("joint-signable-budget",
                                 {"issue": "budget-period", "budget": 90})
        self.assertEqual(signable["actual_advances"], 30)
        self.assertEqual(signable["signable_amount"], 60)
        listed = self.dispatch("list-joint-advances", {"charge_issue": "budget-period"})
        self.assertEqual(listed["count"], 2)

    def test_settlement_survives_application_restart(self):
        payload = canonical_payload(issue="restart-issue")
        self.dispatch("settle-joint-issue", payload)
        restarted = Application(self.path, configure, ACTIONS, REPLAY_ACTIONS)
        shown = restarted.dispatch("inspect-joint-settlement", {"issue": "restart-issue"})[0]
        self.assertEqual(shown["minimum_borrow"], 30)
        finance = restarted.dispatch("issue-payments", {"issue": "restart-issue"})[0]
        self.assertEqual(finance["paid"], {"甲": 30, "乙": 30, "丙": 60})
        listing = restarted.dispatch("list-joint-settlements", {})[0]
        self.assertEqual([item["issue"] for item in listing["settlements"]], ["restart-issue"])

    def test_unknown_issue_is_404(self):
        with self.assertRaises(ServiceError) as failure:
            self.dispatch("joint-issue-payments", {"issue": "missing"})
        self.assertEqual(failure.exception.status, 404)
        self.assertEqual(failure.exception.code, "joint_settlement_unknown")

    def test_same_issue_different_spec_conflicts(self):
        self.dispatch("settle-joint-issue", canonical_payload(issue="conflict"))
        changed = canonical_payload(issue="conflict", layout=PRIMARY_LAYOUT, next_issue=None)
        with self.assertRaises(ServiceError) as failure:
            self.dispatch("settle-joint-issue", changed)
        self.assertEqual(failure.exception.status, 409)
        self.assertEqual(failure.exception.code, "joint_issue_conflict")
        self.assertEqual(self.db_counts()["issues"], 1)


class ConcurrencyContractTests(JointSettlementWorkbench):
    def test_sixteen_way_shared_key_burst_pays_once_and_meets_p95(self):
        payload = canonical_payload(issue="burst-shared-key")

        def attempt(_):
            started = time.perf_counter()
            result, replayed = self.app.dispatch(
                "settle-joint-issue", payload, "joint-burst-key")
            return time.perf_counter() - started, result, replayed

        with ThreadPoolExecutor(max_workers=16) as pool:
            outcomes = list(pool.map(attempt, range(16)))
        latencies = [item[0] for item in outcomes]
        non_replayed = [item for item in outcomes if not item[2]]
        self.assertEqual(len(non_replayed), 1)
        first = non_replayed[0][1]
        self.assertTrue(all(item[1] == first for item in outcomes))
        self.assertLessEqual(percentile(latencies, 0.95), 1.0)

        counts = self.db_counts()
        self.assertEqual(counts["issues"], 1)
        self.assertEqual(counts["payments"], 6)  # 3 societies × fee+retention rows
        self.assertEqual(counts["advances"], 1)
        self.assertEqual(counts["fee_total"], 90)
        self.assertEqual(counts["retention_total"], 30)
        self.assertEqual(counts["advance_total"], 30)
        finance = self.dispatch("joint-issue-payments", {"issue": "burst-shared-key"})
        self.assertEqual(finance["total_actual_paid"], 120)

    def test_sixteen_way_distinct_keys_same_issue_domain_dedupes(self):
        payload = canonical_payload(issue="burst-distinct-keys")

        def attempt(index):
            started = time.perf_counter()
            result, _ = self.app.dispatch(
                "settle-joint-issue", payload, f"key-{index}")
            return time.perf_counter() - started, result

        with ThreadPoolExecutor(max_workers=16) as pool:
            outcomes = list(pool.map(attempt, range(16)))
        latencies = [item[0] for item in outcomes]
        self.assertTrue(all(item[1] == outcomes[0][1] for item in outcomes))
        self.assertLessEqual(percentile(latencies, 0.95), 1.0)
        counts = self.db_counts()
        self.assertEqual(counts["issues"], 1)
        self.assertEqual(counts["fee_total"], 90)
        self.assertEqual(counts["retention_total"], 30)
        self.assertEqual(counts["advances"], 1)

    def test_sixteen_way_keyless_retries_return_same_settlement(self):
        payload = canonical_payload(issue="burst-keyless")

        def attempt(_):
            started = time.perf_counter()
            result, _ = self.app.dispatch("settle-joint-issue", payload)
            return time.perf_counter() - started, result

        with ThreadPoolExecutor(max_workers=16) as pool:
            outcomes = list(pool.map(attempt, range(16)))
        self.assertTrue(all(item[1] == outcomes[0][1] for item in outcomes))
        self.assertLessEqual(percentile([item[0] for item in outcomes], 0.95), 1.0)
        self.assertEqual(self.db_counts()["issues"], 1)


class HttpAndCliTests(JointSettlementWorkbench):
    def test_http_settle_and_finance_over_threaded_server(self):
        api = ApiServer(("127.0.0.1", 0), self.app)
        self.addCleanup(api.server_close)
        worker = Thread(target=api.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        worker.start()
        self.addCleanup(worker.join, 2)
        self.addCleanup(api.shutdown)

        def post(action, body, key=None):
            conn = HTTPConnection(*api.server_address, timeout=5)
            headers = {"Content-Type": "application/json"}
            if key:
                headers["Idempotency-Key"] = key
            conn.request("POST", f"/v1/actions/{action}", json.dumps(body, ensure_ascii=False).encode(),
                         headers)
            response = conn.getresponse()
            data = json.loads(response.read())
            conn.close()
            return response.status, data

        status, body = post("settle-joint-issue", canonical_payload(issue="http-issue"), "http-key")
        self.assertEqual(status, 200)
        self.assertFalse(body["replayed"])
        self.assertEqual(body["result"]["minimum_borrow"], 30)
        status, replay = post("settle-joint-issue", canonical_payload(issue="http-issue"), "http-key")
        self.assertEqual(status, 200)
        self.assertTrue(replay["replayed"])
        status, finance = post("joint-issue-payments", {"issue": "http-issue"})
        self.assertEqual(status, 200)
        self.assertEqual(finance["result"]["paid"]["丙"], 60)

    def test_cli_subcommand_discovers_and_runs_joint_action(self):
        completed = subprocess.run(
            [sys.executable, "-m", "service", "--db", str(self.path),
             "settle-joint-issue", "--json",
             json.dumps(canonical_payload(issue="cli-issue"), ensure_ascii=False)],
            check=False, capture_output=True, text=True, cwd=str(ROOT),
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        parsed = json.loads(completed.stdout)
        self.assertEqual(parsed["result"]["issue"], "cli-issue")
        self.assertEqual(parsed["result"]["byline"], ["丙", "乙"])
        actions = subprocess.run(
            [sys.executable, "-m", "service", "--db", str(self.path), "actions"],
            check=True, capture_output=True, text=True, cwd=str(ROOT),
        )
        listed = json.loads(actions.stdout)["actions"]
        for name in ("settle-joint-issue", "joint-issue-payments", "joint-signable-budget",
                     "record-joint-advance", "preview-joint-settlement"):
            self.assertIn(name, listed)

    def test_joint_demo_scenario_fixture_plays(self):
        from service.scenario import load_steps, play
        steps = load_steps(ROOT / "fixtures" / "joint-settlement-demo.json")
        result = play(self.app, steps)
        self.assertGreaterEqual(result["passed"], 10)
        self.assertTrue(all(step.action in ACTIONS for step in steps))


class ModuleApiTests(unittest.TestCase):
    def test_compatibility_module_exports_core_api(self):
        from service.domain import joint
        from service import joint_settlement as top_level
        self.assertTrue(callable(joint.settle))
        self.assertTrue(callable(joint.payments_by_issue))
        self.assertIn("settle-joint-issue", joint.ACTIONS)
        self.assertIn("settle-joint-issue", top_level.ACTIONS)
        self.assertIn("settle-joint-issue", ACTIONS)
        self.assertIn("settle-joint-issue", REPLAY_ACTIONS)

    def test_pure_math_distributes_fee_exactly(self):
        entries = [{"society": "甲"}, {"society": "乙"}, {"society": "丙"}]
        amounts, by_society = joint.share_allocation(entries, 90)
        self.assertEqual(amounts, [30, 30, 30])
        self.assertEqual(sum(amounts), 90)
        entries4 = [{"society": "a"}, {"society": "b"}, {"society": "c"}, {"society": "d"}]
        amounts, _ = joint.share_allocation(entries4, 90)
        self.assertEqual(amounts, [23, 23, 22, 22])
        self.assertEqual(sum(amounts), 90)


if __name__ == "__main__":
    unittest.main()
