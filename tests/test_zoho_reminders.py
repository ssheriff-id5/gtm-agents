import copy
import os
import unittest
from datetime import date
from unittest import mock

os.environ.pop("REVOPS_MODE", None)  # tests always run dry

from lib import config, dryrun  # noqa: E402
from lib.notion_client import NotionClient  # noqa: E402
from lib.slack_client import SlackClient  # noqa: E402
from lib.zoho_client import ZohoClient, zoho_config  # noqa: E402
from lib import zoho_reminders as zr  # noqa: E402

dryrun.QUIET = True
TODAY = date(2026, 11, 20)
CFG = zoho_config()
FIELDS = CFG["deals"]["fields"]


def deal(**kw):
    base = {"id": "x", "Deal_Name": "D", "Owner": {"id": "u1"}, "Stage": "Negotiation", "Type": "New Business",
            "Closing_Date": "2026-12-31", "ACV_USD": 1000, "Ironclad_Contract_ID": None, "Ironclad_Contract_Link": None}
    base.update(kw)
    return zr.Deal.from_zoho(base, FIELDS)


def issues(**kw):
    gaps = zr.find_gaps([deal(**kw)], TODAY, CFG)
    return gaps[0].issues if gaps else []


class GapRuleTests(unittest.TestCase):
    def test_clean_open_deal_has_no_gaps(self):
        self.assertEqual(issues(), [])

    def test_past_close_and_zombie(self):
        self.assertEqual(issues(Closing_Date="2026-11-19"), ["past_close"])
        self.assertEqual(issues(Closing_Date="2026-08-01"), ["zombie"])
        self.assertEqual(issues(Closing_Date=None), ["no_close"])

    def test_closed_deals_are_not_chased_for_close_date(self):
        self.assertEqual(issues(Stage="Closed Lost", Closing_Date="2026-01-01"), [])
        self.assertEqual(issues(Stage="Closed won", Closing_Date="2026-10-01", Ironclad_Contract_ID="IC-1"), [])

    def test_no_acv_respects_exempt_partner_types(self):
        self.assertEqual(issues(ACV_USD=None), ["no_acv"])
        self.assertEqual(issues(ACV_USD=0), ["no_acv"])
        self.assertEqual(issues(ACV_USD=None, Type="New Partnership"), [])

    def test_ironclad_required_from_agreement_finalized(self):
        self.assertEqual(issues(Stage="Agreement Finalized"), ["no_ironclad"])
        self.assertEqual(issues(Stage="Negotiation"), [])

    def test_ironclad_hint_is_shown_not_written(self):
        self.assertEqual(zr.ironclad_hint("https://eu1.ironcladapp.com/c/x/contracts/IC-267/documents"), "IC-267")
        self.assertIsNone(zr.ironclad_hint(None))


class MessageTests(unittest.TestCase):
    def test_highest_acv_first_capped_and_numbered(self):
        gaps = [zr.Gap(deal(id=str(i), ACV_USD=i * 1000, Closing_Date="2026-11-01"), ["past_close"]) for i in range(1, 26)]
        text, numbering = zr.owner_message("Alex", gaps, TODAY, CFG, config.get_employee("stevey"))
        self.assertEqual(len(numbering), CFG["reminders"]["max_deals_per_dm"])
        self.assertEqual(numbering["1"], "25")
        self.assertIn("…and 5 more", text)
        self.assertIn("Stevey here (AI Jr RevOps)", text)

    def test_deal_names_are_escaped_for_slack(self):
        line = zr.deal_line(1, zr.Gap(deal(Deal_Name="A&B <x>"), ["no_acv"]), TODAY, "u/{id}")
        self.assertIn("A&amp;B &lt;x&gt;", line)


class ReplyParsingTests(unittest.TestCase):
    def parse(self, text):
        return zr.parse_reply(text, TODAY, CFG)

    def test_happy_paths(self):
        ups, probs = self.parse("1 close 2026-12-15\n2. ACV: 48k\n#3 ironclad ic-301; 4 close date 15 Jan")
        self.assertEqual(probs, [])
        self.assertEqual([(u.line, u.field, u.value) for u in ups], [
            (1, "close", date(2026, 12, 15)), (2, "acv", 48000.0), (3, "ironclad", "IC-301"),
            (4, "close", date(2027, 1, 15))])

    def test_ambiguous_or_bad_values_are_rejected_not_guessed(self):
        for text in ("1 close 03/04/2027", "1 close 2026-11-01", "1 close 2031-01-01",
                     "1 acv lots", "1 ironclad 301", "2 closed it"):
            ups, probs = self.parse(text)
            self.assertEqual(ups, [], text)
            self.assertEqual(len(probs), 1, text)

    def test_chit_chat_is_ignored(self):
        self.assertEqual(self.parse("thanks, will look at these tomorrow"), ([], []))

    def test_amounts(self):
        self.assertEqual(zr.parse_amount("$1.2m"), 1_200_000)
        self.assertEqual(zr.parse_amount("120,000"), 120_000)


class FakeSlack(SlackClient):
    """Dry-run Slack whose DM channel holds last run's reminder and the owner's reply."""

    def __init__(self, reply_text, owner_slack="U0DRYRUN-alex.rivera"):
        super().__init__(dry_run=True)
        self.reminder = {"ts": "1795000000.000100", "bot_id": "B1", "text": "reminder",
                         "metadata": {"event_type": zr.EVENT_TYPE, "event_payload": {"deals": {"1": "d1", "2": "d4"}}}}
        self.reply = {"ts": "1795000100.000200", "user": owner_slack, "text": reply_text,
                      "thread_ts": self.reminder["ts"]}

    def history(self, channel, oldest_ts):
        return [self.reminder] if channel == "D-alex" else []

    def read_replies(self, channel, ts):
        return [self.reply] if channel == "D-alex" else []

    def open_dm(self, slack_user_id):
        return "D-alex" if "alex" in slack_user_id else "D-other"


def writes():
    return [e for e in dryrun.JOURNAL if e["service"] == "Zoho"]


class RunTests(unittest.TestCase):
    def setUp(self):
        dryrun.JOURNAL.clear()

    def run_with(self, slack, writeback=True):
        cfg = copy.deepcopy(CFG)
        cfg["reminders"]["writeback"]["enabled"] = writeback
        with mock.patch.object(zr, "zoho_config", return_value=cfg):
            return zr.run(today=TODAY, zoho=ZohoClient(dry_run=True, sample=True), slack=slack,
                          notion=NotionClient(dry_run=True))

    def test_sample_run_pings_owners_and_routes_departed_to_rollup(self):
        out, report = self.run_with(SlackClient(dry_run=True))
        self.assertTrue(report.ok, report.errors)
        self.assertEqual(out.reminded, {"Alex R.": 1, "Sam N.": 1})  # open, current deals only
        self.assertEqual([g.deal.id for g in out.departed], ["d6"])
        self.assertEqual([g.deal.id for g in out.stale], ["d2"])        # >90d past close: summary only
        self.assertNotIn("d3", [g.deal.id for g in out.gaps])          # Closed Won isn't checked
        summary = [e["payload"] for e in dryrun.JOURNAL if e["endpoint"] == "conversations.open"]
        self.assertIn({"users": "U09PU0JGLAG"}, summary)              # roll-up goes to Satiesh
        posts = [e["payload"] for e in dryrun.JOURNAL if e["endpoint"] == "chat.postMessage"]
        reminders = [p for p in posts if p.get("metadata")]
        self.assertEqual(len(reminders), 2)
        self.assertEqual(reminders[0]["metadata"]["event_payload"]["deals"]["1"], "d1")
        self.assertTrue(any(p["channel"] == "#revops-ai-team" for p in posts))
        self.assertEqual(writes(), [])

    def test_owner_reply_updates_zoho_with_a_note(self):
        out, _ = self.run_with(FakeSlack("1 close 15 Dec"))
        self.assertEqual(len(out.applied), 1)
        put, note = writes()
        self.assertEqual(put["endpoint"], "/Deals/d1")
        self.assertEqual(put["payload"]["data"][0]["Closing_Date"], "2026-12-15")
        self.assertIn("Provided by Alex Rivera", note["payload"]["data"][0]["Note_Content"])
        self.assertIn("reactions.add", [e["endpoint"] for e in dryrun.JOURNAL])

    def test_cannot_update_a_deal_someone_else_owns(self):
        out, _ = self.run_with(FakeSlack("2 ironclad IC-9"))  # line 2 → d4, owned by Sam
        self.assertEqual(writes(), [])
        self.assertIn("isn't owned by you", out.unparsed[0])

    def test_writeback_off_parses_but_never_writes(self):
        out, _ = self.run_with(FakeSlack("1 acv 50k"), writeback=False)
        self.assertEqual(writes(), [])
        self.assertEqual(len(out.pending_writeback), 1)
        self.assertNotIn("reactions.add", [e["endpoint"] for e in dryrun.JOURNAL])

    def test_reply_already_processed_is_skipped(self):
        slack = FakeSlack("1 close 15 Dec")
        slack.reply["reactions"] = [{"name": "white_check_mark", "users": ["UBOTDRYRUN"]}]
        out, _ = self.run_with(slack)
        self.assertEqual(writes(), [])

    def test_zoho_down_still_logs_a_failed_run(self):
        zoho = ZohoClient(dry_run=True, sample=True)
        zoho.open_deals = mock.Mock(side_effect=RuntimeError("401 invalid token"))
        out, report = zr.run(today=TODAY, zoho=zoho, slack=SlackClient(dry_run=True), notion=NotionClient(dry_run=True))
        row = [e for e in dryrun.JOURNAL if e["endpoint"] == "/pages"][0]["payload"]["properties"]
        self.assertEqual(row["Result"], {"select": {"name": "Failed"}})
        self.assertIn("401 invalid token", out.errors[0])


if __name__ == "__main__":
    unittest.main()
