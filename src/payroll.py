"""Pure payroll helpers joining MYOB employees, Deputy employees and the
stored pay profiles. No network or storage access, so it is unit-testable."""

import re
import secrets
import time
import unicodedata
from collections import Counter

PAY_TYPES = ("salaried", "hourly", "casual")


def name_tokens(name: str | None) -> frozenset[str]:
    """Lower-case name words with Latin accents removed (Lê -> le, O'Brien
    kept whole); other scripts keep their combining signs."""
    text, kept = unicodedata.normalize("NFKD", (name or "").casefold()), []
    for c in text:
        if unicodedata.combining(c) and kept and kept[-1].isascii():
            continue
        kept.append(c if c.isalnum() or c == "'"
                    or unicodedata.category(c).startswith("M") else " ")
    return frozenset(t.strip("'") for t in "".join(kept).split() if t.strip("'"))


def match_deputy_ids(
    myob_names: dict[str, str], deputy_employees: list[dict]
) -> dict[str, int]:
    """Map MYOB employee UID -> Deputy employee id by name. MYOB may store
    "Last, First" so names compare as token sets; a unique match where one
    name extends the other (e.g. a middle name) is also accepted. A Deputy
    employee matched by several MYOB cards is left unlinked."""
    deputy = [
        (int(e["Id"]), name_tokens(e.get("DisplayName")
                                   or f"{e.get('FirstName', '')} {e.get('LastName', '')}"))
        for e in deputy_employees
    ]
    out: dict[str, int] = {}
    for uid, name in myob_names.items():
        tokens = name_tokens(name)
        if len(tokens) < 2:
            continue
        exact = [i for i, t in deputy if t == tokens]
        loose = [i for i, t in deputy
                 if len(t) >= 2 and (t <= tokens or tokens <= t)]
        found = exact if len(exact) == 1 else loose
        if len(found) == 1:
            out[uid] = found[0]
    claims = Counter(out.values())
    return {uid: i for uid, i in out.items() if claims[i] == 1}


def _wage(details: dict) -> dict:
    return details.get("Wage") or {}


def derived_pay_type(details: dict) -> str:
    if _wage(details).get("PayBasis") == "Salary":
        return "salaried"
    if details.get("EmploymentStatus") == "Casual":
        return "casual"
    return "hourly"


def employee_row(
    details: dict, profile: dict | None, deputy_id: int | None
) -> dict:
    """One employee as seen by the pay-run tools. Never includes TFN or
    bank details."""
    profile = profile or {}
    emp = details.get("Employee") or {}
    wage = _wage(details)
    pay_type = profile.get("pay_type") or derived_pay_type(details)
    expects = profile.get("expects_timesheet")
    linked = profile.get("deputy_employee_id")
    return {
        "employee_uid": emp.get("UID"),
        "card_id": emp.get("DisplayID"),
        "name": emp.get("Name"),
        "pay_type": pay_type,
        "pay_type_source": "profile" if profile.get("pay_type") else "myob",
        "expects_timesheet": pay_type != "salaried" if expects is None else expects,
        "myob_pay_basis": wage.get("PayBasis"),
        "employment_status": details.get("EmploymentStatus"),
        "pay_frequency": wage.get("PayFrequency"),
        "hours_per_period": wage.get("HoursInWeeklyPayPeriod"),
        "hourly_rate": wage.get("HourlyRate"),
        "annual_salary": wage.get("AnnualSalary"),
        "start_date": (details.get("StartDate") or "")[:10] or None,
        "termination_date": (details.get("TerminationDate") or "")[:10] or None,
        "expected_hours": profile.get("expected_hours"),
        "expected_gross": profile.get("expected_gross"),
        "deputy_employee_id": linked or deputy_id,
        "deputy_link": "profile" if linked else ("name" if deputy_id else None),
        "standing_notes": profile.get("standing_notes", []),
        "open_pay_notes": [n for n in profile.get("pay_notes", [])
                           if not n.get("done")],
    }


def is_terminated(row: dict, on: str) -> bool:
    end = row.get("termination_date")
    return bool(end) and end < on


def resolve(rows: list[dict], employee: str) -> dict:
    """Find one employee by MYOB UID, card ID, Deputy id or (partial) name."""
    key = str(employee).strip()
    for field in ("employee_uid", "card_id"):
        hit = [r for r in rows if str(r.get(field) or "").casefold() == key.casefold()]
        if len(hit) == 1:
            return hit[0]
    if key.isdigit():
        hit = [r for r in rows if r.get("deputy_employee_id") == int(key)]
        if len(hit) == 1:
            return hit[0]
    tokens = name_tokens(key)
    hit = [r for r in rows if tokens and tokens <= name_tokens(r.get("name"))]
    if not hit:
        needle = key.casefold()
        hit = [r for r in rows if needle in (r.get("name") or "").casefold()]
    if len(hit) == 1:
        return hit[0]
    if not hit:
        raise ValueError(f"No MYOB employee matches {employee!r}")
    names = ", ".join(r.get("name") or "?" for r in hit)
    raise ValueError(f"{employee!r} matches several employees: {names}")


def new_note(note: str, pay_period_end: str | None) -> dict:
    return {
        "id": secrets.token_hex(4),
        "note": note,
        "pay_period_end": pay_period_end,
        "done": False,
        "at": int(time.time()),
    }


def notes_due(row: dict, period_end: str) -> list[dict]:
    """Open one-off notes for this pay run: undated ones and any dated on
    or before period_end (so overdue notes keep showing)."""
    return [
        n for n in row.get("open_pay_notes", [])
        if not n.get("pay_period_end") or n["pay_period_end"] <= period_end
    ]
