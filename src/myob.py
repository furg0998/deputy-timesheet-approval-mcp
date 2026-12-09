"""Read-only MYOB AccountRight (online) API client and OAuth helpers.

The MYOB connection is linked to an existing Deputy-authenticated user:
`connect_myob` hands out a secure.myob.com login link whose state points
at that user, and /myob/callback stores the resulting tokens in DynamoDB.
Only GET requests are made against MYOB.
"""

import base64
import secrets
import time
from datetime import date
from typing import Any
from urllib.parse import urlencode

import httpx
from starlette.requests import Request
from starlette.responses import HTMLResponse

import config
import store

MAX_PAGES = 10


class MyobError(Exception):
    pass


def redirect_uri() -> str:
    return f"{config.ISSUER_URL}/myob/callback"


def is_configured() -> bool:
    creds = config.myob_credentials()
    return bool(creds.get("client_id") and creds.get("client_secret"))


def login_url(user_id: str) -> str:
    if not is_configured():
        raise MyobError(
            "MYOB API key is not configured on this server yet. Register an "
            "app at my.MYOB (Developer tab) with redirect URL "
            f"{redirect_uri()} and add its key/secret to the deployment."
        )
    state = secrets.token_urlsafe(32)
    store.put_auth_session(state, {"kind": "myob", "user_id": user_id})
    query = urlencode(
        {
            "client_id": config.myob_credentials()["client_id"],
            "redirect_uri": redirect_uri(),
            "response_type": "code",
            "scope": config.MYOB_SCOPE,
            "prompt": "consent",
            "state": state,
        }
    )
    return f"{config.MYOB_AUTHORIZE_URL}?{query}"


async def _token_request(data: dict) -> dict:
    creds = config.myob_credentials()
    async with httpx.AsyncClient(timeout=20) as client:
        resp = await client.post(
            config.MYOB_TOKEN_URL,
            data={
                "client_id": creds["client_id"],
                "client_secret": creds["client_secret"],
                **data,
            },
        )
    if resp.status_code != 200:
        raise MyobError(f"MYOB auth error {resp.status_code}: {resp.text[:300]}")
    return resp.json()


def _token_fields(tokens: dict) -> dict:
    return {
        "access_token": tokens["access_token"],
        "refresh_token": tokens["refresh_token"],
        "expires_at": int(time.time()) + int(tokens.get("expires_in") or 1200),
        "scope": tokens.get("scope", config.MYOB_SCOPE),
    }


def _page(title: str, body: str, status: int = 200) -> HTMLResponse:
    return HTMLResponse(
        f"<!doctype html><title>{title}</title>"
        f"<body style='font-family:sans-serif;max-width:40em;margin:3em auto'>"
        f"<h2>{title}</h2><p>{body}</p></body>",
        status_code=status,
    )


async def oauth_callback(request: Request):
    q = request.query_params
    if q.get("error"):
        return _page("MYOB connection failed", "MYOB returned an error. "
                     "Ask your assistant for a new link and try again.", 400)
    session = store.pop_auth_session(q.get("state", ""))
    if not session or session.get("kind") != "myob":
        return _page("Link expired", "This MYOB login link is invalid or "
                     "expired. Ask your assistant for a new one.", 400)
    try:
        tokens = await _token_request(
            {
                "code": q.get("code", ""),
                "redirect_uri": redirect_uri(),
                "scope": config.MYOB_SCOPE,
                "grant_type": "authorization_code",
            }
        )
    except MyobError:
        return _page("MYOB connection failed", "MYOB did not accept the "
                     "login. Ask your assistant for a new link and try "
                     "again.", 400)
    data = {
        **_token_fields(tokens),
        "myob_username": (tokens.get("user") or {}).get("username"),
        "connected_at": int(time.time()),
    }
    if business_id := q.get("businessId"):
        data["company_file_id"] = business_id
        data["company_file_uri"] = f"{config.MYOB_API_URL}/{business_id}"
    store.update_myob_connection(session["user_id"], data)
    return _page(
        "MYOB connected",
        "You can close this tab and go back to your AI assistant."
        + ("" if business_id else " Ask it to list and select your MYOB "
           "company file."),
    )


def _iso(d: date) -> str:
    return f"{d.isoformat()}T00:00:00"


class MyobClient:
    """Per-user MYOB client bound to the selected company file."""

    def __init__(self, user_id: str, connection: dict | None = None):
        self.user_id = user_id
        self.conn = connection or store.get_myob_connection(user_id)
        if not self.conn or not self.conn.get("access_token"):
            raise MyobError(
                "MYOB is not connected. Call connect_myob and open the link."
            )

    @property
    def company_file_uri(self) -> str:
        uri = self.conn.get("company_file_uri")
        if not uri:
            raise MyobError(
                "No MYOB company file selected. Call "
                "list_myob_company_files then select_myob_company_file."
            )
        return uri.rstrip("/")

    async def _token(self) -> str:
        if int(self.conn.get("expires_at", 0)) - 120 > time.time():
            return self.conn["access_token"]
        tokens = await _token_request(
            {
                "refresh_token": self.conn["refresh_token"],
                "grant_type": "refresh_token",
            }
        )
        fields = _token_fields(tokens)
        store.update_myob_connection(self.user_id, fields)
        self.conn.update(fields)
        return fields["access_token"]

    async def _headers(self) -> dict:
        headers = {
            "Authorization": f"Bearer {await self._token()}",
            "x-myobapi-key": config.myob_credentials()["client_id"],
            "x-myobapi-version": "v2",
            "Accept": "application/json",
            "Accept-Encoding": "gzip,deflate",
        }
        if self.conn.get("cf_token"):
            headers["x-myobapi-cftoken"] = self.conn["cf_token"]
        return headers

    async def _get(self, url: str, params: dict | None = None) -> Any:
        async with httpx.AsyncClient(timeout=25) as client:
            resp = await client.get(
                url, params=params, headers=await self._headers()
            )
        if resp.status_code == 401:
            raise MyobError(
                "MYOB rejected the request (401). Reconnect with connect_myob,"
                " or set the company file sign-in with "
                "select_myob_company_file if the file has its own password."
            )
        if resp.status_code >= 400:
            raise MyobError(
                f"MYOB API {resp.status_code} GET {url}: {resp.text[:500]}"
            )
        return resp.json()

    async def _get_all(self, path: str, params: dict | None = None) -> list:
        url = f"{self.company_file_uri}/{path.lstrip('/')}"
        params = {"$top": 1000, **(params or {})}
        items: list = []
        for _ in range(MAX_PAGES):
            page = await self._get(url, params)
            if isinstance(page, list):
                return items + page
            items.extend(page.get("Items") or [])
            url, params = page.get("NextPageLink"), None
            if not url:
                break
        return items

    async def company_files(self) -> list[dict]:
        files = await self._get(f"{config.MYOB_API_URL}/")
        return files if isinstance(files, list) else files.get("Items", [])

    async def payroll_details(self) -> list[dict]:
        return await self._get_all("Contact/EmployeePayrollDetails")

    async def employees(self) -> list[dict]:
        return await self._get_all("Contact/Employee")

    async def timesheets(self, start: date, end: date) -> list[dict]:
        return await self._get_all(
            "Payroll/Timesheet",
            {"StartDate": _iso(start), "EndDate": _iso(end)},
        )

    async def payroll_advice(self, start: date, end: date) -> list[dict]:
        """Pay slips whose payment date is between start and end."""
        flt = (
            f"PaymentDate ge datetime'{_iso(start)}' and "
            f"PaymentDate le datetime'{end.isoformat()}T23:59:59'"
        )
        return await self._get_all(
            "Report/Payroll/EmployeePayrollAdvice", {"$filter": flt}
        )


def cf_token(username: str, password: str) -> str:
    return base64.b64encode(f"{username}:{password}".encode()).decode()
