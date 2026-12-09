import asyncio
import sys
from datetime import date
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import mcp_server  # noqa: E402
import payroll  # noqa: E402
from test_payroll import _details, db  # noqa: E402,F401


def run(coro):
    return asyncio.run(coro)


def _sheet(id, emp, hours, approved=True, exported=True, **kw):
    return {"Id": id, "Employee": emp, "TotalTime": hours,
            "TimeApproved": approved, "Exported": exported,
            "Discarded": False, "IsInProgress": False, "IsLeave": False,
            "_DPMetaData": {"EmployeeInfo": {"DisplayName": f"Emp {emp}"}}, **kw}


def _myob_ts(uid, hours_by_day, category="Base Hourly", processed=False):
    return {"Employee": {"UID": uid},
            "Lines": [{"PayrollCategory": {"Name": category},
                       "Entries": [{"Date": f"{d}T00:00:00", "Hours": h,
                                    "Processed": processed}
                                   for d, h in hours_by_day.items()]}]}


def _advice(uid, name, end, gross, hours, super_=None, tax=None, rate=None):
    lines = [{"PayrollCategory": {"Name": "Base Hourly", "Type": "Wage"},
              "Hours": hours, "Amount": gross}]
    if super_ is not None:
        lines.append({"PayrollCategory": {"Name": "SG", "Type": "Superannuation"},
                      "Amount": super_})
    if tax is not None:
        lines.append({"PayrollCategory": {"Name": "PAYG", "Type": "Tax"},
                      "Amount": tax})
    return {"Employee": {"UID": uid, "Name": name},
            "PayPeriodEndDate": f"{end}T00:00:00",
            "PaymentDate": f"{end}T00:00:00",
            "GrossPay": gross, "NetPay": gross - (tax or 0),
            "HourlyRate": rate, "Lines": lines}


def test_period_maths():
    s = {"frequency": "weekly", "reference_period_end": "2024-01-07"}
    assert payroll.latest_period_end(s, date(2026, 12, 9)) == date(2026, 12, 6)
    assert payroll.latest_period_end(s, date(2026, 12, 6)) == date(2026, 12, 6)
    assert payroll.period_bounds(s, date(2026, 12, 6)) == (
        date(2026, 11, 30), date(2026, 12, 6))
    f = {"frequency": "fortnightly", "reference_period_end": "2026-11-29"}
    assert payroll.latest_period_end(f, date(2026, 12, 9)) == date(2026, 11, 29)
    assert payroll.period_bounds(f, date(2026, 12, 13))[0] == date(2026, 11, 30)


def test_deputy_summary_splits_states():
    out = payroll.deputy_summary([
        _sheet(1, 20, 8), _sheet(2, 20, 4, exported=False),
        _sheet(3, 20, 5, approved=False), _sheet(4, 20, 9, Discarded=True),
    ], lambda t: "Helen")[20]
    assert out["hours"] == 17
    assert out["exported_hours"] == 8
    assert out["not_exported_ids"] == [2]
    assert out["unapproved_ids"] == [3]


def test_myob_timesheet_summary_only_counts_period_days():
    out = payroll.myob_timesheet_summary(
        [_myob_ts("a", {"2026-11-29": 9, "2026-11-30": 7.5, "2026-12-06": 4})],
        date(2026, 11, 30), date(2026, 12, 6))
    assert out["a"]["hours"] == 11.5
    assert out["a"]["by_category"] == {"Base Hourly": 11.5}


def test_pays_by_period_sums_lines_and_runs():
    pays = payroll.pays_by_period([
        _advice("a", "Helen", "2026-11-29", 650, 20, super_=78, tax=60),
        _advice("a", "Helen", "2026-11-29", 100, 0, super_=12, tax=30),
    ])["2026-11-29"]["a"]
    assert (pays["gross"], pays["tax"], pays["super"], pays["hours"],
            pays["pays"]) == (750, 90, 90, 20, 2)


class FakeMyob:
    def __init__(self, details, timesheets, advice):
        self.details, self.ts, self.advice = details, timesheets, advice
        self.advice_range = None

    async def payroll_details(self):
        return self.details

    async def timesheets(self, start, end):
        return self.ts

    async def payroll_advice(self, start, end):
        self.advice_range = (start, end)
        return self.advice


class FakeDeputy:
    def __init__(self, sheets):
        self.sheets = sheets

    async def list_employees(self, active_only=True):
        return [{"Id": 20, "DisplayName": "Helen Cahill"},
                {"Id": 21, "DisplayName": "Jo Brown"},
                {"Id": 22, "DisplayName": "Sam Lee"}]

    async def query_timesheets(self, *a, **kw):
        return self.sheets


@pytest.fixture
def env(db, monkeypatch):
    details = [
        _details("a", "Cahill, Helen", HourlyRate=33),
        _details("b", "Sam Lee", basis="Salary", status="FullTime",
                 AnnualSalary=78000),
        _details("c", "Jo Brown", status="Casual", HourlyRate=30),
        {**_details("d", "New Person", HourlyRate=30),
         "StartDate": "2026-12-01T00:00:00"},
    ]
    sheets = [
        _sheet(1, 20, 30), _sheet(2, 20, 6, exported=False),
        _sheet(3, 22, 3), _sheet(4, 99, 5, approved=False),
    ]
    myob_ts = [_myob_ts("a", {"2026-12-01": 25})]
    advice = [
        _advice("a", "Cahill, Helen", "2026-11-29", 640, 18, 77, 50, rate=32),
        _advice("c", "Jo Brown", "2026-11-29", 300, 10, 36, 0, rate=30),
        _advice("a", "Cahill, Helen", "2026-11-22", 640, 20, 77, 50, rate=32),
    ]
    fake = FakeMyob(details, myob_ts, advice)
    monkeypatch.setattr(mcp_server, "_user", lambda: {"user_id": "u1"})
    monkeypatch.setattr(mcp_server, "_myob", lambda: fake)
    monkeypatch.setattr(mcp_server, "_client", lambda: FakeDeputy(sheets))
    monkeypatch.setattr(mcp_server, "_today", lambda: date(2026, 12, 8))
    return fake


def test_prepare_pay_run_flags(env):
    run(mcp_server.add_pay_note("Jo", "pay $50 tool allowance"))
    out = run(mcp_server.prepare_pay_run())
    assert out["period"] == {"start": "2026-11-30", "end": "2026-12-06",
                             "frequency": "weekly"}
    assert out["already_processed_in_myob"] is False
    issues = "\n".join(out["issues"])
    assert "Cahill, Helen: 1 approved Deputy timesheet(s) not exported" in issues
    assert "Cahill, Helen: Deputy exported 30.00h but the MYOB timesheet has 25.00h" in issues
    assert "Cahill, Helen: hourly rate changed: 32 -> 33" in issues
    assert "Cahill, Helen: 25.00h vs 18.00h last period" in issues
    assert "Sam Lee: salaried but has 3.00h of Deputy timesheets" in issues
    assert "Jo Brown: no timesheet this period (casual)" in issues
    assert "Jo Brown: pay note - pay $50 tool allowance" in issues
    assert "New Person: new starter this period" in issues
    assert "Emp 99: 5.00h of Deputy timesheets but not linked" in issues
    assert out["deputy"] == {"unapproved": 1, "approved_not_exported": 1}
    steps = {s["step"]: s for s in out["steps"]}
    assert steps["deputy_approved"]["done"] is False
    assert steps["myob_pay_run"] == {**steps["myob_pay_run"], "done": False,
                                    "source": "detected"}


def test_compare_pay_runs_uses_latest_processed_period(env):
    out = run(mcp_server.compare_pay_runs())
    assert out["period"] == {"start": "2026-11-23", "end": "2026-11-29"}
    assert out["totals"]["gross"] == 940
    assert out["totals"]["net"] == 890
    assert out["last_period_totals"]["gross"] == 640
    issues = "\n".join(out["issues"])
    assert "Jo Brown: not paid last period" in issues
    assert "Cahill, Helen" not in issues
    assert env.advice_range[1] == date(2026, 12, 27)


def test_compare_flags_missing_super_and_people(env):
    env.advice = [
        _advice("a", "Cahill, Helen", "2026-11-29", 900, 28, 0, 120),
        _advice("a", "Cahill, Helen", "2026-11-22", 640, 20, 77, 50),
        _advice("c", "Jo Brown", "2026-11-22", 300, 10, 36, 0),
    ]
    issues = "\n".join(run(mcp_server.compare_pay_runs())["issues"])
    assert "Cahill, Helen: gross $900.00 vs $640.00 last period" in issues
    assert "Cahill, Helen: no super recorded" in issues
    assert "Jo Brown: paid last period but not this one" in issues


def test_pay_run_status_and_ticking(env):
    run(mcp_server.update_pay_run_step("stp_lodged", note="lodged 9am",
                                       period_end="2026-11-29"))
    out = run(mcp_server.pay_run_status())
    assert out["next_step"] == "Deputy timesheets approved"
    assert out["earlier_runs_with_open_steps"][0]["period_end"] == "2026-11-29"
    run(mcp_server.update_pay_run_step("deputy_approved"))
    run(mcp_server.update_pay_run_step("deputy_exported"))
    out = run(mcp_server.pay_run_status())
    steps = {s["step"]: s for s in out["steps"]}
    assert steps["deputy_approved"]["source"] == "ticked"
    assert out["next_step"] == "Pay run processed in MYOB"
    with pytest.raises(ValueError):
        run(mcp_server.update_pay_run_step("coffee"))


def test_settings_change_period(env):
    out = run(mcp_server.set_pay_run_settings("fortnightly", "2026-11-29"))
    assert out["current_period"] == {"start": "2026-11-16", "end": "2026-11-29"}


def test_time_only_approval_is_still_unapproved():
    out = payroll.deputy_summary(
        [_sheet(1, 20, 8, exported=False, PayRuleApproved=False)],
        lambda t: "Helen")[20]
    assert out["unapproved_ids"] == [1]


def test_compare_sums_midweek_bonus_into_the_period(env):
    env.advice = [
        _advice("a", "Cahill, Helen", "2026-11-29", 640, 20, 77, 50),
        _advice("a", "Cahill, Helen", "2026-11-26", 200, 0, 24, 60),
        _advice("a", "Cahill, Helen", "2026-11-22", 640, 20, 77, 50),
    ]
    out = run(mcp_server.compare_pay_runs())
    assert out["totals"]["gross"] == 840
    assert out["totals"]["super"] == 101
    assert out["compared_periods"] == 1


def test_earlier_bonus_runs_join_their_period(env):
    env.advice = [
        _advice("a", "Cahill, Helen", "2026-11-29", 640, 20, 77, 50),
        _advice("a", "Cahill, Helen", "2026-11-22", 640, 20, 77, 50),
        _advice("a", "Cahill, Helen", "2026-11-19", 200, 0, 24, 60),
    ]
    out = run(mcp_server.compare_pay_runs())
    assert out["compared_periods"] == 1
    assert out["last_period_totals"]["gross"] == 840


def test_compare_snaps_unaligned_bonus_to_its_period(env):
    env.advice = [
        _advice("a", "Cahill, Helen", "2026-12-03", 200, 0, 24, 60),
        _advice("a", "Cahill, Helen", "2026-11-29", 640, 20, 77, 50),
    ]
    out = run(mcp_server.compare_pay_runs())
    assert out["period"] == {"start": "2026-11-30", "end": "2026-12-06"}
    assert out["totals"]["gross"] == 200
    assert out["last_period_totals"]["gross"] == 640


def test_latest_pay_sets_rate_regardless_of_list_order():
    pays = payroll.pays_by_period([
        {**_advice("a", "H", "2026-11-29", 640, 20, rate=33),
         "PaymentDate": "2026-11-30T00:00:00"},
        {**_advice("a", "H", "2026-11-29", 200, 0, rate=32),
         "PaymentDate": "2026-11-26T00:00:00"},
    ])
    assert pays["2026-11-29"]["a"]["hourly_rate"] == 33
