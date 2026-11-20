"""Zoho CRM client: read deals and users, and (only for the reminders write-back) update a deal.

Auth is a self-client OAuth refresh token (ZOHO_CLIENT_ID / ZOHO_CLIENT_SECRET /
ZOHO_REFRESH_TOKEN) exchanged for a short-lived access token once per run.

Reads are harmless, so they go to the real API whenever credentials are present,
even in dry-run. Writes are recorded and never sent unless REVOPS_MODE=live.
With no credentials, pass ``sample=True`` to read the bundled sample data instead.
"""
from __future__ import annotations

import json
import os
from typing import Any

import requests

from lib import config, dryrun

SAMPLE_PATH = config.REPO_ROOT / "tests" / "fixtures" / "zoho_sample.json"
COQL_PAGE = 2000


class ZohoError(RuntimeError):
    pass


def zoho_config() -> dict:
    return config._load("zoho.yaml")


def has_credentials() -> bool:
    return all(os.environ.get(k, "").strip() for k in ("ZOHO_CLIENT_ID", "ZOHO_CLIENT_SECRET", "ZOHO_REFRESH_TOKEN"))


def coql_quote(value: str) -> str:
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


class ZohoClient:
    def __init__(self, dry_run: bool | None = None, sample: bool = False):
        self.dry_run = config.is_dry_run() if dry_run is None else dry_run
        self.cfg = zoho_config()
        self.sample = sample
        if sample and not self.dry_run:
            raise config.ConfigError("Sample data can't be used in live mode")
        if not sample and not has_credentials():
            if self.dry_run:
                raise config.ConfigError(
                    "No Zoho credentials. Set ZOHO_CLIENT_ID / ZOHO_CLIENT_SECRET / ZOHO_REFRESH_TOKEN, "
                    "or pass --sample to dry-run on sample data")
            config.require_env("ZOHO_REFRESH_TOKEN")
        self._token: str | None = None
        self.session = requests.Session()
        self._sample_data = json.loads(SAMPLE_PATH.read_text(encoding="utf-8")) if sample else None

    # -- plumbing --

    @property
    def _base(self) -> str:
        c = self.cfg["connection"]
        return f"{c['api_domain']}/crm/{c['api_version']}"

    def _access_token(self) -> str:
        if self._token is None:
            resp = self.session.post(f"{self.cfg['connection']['accounts_url']}/oauth/v2/token", timeout=30, data={
                "grant_type": "refresh_token",
                "client_id": config.require_env("ZOHO_CLIENT_ID"),
                "client_secret": config.require_env("ZOHO_CLIENT_SECRET"),
                "refresh_token": config.require_env("ZOHO_REFRESH_TOKEN"),
            })
            data = resp.json() if resp.content else {}
            if resp.status_code >= 400 or "access_token" not in data:
                raise ZohoError(f"Zoho token refresh failed [{resp.status_code}]: {data.get('error', resp.text[:200])}")
            self._token = data["access_token"]
        return self._token

    def _request(self, method: str, path: str, *, params: dict | None = None, payload: dict | None = None) -> dict:
        resp = self.session.request(method, self._base + path, params=params, json=payload, timeout=60,
                                    headers={"Authorization": f"Zoho-oauthtoken {self._access_token()}"})
        if resp.status_code == 204 or not resp.content:
            return {}
        if resp.status_code >= 400:
            raise ZohoError(f"Zoho {method} {path} failed [{resp.status_code}]: {resp.text[:500]}")
        return resp.json()

    def _write(self, method: str, path: str, payload: dict) -> dict:
        if self.dry_run:
            dryrun.record("Zoho", method, path, payload)
            return {"data": [{"code": "SUCCESS", "status": "success", "details": {"id": dryrun.fake_id("zoho")}}]}
        data = self._request(method, path, payload=payload)
        row = (data.get("data") or [{}])[0]
        if row.get("status") != "success":
            raise ZohoError(f"Zoho {method} {path} rejected: {row}")
        return data

    # -- reads --

    def coql(self, select: str) -> list[dict]:
        """Run a COQL query, following pages until there are no more records."""
        rows, offset = [], 0
        while True:
            data = self._request("POST", "/coql", payload={"select_query": f"{select} limit {COQL_PAGE} offset {offset}"})
            rows.extend(data.get("data") or [])
            if not (data.get("info") or {}).get("more_records"):
                return rows
            offset += COQL_PAGE

    def _deal_fields(self) -> str:
        return ", ".join(["id", *self.cfg["deals"]["fields"].values()])

    def open_deals(self) -> list[dict]:
        if self.sample:
            closed = {s.lower() for s in self.cfg["deals"]["closed_stages"]}
            return [d for d in self._sample_data["deals"] if (d.get("Stage") or "").lower() not in closed]
        d = self.cfg["deals"]
        stages = ", ".join(coql_quote(s) for s in d["closed_stages"])
        return self.coql(f"select {self._deal_fields()} from {d['module']} where {d['fields']['stage']} not in ({stages})")

    def won_deals_since(self, since: str) -> list[dict]:
        if self.sample:
            return [x for x in self._sample_data["deals"]
                    if (x.get("Stage") or "").lower() == "closed won" and (x.get("Closing_Date") or "") >= since]
        d = self.cfg["deals"]
        f = d["fields"]
        return self.coql(f"select {self._deal_fields()} from {d['module']} "
                         f"where ({f['stage']} = 'Closed Won') and ({f['close_date']} >= {coql_quote(since)})")

    def get_deal(self, deal_id: str) -> dict:
        if self.sample:
            return next(x for x in self._sample_data["deals"] if x["id"] == deal_id)
        data = self._request("GET", f"/{self.cfg['deals']['module']}/{deal_id}")
        return (data.get("data") or [{}])[0]

    def users(self) -> dict[str, dict]:
        """All CRM users keyed by id: {id, full_name, first_name, email, status}."""
        if self.sample:
            return {u["id"]: u for u in self._sample_data["users"]}
        out, page = {}, 1
        while True:
            data = self._request("GET", "/users", params={"type": "AllUsers", "per_page": 200, "page": page})
            for u in data.get("users") or []:
                out[u["id"]] = {k: u.get(k) for k in ("id", "full_name", "first_name", "email", "status")}
            if not (data.get("info") or {}).get("more_records"):
                return out
            page += 1

    # -- writes (reminders write-back only) --

    def update_deal(self, deal_id: str, fields: dict[str, Any]) -> dict:
        return self._write("PUT", f"/{self.cfg['deals']['module']}/{deal_id}", {"data": [{"id": deal_id, **fields}]})

    def add_note(self, deal_id: str, title: str, content: str) -> dict:
        return self._write("POST", f"/{self.cfg['deals']['module']}/{deal_id}/Notes",
                           {"data": [{"Note_Title": title, "Note_Content": content}]})
