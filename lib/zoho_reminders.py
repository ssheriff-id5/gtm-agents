"""Zoho reminders: ping deal owners in Slack about gaps in their Zoho deals, and
update Zoho from their replies.

Runs Tue + Fri as Stevey. Each run:

1. **Reads replies** to each owner's previous reminder (found again by Slack
   message metadata, which maps reminder line numbers to deal IDs). Lines like
   ``3 close 2026-12-15`` / ``5 acv 48000`` / ``7 ironclad IC-301`` are parsed
   deterministically and, if write-back is on, written to Zoho with a note naming
   the person. Anything that doesn't parse is never guessed at: the owner gets the
   reply format and the reply is listed for Satiesh.
2. **Finds gaps** in open deals and recently won deals: close date passed (or
   empty), no ACV, no Ironclad ID.
3. **DMs each owner** one message listing their deals, numbered, highest ACV first.
   Deals whose owner has left Zoho are not DM'd; they're listed for Satiesh. Deals >90 days past close are stale: summary only.
4. **DMs Satiesh a roll-up** (config: reminders.summary_to) and finishes the run (Work Log + team channel).

Pure functions (``find_gaps``, ``owner_message``, ``parse_reply``) hold the logic
and are unit-tested; ``run`` does the plumbing.
"""
from __future__ import annotations

import calendar
import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, time as dtime, timedelta, timezone

from lib import config
from lib.job_contract import RunReport, finish_run
from lib.notion_client import NotionClient
from lib.slack_client import SlackClient
from lib.zoho_client import ZohoClient, zoho_config

EVENT_TYPE = "zoho_reminder"
ISSUE_LABELS = {
    "no_close": "no close date",
    "past_close": "close date passed",
    "zombie": "close date passed",
    "no_acv": "no ACV",
    "no_ironclad": "no Ironclad ID",
}
HELP = ("Reply here to update Zoho, one line per deal, using the number from my list:\n"
        "`1 close 2026-12-15` · `1 acv 48000` · `1 ironclad IC-301`\n"
        "Dates as 2026-12-15 or 15 Dec. To mark a deal lost, do it in Zoho.")


def plural(n: int, word: str, plural_form: str | None = None) -> str:
    return f"{n} {word if n == 1 else (plural_form or word + 's')}"


# ---------- model ---------------------------------------------------------------

@dataclass
class Deal:
    id: str
    name: str
    owner_id: str | None
    stage: str
    type: str
    close_date: date | None
    acv: float | None
    ironclad_id: str | None
    ironclad_link: str | None

    @classmethod
    def from_zoho(cls, rec: dict, fields: dict) -> "Deal":
        owner = rec.get(fields["owner"]) or {}
        raw_close = rec.get(fields["close_date"])
        return cls(
            id=str(rec["id"]),
            name=rec.get(fields["name"]) or "(unnamed deal)",
            owner_id=str(owner["id"]) if owner.get("id") else None,
            stage=rec.get(fields["stage"]) or "",
            type=rec.get(fields["type"]) or "",
            close_date=date.fromisoformat(raw_close) if raw_close else None,
            acv=rec.get(fields["acv"]),
            ironclad_id=(rec.get(fields["ironclad_id"]) or "").strip() or None,
            ironclad_link=rec.get(fields["ironclad_link"]),
        )


@dataclass
class Gap:
    deal: Deal
    issues: list[str]


@dataclass
class Update:
    line: int        # reminder line number the owner referred to
    field: str       # close / acv / ironclad
    value: object    # date / float / str
    raw: str


@dataclass
class Outcome:
    """Everything the run did, for the roll-up, the Work Log and the tests."""
    gaps: list[Gap] = field(default_factory=list)
    reminded: dict[str, int] = field(default_factory=dict)          # owner name → deals listed
    departed: list[Gap] = field(default_factory=list)              # owner inactive / missing in Zoho
    stale: list[Gap] = field(default_factory=list)                 # >N days past close: summary only, no owner DM
    not_in_slack: dict[str, int] = field(default_factory=dict)     # owner name → deals
    applied: list[str] = field(default_factory=list)               # "Lisa A. · Acme · close → 2026-12-15"
    pending_writeback: list[str] = field(default_factory=list)     # parsed, but write-back is off
    unparsed: list[str] = field(default_factory=list)              # "Lisa A.: <reply>" (permalink)
    errors: list[str] = field(default_factory=list)


# ---------- gap rules -----------------------------------------------------------

def is_open(deal: Deal, closed_stages: list[str]) -> bool:
    return deal.stage.lower() not in {s.lower() for s in closed_stages}


def find_gaps(deals: list[Deal], today: date, cfg: dict) -> list[Gap]:
    """Apply the checks in config/zoho.yaml → reminders.checks. One Gap per deal with ≥1 issue."""
    checks = cfg["reminders"]["checks"]
    closed = cfg["deals"]["closed_stages"]
    gaps = []
    for d in deals:
        open_ = is_open(d, closed)
        issues = []
        pc = checks["past_close"]
        if pc["enabled"] and open_:
            if d.close_date is None:
                issues.append("no_close")
            elif d.close_date < today:
                issues.append("zombie" if (today - d.close_date).days > pc["zombie_after_days"] else "past_close")
        na = checks["no_acv"]
        if (na["enabled"] and not d.acv and d.type not in na["exempt_types"]
                and d.stage not in na["exempt_stages"]):
            issues.append("no_acv")
        ni = checks["no_ironclad"]
        if ni["enabled"] and not d.ironclad_id and d.stage.lower() in {s.lower() for s in ni["required_stages"]}:
            issues.append("no_ironclad")
        if issues:
            gaps.append(Gap(d, issues))
    return gaps


def ironclad_hint(link: str | None) -> str | None:
    """The Ironclad ID visible in an Ironclad link, offered to the owner to confirm, never written by itself."""
    m = re.search(r"/contracts/(IC-\d+)", link or "")
    return m.group(1) if m else None


# ---------- formatting ----------------------------------------------------------

def slack_escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def money(v: float | None) -> str:
    if not v:
        return "no ACV"
    if v >= 1_000_000:
        return f"${v / 1_000_000:.1f}M"
    if v >= 1_000:
        return f"${v / 1_000:.0f}K"
    return f"${v:,.0f}"


def short_date(d: date, today: date) -> str:
    return d.strftime("%-d %b") if d.year == today.year else d.strftime("%-d %b %Y")


def deal_line(n: int, gap: Gap, today: date, record_url: str) -> str:
    d = gap.deal
    parts = []
    for issue in gap.issues:
        if issue in ("past_close", "zombie"):
            days = (today - d.close_date).days
            text = f"close date passed ({short_date(d.close_date, today)}, {days}d ago)"
            if issue == "zombie":
                text += ": still live, or lost?"
            parts.append(text)
        elif issue == "no_ironclad" and ironclad_hint(d.ironclad_link):
            parts.append(f"no Ironclad ID (link points to {ironclad_hint(d.ironclad_link)})")
        else:
            parts.append(ISSUE_LABELS[issue])
    acv = f" · {money(d.acv)}" if d.acv else ""
    return f"{n}. <{record_url.format(id=d.id)}|{slack_escape(d.name)}> · {d.stage}{acv} — " + "; ".join(parts)


def sort_key(gap: Gap):
    return (-(gap.deal.acv or 0), gap.deal.close_date or date.min, gap.deal.name)


def owner_message(first_name: str, gaps: list[Gap], today: date, cfg: dict, employee) -> tuple[str, dict]:
    """The reminder DM and the {line number → deal id} map stored in its metadata."""
    cap = cfg["reminders"]["max_deals_per_dm"]
    url = cfg["connection"]["record_url"]
    listed = sorted(gaps, key=sort_key)[:cap]
    numbering = {str(i): g.deal.id for i, g in enumerate(listed, 1)}
    lines = [f"Hi {first_name}, {employee.display_name} here ({employee.title}). "
             f"{len(gaps)} of your Zoho deals {'needs' if len(gaps) == 1 else 'need'} updating:", ""]
    lines += [deal_line(i, g, today, url) for i, g in enumerate(listed, 1)]
    if len(gaps) > cap:
        lines.append(f"…and {len(gaps) - cap} more with smaller or no ACV. I'll list them once these are fixed.")
    lines += ["", HELP, "Fixes made directly in Zoho count too. I check again Tuesday and Friday."]
    return "\n".join(lines), numbering


# ---------- reply parsing -------------------------------------------------------

_MONTHS = {m.lower(): i for i, m in enumerate(calendar.month_abbr) if m}
_MONTHS.update({m.lower(): i for i, m in enumerate(calendar.month_name) if m})
_FIELD_WORDS = {"close": "close", "closing": "close", "close date": "close", "closing date": "close",
                "acv": "acv", "ironclad": "ironclad", "ironclad id": "ironclad"}
_LINE = re.compile(r"^\s*#?(\d{1,3})[.):]?\s+(close date|closing date|close|closing|acv|ironclad id|ironclad)"
                   r"\s*[:=\-–]?\s*(.+?)\s*$", re.I)


def parse_date(text: str, today: date) -> date | None:
    """ISO (2026-12-15) or day + month name (15 Dec, Dec 15, 15 December 2026).
    Numeric d/m vs m/d is ambiguous across the team, so it is rejected, not guessed."""
    t = text.strip().strip(".").replace(",", " ")
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", t):
        try:
            return date.fromisoformat(t)
        except ValueError:
            return None
    toks = t.split()
    day = month = year = None
    for tok in toks:
        low = tok.lower().rstrip(".")
        if low in _MONTHS:
            month = _MONTHS[low]
        elif re.fullmatch(r"\d{1,2}(st|nd|rd|th)?", low):
            day = int(re.match(r"\d+", low).group())
        elif re.fullmatch(r"\d{4}", low):
            year = int(low)
        else:
            return None
    if not (day and month):
        return None
    try:
        if year:
            return date(year, month, day)
        candidate = date(today.year, month, day)
        return candidate if candidate >= today else date(today.year + 1, month, day)
    except ValueError:
        return None


def parse_amount(text: str) -> float | None:
    m = re.fullmatch(r"(?:usd|\$)?\s*([\d,]*\.?\d+)\s*([km])?\s*(?:usd)?", text.strip().lower())
    if not m:
        return None
    value = float(m.group(1).replace(",", ""))
    return value * {"k": 1_000, "m": 1_000_000}.get(m.group(2) or "", 1)


def parse_reply(text: str, today: date, cfg: dict) -> tuple[list[Update], list[str]]:
    """Parse an owner's reply into updates. Returns (updates, problems).

    A line that isn't an update at all ("thanks!", "will check") is ignored; a line
    that looks like one but has a bad value is reported back to the owner.
    """
    wb = cfg["reminders"]["writeback"]
    updates, problems = [], []
    for raw in re.split(r"[\n;]+", text):
        raw = raw.strip()
        if not raw:
            continue
        m = _LINE.match(raw)
        if not m:
            if re.match(r"^\s*#?\d{1,3}\b", raw):
                problems.append(f"Couldn't read “{raw}”.")
            continue
        n, word, value = int(m.group(1)), _FIELD_WORDS[m.group(2).lower()], m.group(3)
        if word == "close":
            d = parse_date(value, today)
            if d is None:
                problems.append(f"“{raw}”: use a date like 2026-12-15 or 15 Dec.")
            elif d < today:
                problems.append(f"“{raw}”: that date has already passed.")
            elif d > today + timedelta(days=wb["max_close_days_ahead"]):
                problems.append(f"“{raw}”: that's more than {wb['max_close_days_ahead'] // 365} years out. Typo?")
            else:
                updates.append(Update(n, "close", d, raw))
        elif word == "acv":
            v = parse_amount(value)
            if v is None or v <= 0 or v > wb["max_acv"]:
                problems.append(f"“{raw}”: use a USD amount like 48000 or 48k.")
            else:
                updates.append(Update(n, "acv", v, raw))
        else:
            v = value.strip().upper()
            if not re.fullmatch(wb["ironclad_id_pattern"], v, re.I):
                problems.append(f"“{raw}”: Ironclad IDs look like IC-301.")
            else:
                updates.append(Update(n, "ironclad", v, raw))
    return updates, problems


def describe(update: Update) -> str:
    v = update.value
    shown = v.isoformat() if isinstance(v, date) else money(v) if isinstance(v, float) else v
    return {"close": "close date", "acv": "ACV", "ironclad": "Ironclad ID"}[update.field] + f" → {shown}"


# ---------- run -----------------------------------------------------------------

def _ts_days_ago(today: date, days: int) -> str:
    return f"{datetime.combine(today - timedelta(days=days), dtime(), tzinfo=timezone.utc).timestamp():.6f}"


def _short_name(user: dict) -> str:
    full = (user.get("full_name") or "").split()
    return f"{full[0]} {full[-1][0]}." if len(full) > 1 else (user.get("full_name") or "Unknown")


def _bot_already_reacted(msg: dict, bot_id: str) -> bool:
    return any(bot_id in (r.get("users") or []) for r in msg.get("reactions") or [])


def process_replies(*, owner: dict, slack_id: str, channel: str, zoho: ZohoClient, slack: SlackClient,
                    employee, today: date, cfg: dict, out: Outcome) -> None:
    """Read replies to this owner's latest reminder and apply them to Zoho."""
    wb = cfg["reminders"]["writeback"]
    history = slack.history(channel, _ts_days_ago(today, cfg["reminders"]["reply_window_days"]))
    reminders = [m for m in history if (m.get("metadata") or {}).get("event_type") == EVENT_TYPE]
    if not reminders:
        return
    reminder = max(reminders, key=lambda m: float(m["ts"]))
    numbering = reminder["metadata"]["event_payload"]["deals"]
    candidates = slack.read_replies(channel, reminder["ts"]) + [
        m for m in history if float(m["ts"]) > float(reminder["ts"]) and not m.get("thread_ts")]
    bot_id = slack.bot_user_id()
    name = _short_name(owner)

    for msg in sorted(candidates, key=lambda m: float(m["ts"])):
        if msg.get("user") != slack_id or msg.get("bot_id") or _bot_already_reacted(msg, bot_id):
            continue
        updates, problems = parse_reply(msg.get("text", ""), today, cfg)
        if not updates and not problems:
            continue  # chit-chat; nothing to do
        thread_ts = msg.get("thread_ts") or msg["ts"]
        if updates and not wb["enabled"]:
            out.pending_writeback += [f"{name} · line {u.line} · {describe(u)}" for u in updates]
            continue  # left unreacted so it's applied once write-back is switched on

        done, failed = [], list(problems)
        for u in updates:
            deal_id = numbering.get(str(u.line))
            if not deal_id:
                failed.append(f"“{u.raw}”: there's no line {u.line} in my last message.")
                continue
            try:
                deal = Deal.from_zoho(zoho.get_deal(deal_id), cfg["deals"]["fields"])
                if deal.owner_id != owner["id"]:
                    failed.append(f"“{u.raw}”: {deal.name} isn't owned by you in Zoho any more, so I left it.")
                    continue
                api_field = wb["fields"][u.field]
                value = u.value.isoformat() if isinstance(u.value, date) else u.value
                old = {"close": deal.close_date, "acv": deal.acv, "ironclad": deal.ironclad_id}[u.field]
                zoho.update_deal(deal_id, {api_field: value})
                if wb["add_note"]:
                    zoho.add_note(deal_id, f"{api_field} updated from Slack reply",
                                  f"{api_field}: {old or '(empty)'} → {value}. Provided by {owner.get('full_name')} "
                                  f"in a Slack reply to {employee.display_name} ({employee.title}) on "
                                  f"{today.isoformat()}; written to Zoho by {employee.display_name}.")
                done.append(f"{deal.name}: {describe(u)}")
                out.applied.append(f"{name} · {deal.name} · {describe(u)}")
            except Exception as exc:  # noqa: BLE001 — one bad deal must not stop the rest
                failed.append(f"“{u.raw}”: Zoho update failed, I've flagged it to RevOps.")
                out.errors.append(f"Zoho write for {name} line {u.line}: {exc}")

        if failed:
            out.unparsed.append(f"{name}: " + " / ".join(failed))
        reply = []
        if done:
            reply.append("Updated in Zoho:\n" + "\n".join(f"• {d}" for d in done))
        if failed:
            reply.append("Not updated:\n" + "\n".join(f"• {f}" for f in failed) + "\n\n" + HELP)
        slack.post_as(employee, channel, "\n\n".join(reply), thread_ts=thread_ts, with_permalink=False)
        slack.add_reaction(channel, msg["ts"], "white_check_mark" if not failed else "warning")


def rollup(out: Outcome, today: date, employee_name: str) -> tuple[str, str]:
    """(main line, thread detail) for the roll-up DM."""
    by_issue = defaultdict(int)
    for g in out.gaps:
        for i in g.issues:
            by_issue[ISSUE_LABELS[i] if i != "zombie" else "close date >90d ago"] += 1
    head = (f"🧹 Zoho reminders, {today.strftime('%a %-d %b')}: {len(out.gaps)} deals with gaps, "
            f"{len(out.reminded)} owners pinged, {len(out.applied)} Zoho fields updated from replies.")
    lines = ["*Gaps:* " + " · ".join(f"{k} {v}" for k, v in sorted(by_issue.items(), key=lambda kv: -kv[1]))]
    if out.reminded:
        lines.append("*Pinged:* " + ", ".join(f"{k} ({v})" for k, v in sorted(out.reminded.items(), key=lambda kv: -kv[1])))
    if out.stale:
        acv = sum(g.deal.acv or 0 for g in out.stale)
        top = ", ".join(g.deal.name for g in sorted(out.stale, key=sort_key)[:5])
        lines.append(f"*Stale, not sent to owners (close date >90d ago, still open):* {plural(len(out.stale), 'deal')} "
                     f"({money(acv)} ACV). Largest: {top}")
    if out.departed:
        acv = sum(g.deal.acv or 0 for g in out.departed)
        top = ", ".join(g.deal.name for g in sorted(out.departed, key=sort_key)[:5])
        lines.append(f"*Owner has left Zoho, needs reassigning:* {plural(len(out.departed), 'deal')} ({money(acv)} ACV). Largest: {top}")
    if out.not_in_slack:
        lines.append("*Owner not found in Slack (not pinged):* " + ", ".join(f"{k} ({v})" for k, v in out.not_in_slack.items()))
    if out.applied:
        lines.append("*Updated from replies (owner-provided, noted on the deal):*\n" + "\n".join(f"• {a}" for a in out.applied))
    if out.pending_writeback:
        lines.append("*Parsed but not written (Zoho write-back is off):*\n" + "\n".join(f"• {a}" for a in out.pending_writeback))
    if out.unparsed:
        lines.append("*Replies I couldn't act on:*\n" + "\n".join(f"• {a}" for a in out.unparsed))
    if out.errors:
        lines.append("*Errors:*\n" + "\n".join(f"• {e}" for e in out.errors))
    return head, "\n".join(lines)


def run(*, employee_key: str = "stevey", today: date | None = None, zoho: ZohoClient | None = None,
        slack: SlackClient | None = None, notion: NotionClient | None = None) -> tuple[Outcome, RunReport]:
    cfg = zoho_config()
    rcfg = cfg["reminders"]
    emp = config.get_employee(employee_key)
    today = today or config.today()
    slack = slack or SlackClient()
    notion = notion or NotionClient()
    out = Outcome()
    task = rcfg["task_name"]

    def finish(result: str, headline: str, summary: str, details: str, link: str | None) -> RunReport:
        return finish_run(employee=emp.key, task=task, result=result, headline=headline, summary=summary,
                          details=details, output_link=link, run_date=today, notion=notion, slack=slack)

    # 1. Read Zoho. Nothing useful can happen without it.
    try:
        zoho = zoho or ZohoClient()
        fields = cfg["deals"]["fields"]
        since = (today - timedelta(days=rcfg["recently_won_days"])).isoformat()

        def fetch() -> dict:
            rows = zoho.open_deals() + (zoho.won_deals_since(since) if rcfg["include_recently_won"] else [])
            return {r["id"]: r for r in rows}
        records = fetch()
        deals = [Deal.from_zoho(r, fields) for r in records.values()]
        users = zoho.users()
    except Exception as exc:  # noqa: BLE001
        out.errors.append(str(exc))
        return out, finish("Failed", "Zoho reminders not sent: couldn't read Zoho",
                           f"Reading deals from Zoho failed, so no reminders went out. {exc}"[:600], str(exc), None)

    # 2. Map owners to Slack. Inactive or unknown Zoho users count as departed.
    owners: dict[str, dict] = {}
    for d in deals:
        u = users.get(d.owner_id or "")
        if u and (u.get("status") or "").lower() == "active" and u.get("email") and d.owner_id not in owners:
            try:
                owners[d.owner_id] = {**u, "slack_id": slack.lookup_by_email(u["email"])}
            except Exception as exc:  # noqa: BLE001
                owners[d.owner_id] = {**u, "slack_id": None}
                out.errors.append(f"Slack lookup for {_short_name(u)}: {exc}")

    # 3. Replies to the last reminder → Zoho. Done before gap-finding so fixed deals drop out.
    channels: dict[str, str] = {}
    for oid, owner in owners.items():
        if not owner["slack_id"]:
            continue
        try:
            channels[oid] = slack.open_dm(owner["slack_id"])
            process_replies(owner=owner, slack_id=owner["slack_id"], channel=channels[oid], zoho=zoho,
                            slack=slack, employee=emp, today=today, cfg=cfg, out=out)
        except Exception as exc:  # noqa: BLE001
            out.errors.append(f"Reading replies from {_short_name(owner)}: {exc}")
    if out.applied:  # re-read so this run's reminders reflect the fixes
        try:
            records = fetch()
            deals = [Deal.from_zoho(r, fields) for r in records.values()]
        except Exception as exc:  # noqa: BLE001
            out.errors.append(f"Re-reading Zoho after updates: {exc}")

    # 4. Gaps → one DM per owner.
    out.gaps = find_gaps(deals, today, cfg)
    by_owner: dict[str, list[Gap]] = defaultdict(list)
    for g in out.gaps:
        if rcfg["stale_to_summary_only"] and "zombie" in g.issues:
            out.stale.append(g)
        elif g.deal.owner_id in owners:
            by_owner[g.deal.owner_id].append(g)
        else:
            out.departed.append(g)
    for oid, gaps in by_owner.items():
        owner = owners[oid]
        name = _short_name(owner)
        if not owner["slack_id"] or oid not in channels:
            out.not_in_slack[name] = len(gaps)
            continue
        text, numbering = owner_message(owner.get("first_name") or name, gaps, today, cfg, emp)
        try:
            slack.post_as(emp, channels[oid], text, with_permalink=False, metadata={
                "event_type": EVENT_TYPE, "event_payload": {"run": today.isoformat(), "deals": numbering}})
            out.reminded[name] = len(gaps)
        except Exception as exc:  # noqa: BLE001
            out.errors.append(f"Reminder DM to {name}: {exc}")
            out.not_in_slack[name] = len(gaps)

    # 5. Roll-up DM (reminders.summary_to), then the job contract.
    head, detail = rollup(out, today, emp.display_name)
    link = None
    try:
        summary_dm = slack.dm(emp, rcfg["summary_to"], head)
        link = summary_dm["permalink"]
        slack.post_as(emp, summary_dm["channel"], detail, thread_ts=summary_dm["ts"], with_permalink=False)
    except Exception as exc:  # noqa: BLE001
        out.errors.append(f"Roll-up DM to {rcfg['summary_to']}: {exc}")

    missed = sum(out.not_in_slack.values())
    result = "Partial" if (out.errors or missed) else "Success"
    headline = (f"Zoho reminders sent: {len(out.gaps)} deals with gaps, {len(out.reminded)} owners pinged, "
                f"{len(out.applied)} fields updated from replies")
    if out.departed:
        headline += f", {plural(len(out.departed), 'deal')} {'needs' if len(out.departed) == 1 else 'need'} a new owner"
    summary = (f"Checked {len(deals)} open Zoho deals. {len(out.gaps)} had gaps; reminded "
               f"{len(out.reminded)} owners and updated {len(out.applied)} Zoho fields from owner replies. "
               + (f"{missed} deals not sent (owner not in Slack); " if missed else "")
               + (f"{len(out.errors)} errors." if out.errors else "No errors."))
    return out, finish(result, headline, summary, detail, link)
