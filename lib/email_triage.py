"""Second source for #webform: prospects who email contact@id5.io directly.

contact@id5.io is a Google Group that Satiesh receives; his Gmail files it under
the ID5_ContactUs label. Claude reads those threads with the Gmail connector and
saves them to files; this module turns them into briefs, filters out what is never
a prospect, and renders the #webform post. Same split as lead_triage: Claude judges
(relevant or not, research, score, who should pick it up), code owns the facts and
the format, so the email is always quoted exactly as received.

What code drops before Claude sees it (none of it is ever posted):
  - opt-out / deletion / privacy-rights requests (very common: data brokers and
    "authorized agents" such as OneRep send them in bulk)
  - auto-replies and bounces
  - messages from ID5 itself (replies on the thread)
  - threads already posted (dedupe on the Gmail thread ID shown in each post)

Dedupe is per thread: a later reply on a thread that is already in #webform is not
a new prospect.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path

from lib.lead_triage import (STYLES, VERDICTS, AssessmentError, _slack_cfg, pull_since,
                             received_label, thread_post, validate_assessment)
from lib.zoho_client import lead_triage_config

THREAD_ID_RE = re.compile(r"Gmail thread ID:\W*([0-9a-f]{10,})")
ROUTES = ("Sales", "Partnerships", "Marketing")
MAX_BODY_CHARS = 2500

# Subject lines that are privacy-rights requests, not prospects.
OPTOUT_SUBJECT_RE = re.compile(
    r"opt[\s-]?out|unsubscribe|deletion|delete my|erasure|right to be forgotten|privacy request|"
    r"data (subject|access|deletion) request|\bdsar\b|\bgdpr\b|\bccpa\b|\bcpra\b|do not sell|remove my (data|information)",
    re.I)
# Body phrases that only privacy-rights requests use (not a bare "unsubscribe",
# which sits in the footer of ordinary business email).
OPTOUT_BODY_RE = re.compile(
    r"opt-out and deletion request|deletion request|delete (the|my|their|all) personal (data|information)|"
    r"right to (erasure|be forgotten|delete)|data subject (access )?request|authori[sz]ed agent|"
    r"stop selling and sharing|do not sell or share|request to (opt[\s-]?out|delete)",
    re.I)
AUTOREPLY_SUBJECT_RE = re.compile(
    r"^(automatic reply|auto(matic)?[\s-]?reply|out of (the )?office|ooo\b|undeliverable|delivery status notification|"
    r"mail delivery (failed|subsystem)|returned mail)", re.I)
AUTOREPLY_SENDER_RE = re.compile(r"^(mailer-daemon|postmaster|no-?reply|noreply|do-not-reply)@", re.I)
GROUP_FOOTER_RE = re.compile(r"\n-- ?\nYou received this message because you are subscribed to the Google Groups.*", re.S)


def _cfg() -> dict:
    return lead_triage_config().get("email") or {}


def _domain(addr: str | None) -> str:
    return (addr or "").rsplit("@", 1)[-1].lower()


def _from(msg: dict) -> tuple[str | None, str]:
    """(display name, address) of the sender."""
    addr = msg.get("sender") or ""
    for entry in msg.get("addressDisplayNames") or []:
        if entry.get("emailAddress", "").lower() == addr.lower() or not addr:
            return entry.get("displayName") or None, entry.get("emailAddress") or addr
    names = msg.get("addressDisplayNames") or []
    return (names[0].get("displayName") if names else None), addr


def clean_body(text: str | None) -> str:
    return GROUP_FOOTER_RE.sub("", (text or "").replace("\r\n", "\n")).strip()


def ignore_reason(msg: dict) -> str | None:
    """Why a message is never a prospect, or None if Claude should look at it."""
    cfg = _cfg()
    _, addr = _from(msg)
    dom = _domain(addr)
    subject = msg.get("subject") or ""
    body = clean_body(msg.get("plaintextBody"))[:3000]
    if dom in {d.lower() for d in cfg.get("internal_domains", ["id5.io"])}:
        return "from ID5"
    if dom in {d.lower() for d in cfg.get("optout_sender_domains", [])}:
        return "opt-out / deletion request (privacy-request service)"
    if OPTOUT_SUBJECT_RE.search(subject) or OPTOUT_BODY_RE.search(body):
        return "opt-out / deletion / privacy request"
    if AUTOREPLY_SUBJECT_RE.search(subject) or AUTOREPLY_SENDER_RE.search(addr):
        return "auto-reply or bounce"
    return None


def load_threads(paths) -> list[dict]:
    """Gmail get_thread results saved to files (one thread per file), deduped by thread ID."""
    if isinstance(paths, (str, Path)):
        paths = [paths]
    seen: dict[str, dict] = {}
    for path in paths:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        threads = data if isinstance(data, list) else [data]
        for t in threads:
            seen.setdefault(t["id"], t)
    return list(seen.values())


def _msg_time(msg: dict) -> datetime:
    if msg.get("date"):
        return datetime.fromisoformat(msg["date"].replace("Z", "+00:00"))
    return datetime.fromtimestamp(int(msg["internalDate"]) / 1000, tz=timezone.utc)


def email_brief(thread: dict, msg: dict) -> dict:
    name, addr = _from(msg)
    body = clean_body(msg.get("plaintextBody"))
    return {
        "lead_id": thread["id"],                     # the Gmail thread ID is the dedupe key
        "message_id": msg.get("id"),
        "source": "email",
        "from_name": name,
        "email": addr,
        "email_domain": _domain(addr),
        "to": msg.get("toRecipients") or [],
        "cc": msg.get("ccRecipients") or [],
        "subject": msg.get("subject") or "(no subject)",
        "message": body,
        "created_time": _msg_time(msg).isoformat(),
        "received": received_label(_msg_time(msg).isoformat()),
        "view_url": msg.get("viewUrl") or thread.get("viewUrl"),
    }


def posted_thread_ids_in_text(text: str) -> set[str]:
    return set(THREAD_ID_RE.findall(text))


def pending_emails(thread_files, posted_text_file, now: datetime | None = None) -> tuple[list[dict], list[dict]]:
    """(briefs to review, ignored) for threads not yet in #webform.

    A thread's brief is its first inbound message received since the pull window
    starts (the same window as web leads: the last post in #webform, at least 7 days).
    """
    posted = Path(posted_text_file).read_text(encoding="utf-8")
    done = posted_thread_ids_in_text(posted)
    since = pull_since(posted, now)
    if _cfg().get("not_before"):
        since = max(since, datetime.fromisoformat(_cfg()["not_before"]))
    pending, ignored = [], []
    for thread in load_threads(thread_files):
        if thread["id"] in done:
            continue
        msgs = sorted((m for m in thread.get("messages") or [] if _msg_time(m) >= since), key=_msg_time)
        first = None
        for m in msgs:
            reason = ignore_reason(m)
            if reason is None:
                first = m
                break
            if reason != "from ID5":
                ignored.append({"thread_id": thread["id"], "from": _from(m)[1],
                                "subject": m.get("subject"), "reason": reason})
                break
        if first is not None:
            pending.append(email_brief(thread, first))
    pending.sort(key=lambda b: b["created_time"])
    return pending, ignored


def find_email(thread_id: str, thread_files) -> dict:
    for thread in load_threads(thread_files):
        if thread["id"] == thread_id:
            for m in sorted(thread.get("messages") or [], key=_msg_time):
                if ignore_reason(m) is None:
                    return email_brief(thread, m)
    raise AssessmentError(f"Gmail thread {thread_id} not found in the saved threads (or nothing in it to post)")


# -- assessment + formatting ---------------------------------------------------

def validate_email_assessment(a: dict) -> dict:
    """Web-lead rules, plus: only relevant emails are posted, and each says who should pick it up."""
    validate_assessment(a)
    problems = []
    if a["verdict"] == "Spam":
        problems.append("emails judged Spam / not relevant are not posted; leave them out of #webform")
    if a.get("route_to") not in ROUTES:
        problems.append(f"route_to must be one of {list(ROUTES)}")
    if not isinstance(a.get("company"), dict) or not a["company"].get("name"):
        problems.append("company.name is required for emails (use the email domain if nothing better)")
    if problems:
        raise AssessmentError("Assessment is invalid:\n- " + "\n- ".join(problems))
    return a


def load_email_assessment(path) -> dict:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise AssessmentError(f"Can't read assessment {path}: {exc}") from exc
    return validate_email_assessment(data)


def main_post(brief: dict, a: dict, style: str = "mrkdwn") -> str:
    st = STYLES[style]
    body = brief["message"]
    if len(body) > MAX_BODY_CHARS:
        body = body[:MAX_BODY_CHARS].rstrip() + "\n… (cut short here; the full email is in Gmail)"
    verdict = f"{a['verdict']} · {a['score']}/10"
    who = st.esc(" · ".join(p for p in (brief["from_name"], brief["email"]) if p))
    lines = [
        f"{VERDICTS[a['verdict']]} {st.bold(verdict)} — {st.bold(st.esc(a['company']['name']))}",
        f"📧 Email to contact@id5.io · {who}",
        f"🕒 Received: {brief['received']}",
        f"{st.bold('Route to:')} {a['route_to']}",
        f"{st.bold('Our take:')} {a['take'].strip()}",
        f"{st.bold('Subject:')} {st.esc(brief['subject'])}",
        st.bold("What they wrote:"),
        st.submission(body),
        f"{st.link(brief['view_url'], 'Open in Gmail (Satiesh)')} · not in Zoho yet · "
        f"Gmail thread ID: {brief['lead_id']}",
    ]
    return "\n".join(lines)


def render(brief: dict, a: dict, style: str = "mrkdwn") -> dict:
    if a["lead_id"] != brief["lead_id"]:
        raise AssessmentError(f"assessment is for thread {a['lead_id']}, not {brief['lead_id']}")
    thread = thread_post(brief, a, style).replace(
        "The submission above is verbatim from Zoho.", "The email above is quoted as received.")
    return {"channel": _slack_cfg()["channel"], "lead_id": brief["lead_id"],
            "main": main_post(brief, a, style), "thread": thread}
