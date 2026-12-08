"""Build the weekly pipeline-review action tracker (.xlsx) from a JSON spec.

The employee reads the Fathom transcript and the Zoho reports, decides the
actions, and writes them to a JSON spec. This module turns that spec into the
same workbook every week, so the layout never drifts:

    python -m lib.pipeline_review spec.json out.xlsx

Sourcing integrity (CLAUDE.md): columns copied from the CRM reports are blue,
anything taken from the call is yellow, and RevOps observations that nobody
said on the call are orange. A deal that cannot be found in the reports fails
the build instead of being silently invented.

Spec shape (all keys except ``meeting``/``date``/``recording_url`` optional)::

    {
      "meeting": "Sales: Weekly Pipeline Review",
      "date": "2026-11-30",
      "recording_url": "https://fathom.video/calls/123",
      "reports": [{"label": "Sales", "path": "in/report.xlsx"}],   # relative to the spec file
      "report_deals": [{
          "report": "Sales", "deal": "Thrad",          # unique prefix of Deal Name
          "update": "...", "action": "...", "seller_tasks": "...",
          "leadership_tasks": "...", "other_owners": "...",
          "revops_flag": "...", "ts": 420}],          # ts = seconds into the recording
      "off_report": [{"account": "...", "owner": "...", "update": "...",
                      "seller_tasks": "...", "leadership_tasks": "...", "note": "...", "ts": 0}],
      "team": [{"topic": "...", "raised_by": "...", "team_tasks": "...",
                "leadership_tasks": "...", "ts": 0}],
      "notes": ["Names marked 'as transcribed' may be misspelt."]
    }
"""
from __future__ import annotations

import json
import sys
from datetime import date, datetime
from pathlib import Path

# Header names as Zoho exports them. Amount columns differ by report type.
COLUMNS = {
    "account": ("Account Name",),
    "deal": ("Deal Name",),
    "owner": ("Deal Owner",),
    "amount": ("ACV - USD", "Amount - USD"),
    "stage": ("Stage",),
    "close": ("Closing Date",),
    "health": ("Renewal Health",),
    "auto_renew": ("Auto Renewal Status", "Auto Renew"),
    "commit": ("Commit vs Upside",),
}
CLOSED_STAGES = {"closed won", "closed lost"}

CRM_FILL = "E7EEF7"    # blue: from the CRM reports
CALL_FILL = "FFF2CC"   # yellow: from the call transcript
FLAG_FILL = "FCE4D6"   # orange: RevOps observation, not said on the call
HEADER_FILL = "1F3864"


class SpecError(ValueError):
    pass


def _as_date(value):
    if isinstance(value, datetime):
        return value.date()
    return value


def load_report(path: str | Path) -> list[dict]:
    """Rows of a Zoho export as dicts keyed by our column names (missing columns → None)."""
    import openpyxl

    ws = openpyxl.load_workbook(path, data_only=True, read_only=True).active
    rows = [r for r in ws.iter_rows(values_only=True) if any(c is not None for c in r)]
    if not rows:
        return []
    header = [str(h).strip() if h is not None else "" for h in rows[0]]
    index = {key: next((header.index(n) for n in names if n in header), None) for key, names in COLUMNS.items()}
    if index["deal"] is None:
        raise SpecError(f"{path}: no 'Deal Name' column")
    out = []
    for r in rows[1:]:
        rec = {k: (r[i] if i is not None and i < len(r) else None) for k, i in index.items()}
        rec["close"] = _as_date(rec["close"])
        out.append(rec)
    return out


def find_deal(rows: list[dict], prefix: str, report_label: str) -> dict:
    hits = [r for r in rows if str(r["deal"] or "").startswith(prefix)]
    if len(hits) != 1:
        raise SpecError(f"Deal prefix {prefix!r} matched {len(hits)} rows in report "
                        f"{report_label!r}: {[r['deal'] for r in hits]}")
    return hits[0]


def build(spec: dict, out_path: str | Path, base_dir: str | Path = ".") -> dict:
    """Write the workbook. Returns counts for the run log."""
    import openpyxl
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    for key in ("meeting", "date", "recording_url"):
        if not spec.get(key):
            raise SpecError(f"spec is missing '{key}'")
    as_of = date.fromisoformat(spec["date"])
    url = spec["recording_url"].split("?")[0]
    base = Path(base_dir)
    reports = {r["label"]: load_report(base / r["path"]) for r in spec.get("reports", [])}

    fill = {n: PatternFill("solid", fgColor=c) for n, c in
            (("crm", CRM_FILL), ("call", CALL_FILL), ("flag", FLAG_FILL), ("head", HEADER_FILL))}
    thin = Side(style="thin", color="BFBFBF")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    wrap = Alignment(wrap_text=True, vertical="top")
    link_font = Font(color="0563C1", underline="single")

    def sheet(ws, header, widths, rows, fills, link_col=None):
        ws.append(header)
        for i in range(1, len(header) + 1):
            c = ws.cell(1, i)
            c.font, c.fill, c.alignment, c.border = Font(bold=True, color="FFFFFF"), fill["head"], wrap, border
        for values, ts in rows:
            ws.append(values + (["Jump to call"] if link_col else []))
            n = ws.max_row
            for i in range(1, len(header) + 1):
                c = ws.cell(n, i)
                c.alignment, c.border = wrap, border
                if fills.get(i):
                    c.fill = fill[fills[i]]
                if isinstance(c.value, (date, datetime)):
                    c.number_format = "yyyy-mm-dd"
                elif isinstance(c.value, (int, float)):
                    c.number_format = "#,##0"
            if link_col:
                c = ws.cell(n, link_col)
                c.hyperlink, c.font = f"{url}?timestamp={int(ts or 0)}", link_font
        for i, w in enumerate(widths, 1):
            ws.column_dimensions[get_column_letter(i)].width = w
        ws.freeze_panes = "C2"

    wb = openpyxl.Workbook()

    # 1. Deals in the reports that were discussed
    discussed, rows = set(), []
    for d in spec.get("report_deals", []):
        label = d.get("report") or next(iter(reports), None)
        if label not in reports:
            raise SpecError(f"report_deals entry {d.get('deal')!r} names unknown report {label!r}")
        r = find_deal(reports[label], d["deal"], label)
        discussed.add((label, r["deal"]))
        rows.append(([label, r["account"], r["deal"], r["owner"], r["amount"], r["stage"], r["close"],
                      r["health"] or r["commit"] or "", r["auto_renew"] or "",
                      d.get("update", ""), d.get("action", ""), d.get("seller_tasks", ""),
                      d.get("leadership_tasks", ""), d.get("other_owners", ""), d.get("revops_flag", "")],
                     d.get("ts")))
    ws = wb.active
    ws.title = "Actions - report deals"
    fills = {i: "crm" for i in range(1, 10)} | {i: "call" for i in range(10, 15)} | {15: "flag"}
    sheet(ws, ["Report", "Account", "Deal", "Deal owner", "Amount (USD)", "Stage", "Close date",
               "Health / Commit", "Auto renewal", "Call update", "Action needed", "Seller tasks",
               "Leadership tasks", "Other owners", "RevOps flag (not from call)", "Source"],
          [9, 18, 30, 14, 12, 15, 11, 11, 10, 46, 28, 34, 32, 24, 30, 12], rows, fills, link_col=16)
    if rows:
        ws.auto_filter.ref = ws.dimensions

    # 2. Discussed but not in any report
    sheet(wb.create_sheet("Actions - not in report"),
          ["Account / deal", "Owner", "Call update", "Seller tasks", "Leadership tasks", "Note", "Source"],
          [24, 16, 52, 38, 32, 28, 12],
          [([o.get("account", ""), o.get("owner", ""), o.get("update", ""), o.get("seller_tasks", ""),
             o.get("leadership_tasks", ""), o.get("note", "")], o.get("ts")) for o in spec.get("off_report", [])],
          {i: "call" for i in range(1, 7)}, link_col=7)

    # 3. Team / leadership items
    sheet(wb.create_sheet("Team & leadership"),
          ["Topic", "Raised by", "Team tasks", "Leadership tasks", "Source"], [28, 16, 55, 50, 12],
          [([t.get("topic", ""), t.get("raised_by", ""), t.get("team_tasks", ""),
             t.get("leadership_tasks", "")], t.get("ts")) for t in spec.get("team", [])],
          {i: "call" for i in range(1, 5)}, link_col=5)

    # 4. Open deals in the reports that nobody mentioned
    nd = []
    for label, recs in reports.items():
        for r in recs:
            if (label, r["deal"]) in discussed or str(r["stage"] or "").lower() in CLOSED_STAGES:
                continue
            flag = "Close date past" if r["close"] and r["close"] < as_of else ""
            nd.append(([label, r["account"], r["deal"], r["owner"], r["amount"], r["stage"], r["close"], flag], None))
    sheet(wb.create_sheet("Not discussed"),
          ["Report", "Account", "Deal", "Owner", "Amount (USD)", "Stage", "Close date", "RevOps flag"],
          [10, 24, 46, 16, 12, 18, 12, 18], nd, {8: "flag"})

    # 5. Key
    key = wb.create_sheet("Key")
    for line in ([[f"{spec['meeting']}, {as_of:%d %b %Y}"], ["Recording", url], [],
                  ["Blue", "From the CRM reports: " + (", ".join(
                      f"{r['label']} ({Path(r['path']).name})" for r in spec.get("reports", [])) or "none supplied")],
                  ["Yellow", "From the call transcript"],
                  ["Orange", "RevOps observation, not said on the call"], []]
                 + [[n] for n in spec.get("notes", [])]):
        key.append(line)
    key["A4"].fill, key["A5"].fill, key["A6"].fill = fill["crm"], fill["call"], fill["flag"]
    key.column_dimensions["A"].width, key.column_dimensions["B"].width = 14, 90

    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(out_path)
    return {"report_deals": len(rows), "off_report": len(spec.get("off_report", [])),
            "team": len(spec.get("team", [])), "not_discussed": len(nd), "path": str(out_path)}


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 2:
        print("usage: python -m lib.pipeline_review SPEC.json OUT.xlsx", file=sys.stderr)
        return 2
    spec_path = Path(argv[0])
    try:
        spec = json.loads(spec_path.read_text(encoding="utf-8"))
        print(json.dumps(build(spec, argv[1], base_dir=spec_path.parent)))
    except SpecError as exc:
        print(f"SPEC ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
