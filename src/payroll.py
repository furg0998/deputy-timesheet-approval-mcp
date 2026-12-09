"""Pure payroll helpers joining MYOB employees, Deputy employees and the
stored pay profiles. No network or storage access, so it is unit-testable."""

import re
import secrets
import time
import unicodedata
from collections import Counter
from datetime import date, timedelta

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


# --- Pay periods ---

PERIOD_DAYS = {"weekly": 7, "fortnightly": 14}
DEFAULT_SETTINGS = {"frequency": "weekly", "reference_period_end": "2024-01-07"}
STEPS = {
    "deputy_approved": "Deputy timesheets approved",
    "deputy_exported": "Deputy timesheets exported to MYOB",
    "myob_pay_run": "Pay run processed in MYOB",
    "stp_lodged": "STP pay event lodged with the ATO",
    "super_paid": "Super paid",
    "bank_paid": "Net pay sent from the bank",
}


def period_days(settings: dict) -> int:
    return PERIOD_DAYS[settings.get("frequency", "weekly")]


def latest_period_end(settings: dict, today: date) -> date:
    """The most recent pay period end on or before today."""
    ref = date.fromisoformat(settings.get("reference_period_end")
                             or DEFAULT_SETTINGS["reference_period_end"])
    n = period_days(settings)
    return ref + timedelta(days=((today - ref).days // n) * n)


def period_end_containing(settings: dict, day: date) -> date:
    end = latest_period_end(settings, day)
    return end if end == day else end + timedelta(days=period_days(settings))


def period_bounds(settings: dict, period_end: date) -> tuple[date, date]:
    return period_end - timedelta(days=period_days(settings) - 1), period_end


# --- Source summaries ---


def deputy_summary(timesheets: list[dict], name_of) -> dict[int, dict]:
    """Per Deputy employee: hours split by approval/export state."""
    out: dict[int, dict] = {}
    for t in timesheets:
        if t.get("Discarded"):
            continue
        emp = int(t["Employee"])
        s = out.setdefault(emp, {
            "deputy_employee_id": emp, "name": name_of(t), "hours": 0.0,
            "leave_hours": 0.0, "exported_hours": 0.0, "timesheets": 0,
            "unapproved_ids": [], "not_exported_ids": [], "in_progress_ids": [],
        })
        s["name"] = s["name"] or name_of(t)
        hours = float(t.get("TotalTime") or 0)
        s["hours"] += hours
        s["timesheets"] += 1
        if t.get("IsLeave"):
            s["leave_hours"] += hours
        if t.get("IsInProgress"):
            s["in_progress_ids"].append(t["Id"])
        elif not t.get("TimeApproved") or t.get("PayRuleApproved") is False:
            s["unapproved_ids"].append(t["Id"])
        elif not t.get("Exported"):
            s["not_exported_ids"].append(t["Id"])
        else:
            s["exported_hours"] += hours
    return out


def _day(value) -> str:
    return str(value or "")[:10]


def myob_timesheet_summary(
    timesheets: list[dict], start: date, end: date
) -> dict[str, dict]:
    """Per MYOB employee UID: timesheet hours dated within the period."""
    lo, hi = start.isoformat(), end.isoformat()
    out: dict[str, dict] = {}
    for ts in timesheets:
        uid = (ts.get("Employee") or {}).get("UID")
        if not uid:
            continue
        s = out.setdefault(uid, {"hours": 0.0, "unprocessed_hours": 0.0,
                                 "by_category": {}})
        for line in ts.get("Lines") or []:
            cat = (line.get("PayrollCategory") or {}).get("Name") or "?"
            for e in line.get("Entries") or []:
                if not lo <= _day(e.get("Date")) <= hi:
                    continue
                h = float(e.get("Hours") or 0)
                s["hours"] += h
                s["by_category"][cat] = s["by_category"].get(cat, 0) + h
                if not e.get("Processed"):
                    s["unprocessed_hours"] += h
    return out


def pays_by_period(advice: list[dict]) -> dict[str, dict[str, dict]]:
    """Group MYOB pay advice into {period_end: {employee_uid: pay}}; several
    pays for one employee and period (e.g. a bonus run) are summed."""
    out: dict[str, dict[str, dict]] = {}
    for a in sorted(advice, key=lambda a: _day(a.get("PaymentDate"))):
        emp = a.get("Employee") or {}
        uid, end = emp.get("UID"), _day(a.get("PayPeriodEndDate"))
        if not uid or not end:
            continue
        p = out.setdefault(end, {}).setdefault(uid, {
            "name": emp.get("Name"), "gross": 0.0, "net": 0.0, "tax": 0.0,
            "super": 0.0, "hours": 0.0, "by_category": {}, "pays": 0,
            "payment_dates": [], "hourly_rate": None, "annual_salary": None,
        })
        p["pays"] += 1
        p["gross"] += float(a.get("GrossPay") or 0)
        p["net"] += float(a.get("NetPay") or 0)
        p["payment_dates"].append(_day(a.get("PaymentDate")))
        p["hourly_rate"] = a.get("HourlyRate") or p["hourly_rate"]
        p["annual_salary"] = a.get("AnnualSalary") or p["annual_salary"]
        for line in a.get("Lines") or []:
            cat = line.get("PayrollCategory") or {}
            kind, amount = cat.get("Type"), float(line.get("Amount") or 0)
            if kind == "Tax":
                p["tax"] += amount
            elif kind == "Superannuation":
                p["super"] += amount
            elif kind == "Wage":
                hours = float(line.get("Hours") or 0)
                p["hours"] += hours
                name = cat.get("Name") or "?"
                c = p["by_category"].setdefault(name, {"hours": 0.0, "amount": 0.0})
                c["hours"] += hours
                c["amount"] += amount
    return out


def combine_pays(periods: list[dict[str, dict]]) -> dict[str, dict]:
    """Sum several pays_by_period buckets per employee (e.g. a midweek
    bonus run and the regular run in the same pay period)."""
    out: dict[str, dict] = {}
    for bucket in periods:
        for uid, p in bucket.items():
            if uid not in out:
                out[uid] = {**p, "by_category": {k: dict(v) for k, v in
                                                 p["by_category"].items()},
                            "payment_dates": list(p["payment_dates"])}
                continue
            o = out[uid]
            for f in ("gross", "net", "tax", "super", "hours", "pays"):
                o[f] += p[f]
            o["payment_dates"] += p["payment_dates"]
            o["hourly_rate"] = p["hourly_rate"] or o["hourly_rate"]
            o["annual_salary"] = p["annual_salary"] or o["annual_salary"]
            for name, c in p["by_category"].items():
                oc = o["by_category"].setdefault(name, {"hours": 0.0, "amount": 0.0})
                oc["hours"] += c["hours"]
                oc["amount"] += c["amount"]
    return out


def _r(x: float | None) -> float | None:
    return None if x is None else round(x, 2)


def _off(value: float, baseline: float | None, pct: float, floor: float) -> bool:
    if baseline is None:
        return False
    diff = abs(value - baseline)
    return diff > floor and (not baseline or diff / baseline > pct)


def _history(uid: str, past: list[dict[str, dict]], field: str) -> list[float]:
    return [p[uid][field] for p in past if uid in p]


# --- Pay run preparation ---


def prepare(
    rows: list[dict],
    deputy: dict[int, dict],
    myob_ts: dict[str, dict],
    past: list[dict[str, dict]],
    start: date,
    end: date,
) -> dict:
    """Checklist for one pay period. `past` holds previous periods' pays
    (pays_by_period values), newest first."""
    lo, hi = start.isoformat(), end.isoformat()
    linked = {r["deputy_employee_id"] for r in rows if r.get("deputy_employee_id")}
    employees, issues = [], []
    for row in rows:
        if row.get("termination_date") and row["termination_date"] < lo:
            continue
        uid, name = row["employee_uid"], row["name"]
        dep = deputy.get(row.get("deputy_employee_id") or -1)
        mts = myob_ts.get(uid)
        dep_hours = dep["hours"] if dep else 0.0
        myob_hours = mts["hours"] if mts else 0.0
        hours = myob_hours or dep_hours
        hist_hours = _history(uid, past, "hours")
        last = past[0].get(uid) if past else None
        avg = sum(hist_hours) / len(hist_hours) if hist_hours else None
        checks: list[str] = []
        if row.get("start_date") and lo <= row["start_date"] <= hi:
            checks.append("new starter this period - check tax/super setup")
        if row.get("termination_date") and lo <= row["termination_date"] <= hi:
            checks.append("terminates this period - final pay, check leave payout")
        if row["expects_timesheet"]:
            if not row.get("deputy_employee_id"):
                checks.append("not linked to a Deputy employee (set_pay_profile)")
            if not dep_hours and not myob_hours:
                checks.append(f"no timesheet this period ({row['pay_type']})")
        elif dep_hours:
            checks.append(
                f"{row['pay_type']} but has {dep_hours:.2f}h of Deputy timesheets"
                " - check whether overtime or leave needs paying")
        if dep:
            if dep["unapproved_ids"]:
                checks.append(f"{len(dep['unapproved_ids'])} Deputy timesheet(s)"
                              " awaiting approval")
            if dep["not_exported_ids"]:
                checks.append(f"{len(dep['not_exported_ids'])} approved Deputy "
                              "timesheet(s) not exported to MYOB")
            if dep["in_progress_ids"]:
                checks.append(f"{len(dep['in_progress_ids'])} Deputy shift(s) "
                              "still in progress")
        if dep and dep["exported_hours"] and abs(dep["exported_hours"] - myob_hours) > 0.1:
            checks.append(f"Deputy exported {dep['exported_hours']:.2f}h but the "
                          f"MYOB timesheet has {myob_hours:.2f}h")
        if row["expects_timesheet"] and hours:
            if last and _off(hours, last["hours"], 0.25, 2):
                checks.append(f"{hours:.2f}h vs {last['hours']:.2f}h last period")
            elif _off(hours, avg, 0.25, 2):
                checks.append(f"{hours:.2f}h vs usual {avg:.2f}h")
            if row.get("expected_hours") and _off(hours, row["expected_hours"], 0.25, 2):
                checks.append(f"{hours:.2f}h vs expected {row['expected_hours']}h")
        if last:
            for field, label in (("hourly_rate", "hourly rate"),
                                 ("annual_salary", "annual salary")):
                was, now = last.get(field), row.get(field)
                if was and now and abs(float(was) - float(now)) > 0.005:
                    checks.append(f"{label} changed: {was} -> {now}")
        elif past:
            checks.append("not paid last period")
        notes = notes_due(row, hi)
        employees.append({
            "employee_uid": uid,
            "name": name,
            "pay_type": row["pay_type"],
            "expects_timesheet": row["expects_timesheet"],
            "deputy_hours": _r(dep_hours) if dep else None,
            "deputy_leave_hours": _r(dep["leave_hours"]) if dep else None,
            "myob_timesheet_hours": _r(myob_hours) if mts else None,
            "myob_hours_by_category": mts["by_category"] if mts else {},
            "last_period_hours": _r(last["hours"]) if last else None,
            "last_period_gross": _r(last["gross"]) if last else None,
            "average_hours": _r(avg),
            "standing_notes": [n["note"] for n in row.get("standing_notes", [])],
            "pay_notes_due": notes,
            "checks": checks,
        })
        issues.extend(f"{name}: {c}" for c in checks)
        issues.extend(f"{name}: pay note - {n['note']} (id {n['id']})" for n in notes)
    for emp_id, dep in deputy.items():
        if emp_id not in linked:
            issues.append(f"{dep['name'] or emp_id}: {dep['hours']:.2f}h of Deputy "
                          "timesheets but not linked to a MYOB employee")
    unapproved = sum(len(d["unapproved_ids"]) + len(d["in_progress_ids"])
                     for d in deputy.values())
    not_exported = sum(len(d["not_exported_ids"]) for d in deputy.values())
    return {
        "employees": employees,
        "issues": issues,
        "deputy": {"unapproved": unapproved, "approved_not_exported": not_exported},
    }


# --- Processed pay comparison ---


def compare(current: dict[str, dict], past: list[dict[str, dict]]) -> dict:
    """Compare one period's processed pays with the previous period and the
    average of `past` (newest first)."""
    prev = past[0] if past else {}
    rows, issues = [], []
    for uid, pay in sorted(current.items(), key=lambda kv: kv[1]["name"] or ""):
        grosses = _history(uid, past, "gross")
        avg = sum(grosses) / len(grosses) if grosses else None
        last = prev.get(uid)
        checks = []
        if past and not last:
            checks.append("not paid last period")
        if last and _off(pay["gross"], last["gross"], 0.2, 50):
            checks.append(f"gross ${pay['gross']:.2f} vs ${last['gross']:.2f} last period")
        elif _off(pay["gross"], avg, 0.2, 50):
            checks.append(f"gross ${pay['gross']:.2f} vs usual ${avg:.2f}")
        if last and _off(pay["hours"], last["hours"], 0.25, 2):
            checks.append(f"{pay['hours']:.2f}h vs {last['hours']:.2f}h last period")
        if pay["gross"] > 0 and not pay["super"]:
            checks.append("no super recorded")
        if pay["gross"] > 400 and not pay["tax"]:
            checks.append("no PAYG withheld")
        if pay["pays"] > 1:
            checks.append(f"{pay['pays']} pays recorded for this period")
        rows.append({
            "employee_uid": uid, "name": pay["name"],
            "hours": _r(pay["hours"]), "gross": _r(pay["gross"]),
            "tax": _r(pay["tax"]), "super": _r(pay["super"]), "net": _r(pay["net"]),
            "last_gross": _r(last["gross"]) if last else None,
            "average_gross": _r(avg),
            "by_category": pay["by_category"],
            "checks": checks,
        })
        issues.extend(f"{pay['name']}: {c}" for c in checks)
    for uid, pay in prev.items():
        if uid not in current:
            issues.append(f"{pay['name']}: paid last period but not this one")
    def total(p: dict[str, dict], field: str) -> float:
        return round(sum(x[field] for x in p.values()), 2)
    totals = {f: total(current, f) for f in ("gross", "tax", "super", "net", "hours")}
    return {
        "totals": totals,
        "last_period_totals": {f: total(prev, f) for f in totals} if prev else None,
        "employees": rows,
        "issues": issues,
    }
