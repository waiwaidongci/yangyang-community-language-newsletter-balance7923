"""Verify constrained issue composition across translated editions."""
from service.domain import language_balance
from tests.test_domain_workflow import Workbench


class NewsletterTests(Workbench):
    def setUp(self):
        super().setUp()
        self.rows = [language_balance.normalize(row) for row in self.feed["rows"][:-1]]
        self.query = language_balance.query({name: self.plan[name] for name in language_balance.REQUIRED})
        self.publication = self.plan["start_at"]
        self.end = self.plan["end_at"]

    def test_packing_prioritizes_languages_with_less_previous_coverage(self):
        good, omissions = language_balance.propose(self.rows, self.query, {}, self.publication, self.end, [])
        first = good[0]
        self.assertEqual(first["evidence"]["language_counts"], {"es": 1, "so": 1})
        self.assertEqual(first["evidence"]["words"], 67)
        self.assertEqual(omissions["old-sign"], "notice_expired_before_issue")

    def test_all_required_topics_need_room_in_the_issue(self):
        tiny = self.query | {"space": 58}
        options, omissions = language_balance.propose(self.rows, tiny, {}, self.publication, self.end, [])
        self.assertEqual(options, [])
        self.assertEqual(omissions[tiny["issue"]], "required_topics_not_feasible")

    def test_selects_at_most_one_written_edition_per_story(self):
        variants, _ = language_balance.editions(self.rows[0], None, self.query, self.publication)
        request = self.query | {"required_topics": ["transit"]}
        alternatives = language_balance.packing([variants], request, self.publication)
        self.assertTrue(alternatives)
        self.assertTrue(all(len(entries) == 1 for _, entries in alternatives))

    def test_only_cleared_language_versions_are_candidates(self):
        candidates, _ = language_balance.editions(self.rows[1], None, self.query, self.publication)
        self.assertEqual([item["language"] for item in candidates], ["so"])

    def test_new_issue_claim_blocks_competing_layout(self):
        busy = [{"subject": self.query["issue"], "start_at": self.publication, "end_at": self.end}]
        matches, reasons = language_balance.propose(self.rows, self.query, {}, self.publication, self.end, busy)
        self.assertEqual(matches, [])
        self.assertEqual(reasons[self.query["issue"]], "issue_already_assigned")

    def test_urgency_sorts_final_layout_in_reading_order(self):
        self.start()
        proposal = self.run_step(3)
        ordering = proposal["options"][0]["evidence"]["editions"]
        self.assertEqual([row["id"] for row in ordering], ["bus-change", "hall-reopen"])
        self.assertTrue(ordering[0]["urgent"])
