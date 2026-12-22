"""Optional Google Workspace OAuth REST connector (Contacts, Sheets, Drive, Gmail)."""

from __future__ import annotations

import base64
import json
from email.message import EmailMessage
from pathlib import Path
from typing import Any, Optional

import httpx

from sylvan.config import PROJECT_ROOT


class GoogleWorkspaceClient:
    """Lightweight async REST client for Google Contacts, Sheets, Drive, and Gmail."""

    def __init__(self, token_path: Optional[Path] = None) -> None:
        self.token_path = token_path or (PROJECT_ROOT / "data" / "google_token.json")

    def _load_token(self) -> dict[str, Any]:
        if not self.token_path.exists():
            return {}
        try:
            data = json.loads(self.token_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def is_configured(self) -> bool:
        """Return True if an OAuth token JSON with access or refresh token is present."""
        tok = self._load_token()
        return bool(tok.get("access_token") or tok.get("refresh_token"))

    def _unconfigured_error(self) -> dict[str, Any]:
        return {
            "status": "error",
            "configured": False,
            "detail": (
                f"Google Workspace OAuth token not configured at '{self.token_path}'. "
                "Fall back to GUI tools (fill_spreadsheet / compose_gmail / get_user_profile)."
            ),
        }

    async def _refresh_access_token(self, client: httpx.AsyncClient, tok: dict[str, Any]) -> Optional[str]:
        refresh_token = str(tok.get("refresh_token") or "").strip()
        client_id = str(tok.get("client_id") or "").strip()
        client_secret = str(tok.get("client_secret") or "").strip()
        if not (refresh_token and client_id and client_secret):
            return None
        resp = await client.post(
            "https://oauth2.googleapis.com/token",
            data={
                "client_id": client_id,
                "client_secret": client_secret,
                "refresh_token": refresh_token,
                "grant_type": "refresh_token",
            },
            timeout=10.0,
        )
        if resp.status_code != 200:
            return None
        new_access = str(resp.json().get("access_token") or "").strip()
        if new_access:
            tok["access_token"] = new_access
            try:
                self.token_path.write_text(json.dumps(tok, indent=2), encoding="utf-8")
            except Exception:
                pass
            return new_access
        return None

    async def _request(
        self,
        method: str,
        url: str,
        *,
        params: Optional[dict[str, Any]] = None,
        json_body: Optional[dict[str, Any]] = None,
    ) -> tuple[int, dict[str, Any]]:
        tok = self._load_token()
        access_token = str(tok.get("access_token") or "").strip()
        async with httpx.AsyncClient(timeout=15.0) as client:
            if not access_token:
                access_token = (await self._refresh_access_token(client, tok)) or ""
            headers = {"Authorization": f"Bearer {access_token}"}
            resp = await client.request(method, url, headers=headers, params=params, json=json_body)
            if resp.status_code == 401:
                refreshed = await self._refresh_access_token(client, tok)
                if refreshed:
                    headers["Authorization"] = f"Bearer {refreshed}"
                    resp = await client.request(method, url, headers=headers, params=params, json=json_body)
            try:
                data = resp.json()
            except Exception:
                data = {"raw": resp.text[:500]}
            return resp.status_code, data if isinstance(data, dict) else {"data": data}

    async def search_contacts(self, query: str, max_results: int = 5) -> dict[str, Any]:
        """Search Google Contacts via People API."""
        if not self.is_configured():
            return self._unconfigured_error()
        clean_q = query.strip()
        if not clean_q:
            return {"status": "error", "detail": "Contact search query cannot be empty."}
        status, data = await self._request(
            "GET",
            "https://people.googleapis.com/v1/people:searchContacts",
            params={
                "query": clean_q,
                "pageSize": max(1, min(15, int(max_results))),
                "readMask": "names,emailAddresses,phoneNumbers",
            },
        )
        if status >= 400:
            return {"status": "error", "detail": f"Google Contacts API error ({status}): {data}"}
        contacts: list[dict[str, str]] = []
        for item in data.get("results", []):
            person = item.get("person", {})
            names = person.get("names") or []
            emails = person.get("emailAddresses") or []
            phones = person.get("phoneNumbers") or []
            contacts.append({
                "name": str(names[0].get("displayName", "")) if names else "",
                "email": str(emails[0].get("value", "")) if emails else "",
                "phone": str(phones[0].get("value", "")) if phones else "",
            })
        return {"status": "ok", "contacts": contacts, "detail": f"Found {len(contacts)} Google contact(s)."}

    async def create_and_share_sheet(
        self,
        title: str,
        headers: list[str],
        rows: list[list[str]],
        share_emails: Optional[list[str]] = None,
        anyone_can_edit: bool = False,
    ) -> dict[str, Any]:
        """Create a Google Sheet, populate values, and grant Editor permissions."""
        if not self.is_configured():
            return self._unconfigured_error()
        status, created = await self._request(
            "POST",
            "https://sheets.googleapis.com/v4/spreadsheets",
            json_body={"properties": {"title": title.strip() or "Sylvan Sheet"}},
        )
        if status >= 400:
            return {"status": "error", "detail": f"Sheets create error ({status}): {created}"}
        sheet_id = str(created.get("spreadsheetId") or "")
        sheet_url = str(created.get("spreadsheetUrl") or f"https://docs.google.com/spreadsheets/d/{sheet_id}")

        values: list[list[str]] = []
        if headers:
            values.append([str(c) for c in headers])
        for row in rows:
            values.append([str(c) for c in row])
        if values and sheet_id:
            v_status, v_data = await self._request(
                "PUT",
                f"https://sheets.googleapis.com/v4/spreadsheets/{sheet_id}/values/A1",
                params={"valueInputOption": "USER_ENTERED"},
                json_body={"values": values},
            )
            if v_status >= 400:
                return {"status": "error", "detail": f"Sheets write error ({v_status}): {v_data}"}

        shared_with: list[str] = []
        for email in share_emails or []:
            clean_email = email.strip()
            if not clean_email:
                continue
            p_status, _ = await self._request(
                "POST",
                f"https://www.googleapis.com/drive/v3/files/{sheet_id}/permissions",
                params={"sendNotificationEmail": "true"},
                json_body={"type": "user", "role": "writer", "emailAddress": clean_email},
            )
            if p_status < 400:
                shared_with.append(clean_email)
        if anyone_can_edit and sheet_id:
            await self._request(
                "POST",
                f"https://www.googleapis.com/drive/v3/files/{sheet_id}/permissions",
                json_body={"type": "anyone", "role": "writer"},
            )
        return {
            "status": "ok",
            "spreadsheet_id": sheet_id,
            "url": sheet_url,
            "shared_with": shared_with,
            "detail": f"Created Google Sheet '{title}' ({sheet_url}).",
        }

    async def send_gmail(self, to: str, subject: str, body: str) -> dict[str, Any]:
        """Send an email directly via Gmail API."""
        if not self.is_configured():
            return self._unconfigured_error()
        msg = EmailMessage()
        msg["To"] = to.strip()
        msg["Subject"] = subject.strip()
        msg.set_content(body)
        raw = base64.urlsafe_b64encode(msg.as_bytes()).decode("ascii")
        status, data = await self._request(
            "POST",
            "https://gmail.googleapis.com/gmail/v1/users/me/messages/send",
            json_body={"raw": raw},
        )
        if status >= 400:
            return {"status": "error", "detail": f"Gmail send error ({status}): {data}"}
        return {
            "status": "ok",
            "message_id": str(data.get("id") or ""),
            "detail": f"Sent email to '{to.strip()}' with subject '{subject.strip()}'.",
        }
