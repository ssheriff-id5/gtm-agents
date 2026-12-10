import json
import os
import tempfile
import unittest
from datetime import datetime, timezone

os.environ.pop("REVOPS_MODE", None)  # tests always run dry

from lib import email_triage, lead_triage  # noqa: E402

FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "contact_threads.json")
NOW = datetime(2099, 1, 2, tzinfo=timezone.utc)

ASSESSMENT = {
    "lead_id": "bbb0000000000002", "verdict": "Lead", "score": 7, "route_to": "Partnerships",
    "verdict_reasons": ["Named person at a publisher asking to integrate"],
    "take": "Example News (40 sites) wants the ID5 ID in Prebid.",
    "contact": {"linkedin_url": None, "linkedin_confidence": "Not found", "role": "Programmatic lead (self-described)",
                "tenure": None, "responsibilities": None},
    "company": {"name": "Example News", "what_they_do": "Regional news publisher (40 sites)", "type": "Publisher"},
    "needs": "Add the ID5 ID to Prebid across 40 sites.", "offerings": ["Identify"], "fit": "High",
    "fit_rationale": "Identify is free for publishers.", "score_rationale": "High fit; size unverified.",
}


class EmailTriageTests(unittest.TestCase):
    def setUp(self):
        self.posted = tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False)
        self.posted.write("Satiesh joined the channel")
        self.posted.close()

    def pending(self, history=None):
        if history is not None:
            with open(self.posted.name, "w") as fh:
                fh.write(history)
        return email_triage.pending_emails(FIXTURE, self.posted.name, now=NOW)

    def test_opt_outs_auto_replies_and_id5_mail_never_reach_claude(self):
        pending, ignored = self.pending()
        self.assertEqual([b["lead_id"] for b in pending], ["bbb0000000000002", "eee0000000000006"])
        reasons = {i["thread_id"]: i["reason"] for i in ignored}
        self.assertIn("privacy-request service", reasons["aaa0000000000001"])
        self.assertIn("auto-reply", reasons["ccc0000000000004"])
        self.assertIn("opt-out", reasons["ddd0000000000005"])

    def test_brief_is_first_inbound_message_with_group_footer_stripped(self):
        brief = self.pending()[0][0]
        self.assertEqual(brief["email"], "maria@example-news.test")
        self.assertEqual(brief["from_name"], "Maria Rossi")
        self.assertTrue(brief["message"].endswith("Maria"))
        self.assertNotIn("Google Groups", brief["message"])

    def test_posted_threads_are_skipped(self):
        pending, _ = self.pending("… · Gmail thread ID: bbb0000000000002")
        self.assertEqual([b["lead_id"] for b in pending], ["eee0000000000006"])

    def test_render(self):
        brief = email_triage.find_email("bbb0000000000002", FIXTURE)
        out = email_triage.render(brief, email_triage.validate_email_assessment(dict(ASSESSMENT)))
        self.assertTrue(out["main"].startswith("🟢 *Lead · 7/10* — *Example News*"))
        self.assertIn("📧 Email to contact@id5.io · Maria Rossi · maria@example-news.test", out["main"])
        self.assertIn("*Route to:* Partnerships", out["main"])
        self.assertIn(">Hi, I run programmatic at Example News", out["main"])
        self.assertIn("Gmail thread ID: bbb0000000000002", out["main"])
        self.assertEqual(email_triage.posted_thread_ids_in_text(out["main"]), {"bbb0000000000002"})
        self.assertIn("quoted as received", out["thread"])

    def test_only_relevant_emails_are_posted(self):
        spam = {"lead_id": "eee0000000000006", "verdict": "Spam", "score": 1, "route_to": "Marketing",
                "verdict_reasons": ["x"], "take": "x", "company": {"name": "x"}}
        with self.assertRaises(lead_triage.AssessmentError):
            email_triage.validate_email_assessment(spam)
        with self.assertRaises(lead_triage.AssessmentError):
            email_triage.validate_email_assessment({**ASSESSMENT, "route_to": "Legal"})


if __name__ == "__main__":
    unittest.main()
