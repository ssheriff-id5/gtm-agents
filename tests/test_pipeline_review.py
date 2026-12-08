import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

os.environ.pop("REVOPS_MODE", None)  # tests always run dry

import openpyxl  # noqa: E402

from lib import cli, config, dryrun  # noqa: E402
from lib.pipeline_review import SpecError, build  # noqa: E402
from lib.slack_client import SlackClient, escape_text  # noqa: E402

dryrun.QUIET = True


def _report(path: Path) -> None:
    """A tiny Zoho-style export with columns in a non-default order."""
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["Deal Owner", "Deal Name", "Account Name", "Stage", "Closing Date", "ACV - USD", "Commit vs Upside"])
    ws.append(["Colby Bone", "Thrad_Optimize_Global", "Thrad", "Contract Review", datetime(2026, 12, 31), 190000, "Commit"])
    ws.append(["Will Spring", "Seedtag - Enrich (POC)", "Seedtag", "Proposal Sent", datetime(2026, 11, 27), 24000, "Unknown"])
    ws.append(["Will Spring", "Olyzon TV - Onboard", "Olyzon TV", "Contract Review", datetime(2026, 11, 1), 82000, "Unknown"])
    ws.append(["Markus Geisler", "YOC - CDG POC 2026", "YOC", "Closed won", datetime(2026, 11, 16), 2500, "Upside"])
    wb.save(path)


class PipelineReviewBuildTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        _report(self.tmp / "report.xlsx")
        self.spec = {
            "meeting": "Sales: Weekly Pipeline Review", "date": "2026-11-30",
            "recording_url": "https://fathom.video/calls/1",
            "reports": [{"label": "Sales", "path": "report.xlsx"}],
            "report_deals": [
                {"report": "Sales", "deal": "Thrad", "update": "ISA out", "revops_flag": "ACV wrong", "ts": 420},
                {"report": "Sales", "deal": "Seedtag", "update": "legal call", "ts": 86},
            ],
            "off_report": [{"account": "Veraset", "owner": "Colby Bone", "update": "back", "ts": 806}],
            "team": [{"topic": "Survey", "raised_by": "Jon Durkee", "team_tasks": "by Friday", "ts": 0}],
        }

    def test_builds_all_tabs_with_crm_values_and_links(self):
        out = self.tmp / "out.xlsx"
        counts = build(self.spec, out, base_dir=self.tmp)
        self.assertEqual((counts["report_deals"], counts["off_report"], counts["team"]), (2, 1, 1))
        wb = openpyxl.load_workbook(out)
        self.assertEqual(wb.sheetnames, ["Actions - report deals", "Actions - not in report",
                                         "Team & leadership", "Not discussed", "Key"])
        ws = wb["Actions - report deals"]
        self.assertEqual([ws.cell(2, i).value for i in (2, 4, 5, 6)], ["Thrad", "Colby Bone", 190000, "Contract Review"])
        self.assertEqual(ws.cell(2, 16).hyperlink.target, "https://fathom.video/calls/1?timestamp=420")
        self.assertEqual(ws.cell(2, 15).fill.fgColor.rgb[-6:], "FCE4D6")  # RevOps flag is orange
        self.assertEqual(ws.cell(2, 10).fill.fgColor.rgb[-6:], "FFF2CC")  # call update is yellow

    def test_not_discussed_skips_closed_and_flags_past_dates(self):
        out = self.tmp / "out.xlsx"
        counts = build(self.spec, out, base_dir=self.tmp)
        self.assertEqual(counts["not_discussed"], 1)  # Olyzon only; YOC is closed won
        row = [c.value for c in openpyxl.load_workbook(out)["Not discussed"][2]]
        self.assertEqual(row[1], "Olyzon TV")
        self.assertEqual(row[7], "Close date past")

    def test_unknown_or_ambiguous_deal_fails_instead_of_inventing(self):
        self.spec["report_deals"].append({"report": "Sales", "deal": "Nope"})
        with self.assertRaises(SpecError):
            build(self.spec, self.tmp / "x.xlsx", base_dir=self.tmp)
        self.spec["report_deals"][-1] = {"report": "Sales", "deal": ""}  # matches every row
        with self.assertRaises(SpecError):
            build(self.spec, self.tmp / "x.xlsx", base_dir=self.tmp)

    def test_call_only_run_without_reports(self):
        spec = {k: v for k, v in self.spec.items() if k not in ("reports", "report_deals")}
        counts = build(spec, self.tmp / "call_only.xlsx", base_dir=self.tmp)
        self.assertEqual((counts["report_deals"], counts["not_discussed"]), (0, 0))

    def test_missing_required_key(self):
        del self.spec["recording_url"]
        with self.assertRaises(SpecError):
            build(self.spec, self.tmp / "x.xlsx", base_dir=self.tmp)


class RevenueBotPostTests(unittest.TestCase):
    def setUp(self):
        dryrun.JOURNAL.clear()

    def test_escape_keeps_links_and_entities(self):
        self.assertEqual(escape_text("P&L <https://x?a=1|Rec> &amp;"), "P&amp;L <https://x?a=1|Rec> &amp;")

    def test_post_as_bot_has_no_persona_override(self):
        SlackClient(dry_run=True).post_as_bot("C0CCXQBJHFW", "hi & bye")
        payload = [e for e in dryrun.JOURNAL if e["endpoint"] == "chat.postMessage"][0]["payload"]
        self.assertNotIn("username", payload)
        self.assertNotIn("icon_emoji", payload)
        self.assertEqual(payload["text"], "hi &amp; bye")

    def test_revenue_bot_is_configured(self):
        self.assertEqual(config.get_bot("revenue_bot")["channel"], "C0CCXQBJHFW")
        self.assertIn("pipeline-review-actions", config.get_employee("rick").tasks)

    def test_cli_post_message_uses_bot_default_channel(self):
        with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as fh:
            fh.write("📋 *Sales Pipeline Review:* test")
        self.assertEqual(cli.main(["--quiet", "post-message", "--as", "revenue_bot", "--file", fh.name]), 0)
        post = [e for e in dryrun.JOURNAL if e["endpoint"] == "chat.postMessage"][0]["payload"]
        self.assertEqual(post["channel"], "C0CCXQBJHFW")

    def test_cli_rejects_oversized_message(self):
        with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as fh:
            fh.write("x" * 5001)
        self.assertEqual(cli.main(["--quiet", "post-message", "--as", "revenue_bot", "--file", fh.name]), 1)


if __name__ == "__main__":
    unittest.main()
