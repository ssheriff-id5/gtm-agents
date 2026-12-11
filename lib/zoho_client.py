"""Zoho CRM client: read-only access to web-form leads.

Uses a Zoho OAuth "self client" refresh token (ZOHO_CLIENT_ID / ZOHO_CLIENT_SECRET /
ZOHO_REFRESH_TOKEN) with scope ``ZohoCRM.modules.leads.READ``. Leads that are still
waiting for approval are returned by the normal Leads API, so nothing here depends
on anyone's mailbox.

Scheduled runs currently use the claude.ai Zoho connector instead and hand the
saved response to ``load_leads_file``; this client is for headless (CI) runs.

In dry-run the client returns the fixture leads in ``tests/fixtures/web_leads.json``.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import requests

from lib import config, dryrun

LEAD_FIELDS = ("First_Name", "Last_Name", "Email", "Company", "Company_Types", "City",
               "Primary_Country", "Lead_Source", "Description", "Designation", "Website",
               "Created_Time", "Created_By", "Owner", "First_Visited_URL")
FIXTURE = config.REPO_ROOT / "tests" / "fixtures" / "web_leads.json"


class ZohoError(RuntimeError):
    pass


def lead_triage_config() -> dict:
    return config._load("lead_triage.yaml")


def approval_url(lead_id: str) -> str:
    """The link Zoho's 'Web to Lead Notification' email uses for 'waiting for your approval'."""
    z = lead_triage_config()["zoho"]
    return f"{z['web_url']}/crm/{z['org_domain']}/tab/Leads/{lead_id}"


class ZohoClient:
    def __init__(self, dry_run: bool | None = None):
        self.dry_run = config.is_dry_run() if dry_run is None else dry_run
        self.cfg = lead_triage_config()["zoho"]
        self.session = requests.Session()
        self._access_token: str | None = None
        if not self.dry_run:
            self.client_id = config.require_env("ZOHO_CLIENT_ID")
            self.client_secret = config.require_env("ZOHO_CLIENT_SECRET")
            self.refresh_token = config.require_env("ZOHO_REFRESH_TOKEN")

    def _token(self) -> str:
        if self._access_token is None:
            resp = self.session.post(f"{self.cfg['accounts_url']}/oauth/v2/token", timeout=30, data={
                "grant_type": "refresh_token", "client_id": self.client_id,
                "client_secret": self.client_secret, "refresh_token": self.refresh_token})
            data = resp.json()
            if "access_token" not in data:
                raise ZohoError(f"Zoho token refresh failed: {data.get('error', resp.status_code)}")
            self._access_token = data["access_token"]
        return self._access_token

    def recent_leads(self, per_page: int = 100) -> list[dict]:
        """Newest leads first (one page is plenty: web-form volume is a handful a day)."""
        params = {"fields": ",".join(LEAD_FIELDS), "sort_by": "Created_Time",
                  "sort_order": "desc", "per_page": per_page}
        if self.dry_run:
            dryrun.record("Zoho", "GET", "/Leads", params)
            return json.loads(FIXTURE.read_text(encoding="utf-8"))
        resp = self.session.get(f"{self.cfg['api_url']}/Leads", params=params, timeout=30,
                                headers={"Authorization": f"Zoho-oauthtoken {self._token()}"})
        if resp.status_code == 204:  # Zoho's "no records"
            return []
        data = resp.json()
        if resp.status_code != 200:
            raise ZohoError(f"Zoho GET /Leads failed: {resp.status_code} {data.get('code')} {data.get('message')}")
        return data.get("data", [])

    def web_form_leads(self, now: datetime | None = None) -> list[dict]:
        return filter_web_form(self.recent_leads(), now)


def filter_web_form(leads: list[dict], now: datetime | None = None,
                    since: datetime | None = None) -> list[dict]:
    """Web-form leads (configured Lead_Source, or created by the web-form user) created at/after ``since``
    (default: the lookback window). Never earlier than the go-live cutoff."""
    cfg = lead_triage_config()["zoho"]
    now = now or datetime.now(timezone.utc)
    since = since or now - timedelta(days=cfg.get("lookback_days", 7))
    if cfg.get("not_before"):
        since = max(since, datetime.fromisoformat(cfg["not_before"]))
    sources = set(cfg["lead_sources"])
    form_users = {str(u) for u in cfg.get("web_form_user_ids") or ()}
    return [lead for lead in leads
            if (lead.get("Lead_Source") in sources
                or str((lead.get("Created_By") or {}).get("id")) in form_users)
            and datetime.fromisoformat(lead["Created_Time"]) >= since]


def load_leads_file(path) -> list[dict]:
    """Leads saved from the Zoho connector (getRecords): the `data` list, or the whole response."""
    data = json.loads(open(path, encoding="utf-8").read())
    while isinstance(data, dict):  # unwrap {"status":..,"data":{"data":[..]}} / {"data":[..]}
        data = data["data"]
    return data


def load_leads_files(paths) -> list[dict]:
    """Several saved getRecords pages, merged (first copy of each lead ID wins)."""
    if isinstance(paths, (str, bytes)) or hasattr(paths, "read_text"):
        paths = [paths]
    seen: dict[str, dict] = {}
    for path in paths:
        for lead in load_leads_file(path):
            seen.setdefault(lead["id"], lead)
    return list(seen.values())


def filter_content_downloads(leads: list[dict], now: datetime | None = None,
                             since: datetime | None = None) -> list[dict]:
    """Gated-content download leads (configured sources) created at/after ``since``."""
    cfg = lead_triage_config()["zoho"]
    now = now or datetime.now(timezone.utc)
    since = since or now - timedelta(days=cfg.get("lookback_days", 7))
    if cfg.get("not_before"):
        since = max(since, datetime.fromisoformat(cfg["not_before"]))
    sources = set(cfg.get("content_download_sources") or ())
    return [lead for lead in leads
            if lead.get("Lead_Source") in sources
            and datetime.fromisoformat(lead["Created_Time"]) >= since]
