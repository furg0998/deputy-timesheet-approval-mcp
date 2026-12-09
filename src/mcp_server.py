import asyncio
import inspect
import time
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from starlette.middleware.cors import CORSMiddleware
from starlette.responses import JSONResponse

import auth
import config
import deputy
import myob
import payroll
import shortcuts
import store

mcp = FastMCP(
    "deputy-timesheet-approval",
    instructions=(
        "Approve Deputy timesheets with memory. Use get_approval_queue to "
        "see pending timesheets enriched with per-employee history, flags "
        "and notes from previous approval sessions. Approve, discard or "
        "unapprove with the write tools - every action is recorded so "
        "future sessions can spot unusual patterns. WARNING: this server is "
        "connected to a live Deputy account. Tools marked TRANSACTIONAL "
        "change real timesheets and payroll; never call them to test or "
        "explore, and only call them after the user has explicitly asked "
        "for that specific action. MYOB AccountRight payroll can be linked "
        "with connect_myob; MYOB tools only read MYOB, and pay profiles and "
        "pay notes (salaried vs hourly, expected hours, reminders for the "
        "next pay run) are stored on this server. For a weekly pay run: "
        "prepare_pay_run (before processing in MYOB), then compare_pay_runs "
        "(after processing, before STP/super/bank), and pay_run_status / "
        "update_pay_run_step to track the manual MYOB, STP, super and bank "
        "steps, which this server cannot perform. " + shortcuts.INSTRUCTIONS
    ),
    stateless_http=True,
    json_response=True,
    streamable_http_path="/mcp",
    transport_security=TransportSecuritySettings(
        enable_dns_rebinding_protection=False
    ),
)


def _user() -> dict:
    user = auth.current_user.get()
    if not user:
        raise RuntimeError("Not authenticated")
    return user


def _client() -> deputy.DeputyClient:
    return deputy.DeputyClient(_user())


_TRANSACTIONAL = (
    "TRANSACTIONAL: changes live Deputy payroll data. Do not call to test "
    "or explore; only call after the user explicitly asks for this action."
)


def _transactional_tool():
    def register(fn):
        return mcp.tool(
            description=f"{_TRANSACTIONAL}\n\n{inspect.cleandoc(fn.__doc__)}",
            annotations=ToolAnnotations(
                readOnlyHint=False, destructiveHint=True
            ),
        )(fn)

    return register


def _tz() -> ZoneInfo:
    return ZoneInfo(config.DEPUTY_TIMEZONE)


def _today() -> date:
    return datetime.now(_tz()).date()


def _to_unix(d: str, days: int = 0) -> int:
    """Unix time of local midnight at the start of date d (+ days)."""
    day = datetime.strptime(d, "%Y-%m-%d").date() + timedelta(days=days)
    return int(datetime.combine(day, datetime.min.time(), _tz()).timestamp())


def _emp_name(ts: dict) -> str | None:
    return ((ts.get("_DPMetaData") or {}).get("EmployeeInfo") or {}).get(
        "DisplayName"
    )


async def _record(user: dict, ts_id: int, action: str, timesheet: dict | None):
    emp_id = int((timesheet or {}).get("Employee") or 0)
    if emp_id:
        store.record_approval_event(
            user["user_id"], emp_id, ts_id, action, timesheet
        )


_QUERY_MAX = 500
_BREAK_TYPES = {"M": "meal", "R": "rest"}


def _breaks(ts: dict) -> list[dict]:
    """Breaks from the timesheet's Slots; falls back to the Mealbreak
    duration for records without slot detail."""
    out = []
    for slot in ts.get("Slots") or []:
        if slot.get("strType") != "B" or slot.get("blnEmptySlot"):
            continue
        kind = (slot.get("mixedActivity") or {}).get("strBreakType")
        secs = int(slot.get("intEnd") or 0) - int(slot.get("intStart") or 0)
        out.append(
            {
                "type": _BREAK_TYPES.get(kind, kind or "unknown"),
                "minutes": max(secs, 0) // 60,
            }
        )
    if not out and (mins := deputy._mealbreak_minutes(ts)):
        out.append({"type": "meal", "minutes": mins})
    return out


def _self_created(ts: dict) -> bool:
    creator, emp = ts.get("Creator"), ts.get("Employee")
    return bool(creator) and int(creator) == int(emp or 0)


def _summary(t: dict) -> dict:
    return {
        "id": t["Id"],
        "employee_id": t.get("Employee"),
        "employee_name": _emp_name(t),
        "date": t.get("Date"),
        "start": t.get("StartTimeLocalized"),
        "end": t.get("EndTimeLocalized"),
        "hours": t.get("TotalTime"),
        "cost": t.get("Cost"),
        "breaks": _breaks(t),
        "time_approved": t.get("TimeApproved"),
        "pay_approved": t.get("PayRuleApproved"),
        "exported": t.get("Exported"),
        "pay_staged": t.get("PayStaged"),
        "pay_cycle_id": t.get("PaycycleId"),
        "discarded": t.get("Discarded"),
        "disputed": t.get("Disputed"),
        "in_progress": t.get("IsInProgress"),
        "is_leave": t.get("IsLeave"),
        "roster_id": t.get("Roster"),
        "self_created": _self_created(t),
        "created": t.get("Created"),
        "modified": t.get("Modified"),
        "employee_comment": t.get("EmployeeComment"),
    }


def _timesheet_anomalies(ts: dict) -> list[str]:
    out: list[str] = []
    total = ts.get("TotalTime") or 0
    in_progress = ts.get("IsInProgress")
    leave = ts.get("IsLeave")
    if not in_progress and (
        not total or not ts.get("StartTime") or not ts.get("EndTime")
    ):
        out.append("empty: no hours or missing start/end time")
    if total > 10:
        out.append(f"long shift: {total:.1f}h")
    if ts.get("Disputed"):
        out.append("marked as disputed")
    breaks = _breaks(ts)
    if total > 5 and not leave and not any(
        b["type"] == "meal" for b in breaks
    ):
        if breaks:
            out.append(f"{total:.1f}h shift with no meal break (rest break only)")
        else:
            out.append(f"{total:.1f}h shift with no break recorded")
    if total and not ts.get("Cost") and not leave:
        out.append(
            "$0 cost (pay rules not yet approved)"
            if not ts.get("PayRuleApproved")
            else "$0 cost"
        )
    if _self_created(ts) and not ts.get("Roster") and not leave:
        out.append("created by the employee with no rostered shift")
    day = str(ts.get("Date") or "")[:10]
    return [f"timesheet {ts.get('Id')} ({day}): {a}" for a in out]


def _anomalies(emp_id: int, timesheets: list[dict], profile: dict,
               history: list[dict]) -> list[str]:
    out: list[str] = []
    for f in profile.get("flags", [])[-3:]:
        out.append(f"flagged: {f.get('reason')} ({f.get('type')})")
    for ts in timesheets:
        out.extend(_timesheet_anomalies(ts))
    past_hours = [
        float(h["total_time"]) for h in history if h.get("total_time")
    ]
    avg = sum(past_hours) / len(past_hours) if past_hours else 0
    if avg:
        for ts in timesheets:
            total = ts.get("TotalTime") or 0
            if total and abs(total - avg) / avg > 0.3:
                out.append(
                    f"timesheet {ts.get('Id')}: {total:.1f}h is >30% off "
                    f"this employee's usual {avg:.1f}h"
                )
    return list(dict.fromkeys(out))


def _parse_since(value: str) -> datetime:
    """YYYY-MM-DD (local midnight) or an ISO datetime."""
    if len(value) == 10:
        return datetime.fromtimestamp(_to_unix(value), _tz())
    dt = datetime.fromisoformat(value)
    return dt if dt.tzinfo else dt.replace(tzinfo=_tz())


@mcp.tool()
async def get_approval_queue(
    date_from: str | None = None,
    date_to: str | None = None,
) -> dict:
    """List employees with pending timesheets for a date range, enriched
    with stored history, flags and notes. Dates are YYYY-MM-DD; defaults to
    the previous 14 days ending today. Start here for weekly approvals."""
    user = _user()
    client = _client()
    end = _today()
    start = end - timedelta(days=14)
    df = date_from or start.isoformat()
    dt = date_to or end.isoformat()

    timesheets = await client.query_timesheets(
        _to_unix(df), _to_unix(dt, days=1), time_approved=False,
        discarded=False, max_results=_QUERY_MAX,
    )

    by_emp: dict[int, list[dict]] = {}
    for ts in timesheets:
        by_emp.setdefault(int(ts["Employee"]), []).append(ts)
    all_ids = sorted(by_emp)
    profiles = store.get_employee_profiles(user["user_id"], all_ids)
    names = {
        emp_id: next((n for n in map(_emp_name, sheets) if n), None)
        or profiles.get(emp_id, {}).get("employee_name")
        for emp_id, sheets in by_emp.items()
    }
    missing = [e for e, n in names.items() if not n]
    if missing:
        for emp in await client.query_employees(missing):
            names[int(emp["Id"])] = emp.get("DisplayName")

    queue = []
    for emp_id in all_ids:
        sheets = by_emp.get(emp_id, [])
        profile = profiles.get(emp_id, {})
        history = store.get_approval_history(
            user["user_id"], emp_id, limit=30
        )
        queue.append(
            {
                "employee_id": emp_id,
                "employee_name": names.get(emp_id),
                "watch": profile.get("watch", False),
                "flags": profile.get("flags", []),
                "notes": profile.get("notes", []),
                "prior_approvals": len(history),
                "anomalies": _anomalies(
                    emp_id, sheets, profile, history
                ),
                "pending_timesheets": [
                    {
                        k: v
                        for k, v in _summary(t).items()
                        if k not in ("employee_id", "employee_name")
                    }
                    for t in sheets
                ],
                "pending_count": len(sheets),
            }
        )
    return {
        "date_from": df,
        "date_to": dt,
        "employee_count": len(queue),
        "truncated": len(timesheets) >= _QUERY_MAX,
        "queue": queue,
    }


@mcp.tool()
async def list_timesheets(
    date_from: str,
    date_to: str,
    employee_id: int | None = None,
    employee_name: str | None = None,
    approved: bool | None = None,
    exported: bool | None = None,
    modified_since: str | None = None,
    include_discarded: bool = False,
    limit: int = 100,
) -> dict:
    """Query timesheets whose shift starts between date_from and date_to
    (YYYY-MM-DD, inclusive). Optional filters: employee_id, employee_name
    (case-insensitive partial match), approved (time approval), exported
    (sent to payroll), modified_since (YYYY-MM-DD or ISO datetime; matches
    records created or edited since then) and include_discarded (discarded
    timesheets are hidden by default). Returns at most `limit` rows;
    `truncated` is true when more matched, so narrow the filters."""
    client = _client()
    sheets = await client.query_timesheets(
        _to_unix(date_from),
        _to_unix(date_to, days=1),
        employee_id=employee_id,
        time_approved=approved,
        discarded=None if include_discarded else False,
        max_results=_QUERY_MAX,
    )
    capped = len(sheets) >= _QUERY_MAX
    if employee_name:
        names = {int(t["Employee"]): _emp_name(t) for t in sheets if _emp_name(t)}
        missing = {int(t["Employee"]) for t in sheets} - set(names)
        for emp in await client.query_employees(sorted(missing)):
            names[int(emp["Id"])] = emp.get("DisplayName")
        needle = employee_name.casefold()
        sheets = [
            t for t in sheets
            if needle
            in (_emp_name(t) or names.get(int(t["Employee"])) or "").casefold()
        ]
    if exported is not None:
        sheets = [t for t in sheets if bool(t.get("Exported")) == exported]
    if modified_since:
        since = _parse_since(modified_since)
        sheets = [
            t for t in sheets
            if (stamp := t.get("Modified") or t.get("Created"))
            and datetime.fromisoformat(stamp) >= since
        ]
    limit = max(1, min(limit, _QUERY_MAX))
    return {
        "count": len(sheets),
        "truncated": capped or len(sheets) > limit,
        "timesheets": [_summary(t) for t in sheets[:limit]],
    }


@mcp.tool()
async def get_timesheets(timesheet_ids: list[int]) -> dict:
    """Summaries (times, breaks, cost, approval/export state, created and
    modified times) for up to 100 timesheets in one Deputy call. Prefer this
    over calling get_timesheet_detail in a loop."""
    ids = list(dict.fromkeys(int(i) for i in timesheet_ids))
    if len(ids) > 100:
        raise ValueError("At most 100 timesheet_ids per call")
    sheets = await _client().get_timesheets(ids)
    found = {int(t["Id"]) for t in sheets}
    return {
        "count": len(sheets),
        "timesheets": [_summary(t) for t in sheets],
        "not_found": [i for i in ids if i not in found],
    }


@mcp.tool()
async def get_timesheet_detail(timesheet_id: int, full: bool = False) -> dict:
    """Detail for one timesheet: summary, anomalies, pay-range summary and
    any timesheet questions Deputy requires before approval. Pass full=true
    to include the raw Deputy record."""
    client = _client()
    ts = await client.get_timesheet(timesheet_id)
    if not ts:
        raise deputy.DeputyError(f"Timesheet {timesheet_id} not found")
    summary = await client.range_summary(timesheet_id)
    try:
        questions = await client.timesheet_questions(timesheet_id, ts)
    except deputy.DeputyError as e:
        questions = {"error": str(e)}
    return {
        "timesheet": ts if full else _summary(ts),
        "anomalies": _timesheet_anomalies(ts),
        "range_summary": summary,
        "questions": questions,
    }


@mcp.tool()
async def suggest_rounding(timesheet_id: int) -> dict:
    """Get Deputy's suggested rounding for a timesheet before approving.
    Read-only: does not change the timesheet."""
    return await _client().suggest_rounding(timesheet_id)


@_transactional_tool()
async def approve_timesheet(
    timesheet_id: int,
    set_properties: dict | None = None,
    set_answers: dict | None = None,
) -> dict:
    """Approve a timesheet for time AND pay. Optionally pass setProperties /
    setAnswers to override properties or answer required questions. The
    approval is recorded in local history for future anomaly detection."""
    user = _user()
    client = _client()
    ts = await client.get_timesheet(timesheet_id)
    result = await client.approve(
        timesheet_id,
        set_properties=set_properties,
        set_answers=set_answers,
        timesheet=ts,
    )
    await _record(user, timesheet_id, "approve", ts)
    return {"result": result, "recorded": True}


@_transactional_tool()
async def approve_time_only(timesheet_id: int) -> dict:
    """Approve only the time component of a timesheet (not pay)."""
    user = _user()
    client = _client()
    ts = await client.get_timesheet(timesheet_id)
    result = await client.approve_time(timesheet_id, ts)
    await _record(user, timesheet_id, "approve-time", ts)
    return {"result": result, "recorded": True}


@_transactional_tool()
async def batch_approve(timesheet_ids: list[int]) -> dict:
    """Approve multiple timesheets (time and pay) in one call. Use for the
    clean part of the weekly queue after anomalies are reviewed."""
    user = _user()
    client = _client()
    result = await client.batch("approve", timesheet_ids)
    for ts_id in timesheet_ids:
        ts = await client.get_timesheet(ts_id)
        await _record(user, ts_id, "batch-approve", ts)
    return {"result": result, "recorded": len(timesheet_ids)}


@_transactional_tool()
async def unapprove_timesheet(timesheet_id: int) -> dict:
    """Unapprove a timesheet (both time and pay components)."""
    user = _user()
    client = _client()
    ts = await client.get_timesheet(timesheet_id)
    result = await client.unapprove(timesheet_id)
    await _record(user, timesheet_id, "unapprove", ts)
    return {"result": result, "recorded": True}


@_transactional_tool()
async def unapprove_pay(timesheet_id: int) -> dict:
    """Unapprove only the pay component, leaving time approved."""
    user = _user()
    client = _client()
    ts = await client.get_timesheet(timesheet_id)
    result = await client.unapprove_pay(timesheet_id)
    await _record(user, timesheet_id, "unapprove-pay", ts)
    return {"result": result, "recorded": True}


@_transactional_tool()
async def discard_timesheet(timesheet_id: int) -> dict:
    """Discard a timesheet (e.g. a duplicate or erroneous record)."""
    user = _user()
    client = _client()
    ts = await client.get_timesheet(timesheet_id)
    result = await client.discard(timesheet_id)
    await _record(user, timesheet_id, "discard", ts)
    return {"result": result, "recorded": True}


@_transactional_tool()
async def reinstate_timesheet(timesheet_id: int) -> dict:
    """Reinstate a previously discarded timesheet."""
    user = _user()
    client = _client()
    ts = await client.get_timesheet(timesheet_id)
    result = await client.reinstate(timesheet_id)
    await _record(user, timesheet_id, "reinstate", ts)
    return {"result": result, "recorded": True}


@_transactional_tool()
async def add_timesheet_comment(timesheet_id: int, content: str) -> dict:
    """Add a comment to a timesheet - useful for recording why a timesheet
    was or was not approved."""
    return await _client().add_comment(timesheet_id, content)


@mcp.tool()
async def save_employee_note(employee_id: int, note: str) -> dict:
    """Save a persistent note about an employee (e.g. 'asked for extra
    weekend shifts in November'). Notes show up in future queues."""
    return store.save_employee_note(
        _user()["user_id"], employee_id, note
    )


@mcp.tool()
async def flag_employee(
    employee_id: int,
    reason: str,
    flag_type: str = "watch",
    employee_name: str | None = None,
) -> dict:
    """Flag an employee for attention (e.g. repeated unusual approvals).
    Flagged employees are highlighted in get_approval_queue. flag_type is a
    free-form label like 'watch', 'recurring-anomaly', 'reviewed'."""
    return store.set_employee_flag(
        _user()["user_id"], employee_id, reason, flag_type, employee_name
    )


@mcp.tool()
async def clear_employee_flags(employee_id: int) -> dict:
    """Clear all flags on an employee once concerns are resolved."""
    return store.clear_employee_flags(_user()["user_id"], employee_id)


@mcp.tool()
async def get_employee_profile(employee_id: int) -> dict:
    """Stored profile for an employee: notes, flags, watch status and their
    approval history recorded through this server."""
    user = _user()
    profile = store.get_employee_profile(user["user_id"], employee_id)
    return {
        **profile,
        "history": store.get_approval_history(
            user["user_id"], employee_id, limit=50
        ),
    }


@mcp.tool()
async def get_approval_history(
    employee_id: int | None = None, limit: int = 50
) -> list[dict]:
    """Approval actions previously recorded via this server, newest first.
    Pass employee_id to scope to one employee."""
    return store.get_approval_history(
        _user()["user_id"], employee_id, limit
    )


@mcp.tool()
async def check_connection() -> dict:
    """Verify Deputy connectivity and permissions for the current user."""
    client = _client()
    perms = await client.config_and_permissions()
    return {
        "endpoint": client.endpoint,
        "user": (_user().get("deputy_me") or {}),
        "permissions": perms,
    }


# --- MYOB payroll (read-only against MYOB) ---


def _myob() -> myob.MyobClient:
    return myob.MyobClient(_user()["user_id"])


async def _payroll_rows(include_terminated: bool = True) -> list[dict]:
    user_id = _user()["user_id"]
    details = await _myob().payroll_details()
    profiles = store.get_pay_profiles(user_id)
    names = {
        d["Employee"]["UID"]: d["Employee"].get("Name")
        for d in details if (d.get("Employee") or {}).get("UID")
    }
    try:
        deputy_emps = await _client().list_employees()
    except deputy.DeputyError:
        deputy_emps = []
    matches = payroll.match_deputy_ids(names, deputy_emps)
    rows = [
        payroll.employee_row(d, profiles.get(uid), matches.get(uid))
        for d in details
        if (uid := (d.get("Employee") or {}).get("UID"))
    ]
    if not include_terminated:
        today = _today().isoformat()
        rows = [r for r in rows if not payroll.is_terminated(r, today)]
    return sorted(rows, key=lambda r: (r.get("name") or "").casefold())


async def _resolve_employee(employee: str) -> tuple[dict, dict]:
    row = payroll.resolve(await _payroll_rows(), employee)
    profile = store.get_pay_profile(_user()["user_id"], row["employee_uid"])
    profile.setdefault("name", row["name"])
    return row, profile


@mcp.tool()
async def connect_myob() -> dict:
    """Start linking MYOB AccountRight to this account. Returns a login link
    for the user to open in a browser; after logging in, MYOB redirects back
    here and the connection is saved. Only read access is used."""
    return {
        "login_url": myob.login_url(_user()["user_id"]),
        "expires_in_minutes": config.AUTH_SESSION_TTL // 60,
        "next": "Open login_url, sign in to MYOB and pick the company file, "
                "then call myob_status.",
    }


@mcp.tool()
async def myob_status() -> dict:
    """Whether MYOB is configured and connected, and which company file is
    selected."""
    conn = store.get_myob_connection(_user()["user_id"]) or {}
    return {
        "configured": myob.is_configured(),
        "connected": bool(conn.get("access_token")),
        "myob_username": conn.get("myob_username"),
        "company_file_id": conn.get("company_file_id"),
        "company_file_name": conn.get("company_file_name"),
        "company_file_sign_in": bool(conn.get("cf_token")),
        "scope": conn.get("scope"),
    }


@mcp.tool()
async def list_myob_company_files() -> list[dict]:
    """MYOB company files the connected MYOB user can access."""
    files = await _myob().company_files()
    return [
        {
            "id": f.get("Id"),
            "name": f.get("Name"),
            "uri": f.get("Uri") or f.get("URI"),
            "product": (f.get("ProductLevel") or {}).get("Name"),
            "country": f.get("Country"),
        }
        for f in files
    ]


@mcp.tool()
async def select_myob_company_file(
    company_file_id: str,
    username: str | None = None,
    password: str | None = None,
) -> dict:
    """Choose which MYOB company file the payroll tools read. username and
    password are only needed if the company file has its own sign-in
    (most online files don't); they are stored encoded for MYOB calls."""
    user_id = _user()["user_id"]
    client = _myob()
    try:
        files = await client.company_files()
    except myob.MyobError:
        files = []
    match = next((f for f in files if f.get("Id") == company_file_id), None)
    if not match and company_file_id != client.conn.get("company_file_id"):
        raise myob.MyobError(f"Company file {company_file_id} not found")
    match = match or {"Name": client.conn.get("company_file_name")}
    data = {
        "company_file_id": company_file_id,
        "company_file_name": match.get("Name"),
        "company_file_uri": match.get("Uri") or match.get("URI")
        or f"{config.MYOB_API_URL}/{company_file_id}",
    }
    if username:
        data["cf_token"] = myob.cf_token(username, password or "")
    store.update_myob_connection(user_id, data)
    return {k: v for k, v in data.items() if k != "cf_token"}


@mcp.tool()
async def disconnect_myob() -> dict:
    """Forget the stored MYOB tokens and company file selection. Pay
    profiles and notes are kept."""
    store.delete_myob_connection(_user()["user_id"])
    return {"disconnected": True}


@mcp.tool()
async def list_payroll_employees(include_terminated: bool = False) -> dict:
    """MYOB payroll employees joined with their pay profile: pay type
    (salaried/hourly/casual), whether a timesheet is expected, pay basis,
    rate/salary, hours per period, linked Deputy employee id, standing notes
    and open one-off pay notes. Terminated staff are hidden by default."""
    rows = await _payroll_rows(include_terminated)
    return {
        "count": len(rows),
        "unlinked_to_deputy": [
            r["name"] for r in rows
            if r["expects_timesheet"] and not r["deputy_employee_id"]
        ],
        "employees": rows,
    }


@mcp.tool()
async def get_pay_profile(employee: str) -> dict:
    """Pay profile and MYOB payroll details for one employee. `employee`
    is a MYOB card ID, MYOB UID, Deputy employee id or name."""
    row, _ = await _resolve_employee(employee)
    return row


@mcp.tool()
async def set_pay_profile(
    employee: str,
    pay_type: str | None = None,
    expects_timesheet: bool | None = None,
    expected_hours: float | None = None,
    expected_gross: float | None = None,
    deputy_employee_id: int | None = None,
) -> dict:
    """Record how an employee is paid so pay-run checks know what to
    expect. pay_type is salaried, hourly or casual (defaults from MYOB's pay
    basis); expects_timesheet defaults to false for salaried staff;
    expected_hours / expected_gross are the usual amounts per pay period;
    deputy_employee_id links the Deputy employee when names don't match.
    Only changes this server's records, not MYOB."""
    if pay_type is not None and pay_type not in payroll.PAY_TYPES:
        raise ValueError(f"pay_type must be one of {payroll.PAY_TYPES}")
    _, profile = await _resolve_employee(employee)
    updates = {
        "pay_type": pay_type,
        "expects_timesheet": expects_timesheet,
        "expected_hours": expected_hours,
        "expected_gross": expected_gross,
        "deputy_employee_id": deputy_employee_id,
    }
    profile.update({k: v for k, v in updates.items() if v is not None})
    store.put_pay_profile(_user()["user_id"], profile)
    return (await _resolve_employee(employee))[0]


@mcp.tool()
async def add_pay_note(
    employee: str,
    note: str,
    one_off: bool = True,
    pay_period_end: str | None = None,
) -> dict:
    """Save a payroll note for an employee. One-off notes (default) are
    reminders for a pay run, e.g. "add $200 bonus" - they show up in pay-run
    prep until resolved; set pay_period_end (YYYY-MM-DD) to target a specific
    pay run, otherwise the next one. one_off=false saves a standing note
    such as "salaried 38h, never has timesheets"."""
    _, profile = await _resolve_employee(employee)
    entry = payroll.new_note(note, pay_period_end if one_off else None)
    key = "pay_notes" if one_off else "standing_notes"
    if not one_off:
        entry = {"id": entry["id"], "note": note, "at": entry["at"]}
    profile.setdefault(key, []).append(entry)
    store.put_pay_profile(_user()["user_id"], profile)
    return {"employee": profile.get("name"), "saved": entry, "kind": key}


@mcp.tool()
async def resolve_pay_note(
    employee: str, note_id: str, delete: bool = False
) -> dict:
    """Mark a one-off pay note as done (or delete a pay or standing note
    with delete=true)."""
    _, profile = await _resolve_employee(employee)
    found = None
    for key in ("pay_notes", "standing_notes"):
        notes = profile.get(key, [])
        for n in notes:
            if n.get("id") == note_id:
                found = n
                if delete:
                    notes.remove(n)
                else:
                    n["done"], n["done_at"] = True, int(time.time())
                break
    if not found:
        raise ValueError(f"No note {note_id} for {profile.get('name')}")
    store.put_pay_profile(_user()["user_id"], profile)
    return {"employee": profile.get("name"), "note": found, "deleted": delete}


# --- Weekly pay run ---


def _pay_settings() -> dict:
    return {**payroll.DEFAULT_SETTINGS,
            **(store.get_pay_settings(_user()["user_id"]) or {})}


def _period(period_end: str | None) -> tuple[date, date, dict]:
    settings = _pay_settings()
    end = (date.fromisoformat(period_end) if period_end
           else payroll.latest_period_end(settings, _today()))
    start, end = payroll.period_bounds(settings, end)
    return start, end, settings


async def _pays(start: date, end: date, periods: int, settings: dict):
    """Processed pays grouped by period end, covering `periods` earlier
    periods plus a few weeks of payment-date lag after `end`."""
    lookback = timedelta(days=payroll.period_days(settings) * periods)
    advice = await _myob().payroll_advice(start - lookback, end + timedelta(days=21))
    return payroll.pays_by_period(advice)


def _split(pays: dict, start: date, end: date, periods: int):
    """(this period's pays, earlier periods newest first)."""
    lo, hi = start.isoformat(), end.isoformat()
    current = payroll.combine_pays(
        [pays[k] for k in sorted(k for k in pays if lo <= k <= hi)])
    n = (end - start).days + 1
    earlier: dict[int, list] = {}
    for k in sorted(k for k in pays if k < lo):
        ago = ((start - date.fromisoformat(k)).days - 1) // n
        earlier.setdefault(ago, []).append(pays[k])
    past = [payroll.combine_pays(earlier[i]) for i in sorted(earlier)]
    return current, past[:periods]


async def _deputy_period(start: date, end: date) -> dict[int, dict]:
    sheets = await _client().query_timesheets(
        _to_unix(start.isoformat()), _to_unix(end.isoformat(), 1),
        discarded=False, max_results=500)
    return payroll.deputy_summary(sheets, _emp_name)


def _auto_steps(deputy_sum: dict | None, processed: bool | None) -> dict:
    auto = {}
    if deputy_sum is not None:
        open_ = sum(len(d["unapproved_ids"]) + len(d["in_progress_ids"])
                    for d in deputy_sum.values())
        unexported = sum(len(d["not_exported_ids"]) for d in deputy_sum.values())
        auto["deputy_approved"] = open_ == 0
        auto["deputy_exported"] = open_ == 0 and unexported == 0
    if processed is not None:
        auto["myob_pay_run"] = processed
    return auto


def _steps(run: dict, auto: dict) -> list[dict]:
    out = []
    for key, label in payroll.STEPS.items():
        saved = run["steps"].get(key, {})
        done = saved.get("done", auto.get(key, False))
        out.append({
            "step": key, "label": label, "done": done,
            "source": "ticked" if "done" in saved else (
                "detected" if key in auto else None),
            "note": saved.get("note"), "at": saved.get("at"),
        })
    return out


@mcp.tool()
async def set_pay_run_settings(
    frequency: str | None = None, period_end_example: str | None = None
) -> dict:
    """Pay frequency ('weekly' or 'fortnightly') and any past pay period end
    date (YYYY-MM-DD), used to work out each period. Default: weekly,
    periods ending Sunday."""
    settings = _pay_settings()
    if frequency:
        if frequency not in payroll.PERIOD_DAYS:
            raise ValueError(f"frequency must be one of {list(payroll.PERIOD_DAYS)}")
        settings["frequency"] = frequency
    if period_end_example:
        settings["reference_period_end"] = date.fromisoformat(
            period_end_example).isoformat()
    store.put_pay_settings(_user()["user_id"], settings)
    start, end, _ = _period(None)
    return {**settings, "current_period": {"start": start.isoformat(),
                                           "end": end.isoformat()}}


@mcp.tool()
async def prepare_pay_run(period_end: str | None = None, history_periods: int = 6) -> dict:
    """Checklist before processing a pay run in MYOB: Deputy timesheets not
    approved/exported, hourly staff with no timesheet, salaried staff with
    unexpected timesheets, Deputy vs MYOB timesheet hour mismatches, hours
    well off last period or the usual, new starters/terminations, rate
    changes and one-off pay notes due. period_end defaults to the latest
    period end on or before today (YYYY-MM-DD). Reads only."""
    start, end, settings = _period(period_end)
    rows, deputy_sum, myob_ts, pays = await asyncio.gather(
        _payroll_rows(),
        _deputy_period(start, end),
        _myob().timesheets(start, end),
        _pays(start, end, history_periods, settings),
    )
    current, past = _split(pays, start, end, history_periods)
    result = payroll.prepare(
        rows, deputy_sum, payroll.myob_timesheet_summary(myob_ts, start, end),
        past, start, end)
    run = store.get_pay_run(_user()["user_id"], end.isoformat())
    return {
        "period": {"start": start.isoformat(), "end": end.isoformat(),
                   "frequency": settings["frequency"]},
        "already_processed_in_myob": bool(current),
        "issues": result["issues"],
        "deputy": result["deputy"],
        "steps": _steps(run, _auto_steps(deputy_sum, bool(current))),
        "employees": result["employees"],
    }


@mcp.tool()
async def compare_pay_runs(period_end: str | None = None, periods: int = 6) -> dict:
    """Compare a processed MYOB pay run with the previous one and the average
    of the last `periods`: gross/hours changes, people paid last time but
    not this time, missing super or PAYG, and totals (net = bank payment,
    super = super payment, tax = PAYG for STP). Defaults to the latest
    processed period on or before period_end. Reads only."""
    start, end, settings = _period(period_end)
    pays = await _pays(start, end, periods, settings)
    processed = sorted(k for k in pays if k <= end.isoformat())
    if not processed:
        return {"error": f"No processed pays in MYOB up to {end.isoformat()}"}
    start, end = payroll.period_bounds(
        settings, payroll.period_end_containing(settings, date.fromisoformat(processed[-1])))
    current, past = _split(pays, start, end, periods)
    return {
        "period": {"start": start.isoformat(), "end": end.isoformat()},
        "compared_periods": len(past),
        **payroll.compare(current, past),
    }


@mcp.tool()
async def pay_run_status(period_end: str | None = None) -> dict:
    """Progress of a pay run: Deputy approved -> exported -> MYOB pay run ->
    STP -> super -> bank. The first three are detected from Deputy/MYOB
    unless ticked; tick the rest with update_pay_run_step. Also lists recent
    pay runs with open steps."""
    start, end, settings = _period(period_end)
    deputy_sum = processed = None
    try:
        deputy_sum = await _deputy_period(start, end)
    except deputy.DeputyError:
        pass
    try:
        current, _ = _split(await _pays(start, end, 0, settings), start, end, 0)
        processed = bool(current)
    except myob.MyobError:
        pass
    user_id = _user()["user_id"]
    run = store.get_pay_run(user_id, end.isoformat())
    steps = _steps(run, _auto_steps(deputy_sum, processed))
    earlier = []
    for r in store.list_pay_runs(user_id):
        if r["period_end"] >= end.isoformat():
            continue
        left = [label for key, label in payroll.STEPS.items()
                if not r["steps"].get(key, {}).get("done")]
        if left and r["steps"]:
            earlier.append({"period_end": r["period_end"], "open_steps": left})
    return {
        "period": {"start": start.isoformat(), "end": end.isoformat()},
        "steps": steps,
        "next_step": next((s["label"] for s in steps if not s["done"]), None),
        "earlier_runs_with_open_steps": earlier,
    }


@mcp.tool()
async def update_pay_run_step(
    step: str, done: bool = True, note: str | None = None,
    period_end: str | None = None,
) -> dict:
    """Tick (or untick) a pay run step: deputy_approved, deputy_exported,
    myob_pay_run, stp_lodged, super_paid, bank_paid. Optional note, e.g. a
    bank reference. Only updates this server's checklist."""
    if step not in payroll.STEPS:
        raise ValueError(f"step must be one of {list(payroll.STEPS)}")
    _, end, _ = _period(period_end)
    user_id = _user()["user_id"]
    run = store.get_pay_run(user_id, end.isoformat())
    entry = {"done": done, "at": int(time.time())}
    if note is not None:
        entry["note"] = note
    elif run["steps"].get(step, {}).get("note"):
        entry["note"] = run["steps"][step]["note"]
    run["steps"][step] = entry
    store.put_pay_run(user_id, run)
    return {"period_end": end.isoformat(), "steps": _steps(run, {})}


shortcuts.Shortcuts(
    mcp, store.ShortcutStorage(), lambda: _user()["user_id"]
).register()


class _IdempotentLifespan:
    """Mangum runs ASGI lifespan startup/shutdown on every invocation, but
    StreamableHTTPSessionManager.run() can only be entered once. Start the
    manager on the first startup and just ack the rest."""

    def __init__(self, app, session_manager):
        self.app = app
        self.manager = session_manager
        self._started = False

    async def __call__(self, scope, receive, send):
        if scope["type"] != "lifespan":
            return await self.app(scope, receive, send)
        while True:
            message = await receive()
            if message["type"] == "lifespan.startup":
                if not self._started:
                    self._started = True
                    self._cm = self.manager.run()
                    await self._cm.__aenter__()
                await send({"type": "lifespan.startup.complete"})
            elif message["type"] == "lifespan.shutdown":
                await send({"type": "lifespan.shutdown.complete"})
                return


def build_app():
    mcp.custom_route("/.well-known/oauth-authorization-server", ["GET"])(
        auth.authorization_server_metadata
    )
    mcp.custom_route("/.well-known/openid-configuration", ["GET"])(
        auth.authorization_server_metadata
    )
    mcp.custom_route("/.well-known/oauth-protected-resource", ["GET"])(
        auth.protected_resource_metadata
    )
    mcp.custom_route("/register", ["POST"])(auth.register)
    mcp.custom_route("/authorize", ["GET"])(auth.authorize)
    mcp.custom_route("/oauth/callback", ["GET"])(auth.oauth_callback)
    mcp.custom_route("/token", ["POST"])(auth.token)
    mcp.custom_route("/myob/callback", ["GET"])(myob.oauth_callback)
    mcp.custom_route("/", ["GET"])(
        lambda r: JSONResponse(
            {"service": "deputy-timesheet-approval-mcp", "mcp": "/mcp"}
        )
    )
    app = mcp.streamable_http_app()
    app.add_middleware(auth.BearerAuthMiddleware)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["*"],
        allow_headers=["*"],
    )
    return _IdempotentLifespan(app, mcp.session_manager)
