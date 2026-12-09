import asyncio
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import mcp_server  # noqa: E402
import payroll  # noqa: E402
import store  # noqa: E402


def run(coro):
    return asyncio.run(coro)


def _details(uid, name, basis="Hourly", status="PartTime", **wage):
    return {
        "Employee": {"UID": uid, "Name": name, "DisplayID": f"EMP{uid}"},
        "EmploymentStatus": status,
        "StartDate": "2024-01-08T00:00:00",
        "TerminationDate": None,
        "Tax": {"TaxFileNumber": "123 456 789"},
        "Wage": {"PayBasis": basis, "PayFrequency": "Weekly",
                 "HoursInWeeklyPayPeriod": 38, **wage},
    }


@pytest.fixture
def db(monkeypatch):
    items: dict[tuple[str, str], dict] = {}

    def put(item):
        items[(item["pk"], item["sk"])] = dict(item)

    def get(pk, sk):
        return items.get((pk, sk))

    def query(pk, prefix, limit=50, descending=True):
        keys = sorted(k for k in items if k[0] == pk and k[1].startswith(prefix))
        return [items[k] for k in (reversed(keys) if descending else keys)][:limit]

    monkeypatch.setattr(store, "_put", put)
    monkeypatch.setattr(store, "_get", get)
    monkeypatch.setattr(store, "_query", query)
    monkeypatch.setattr(store, "_delete", lambda pk, sk: items.pop((pk, sk), None))
    return items


class FakeMyob:
    def __init__(self, details):
        self.details = details

    async def payroll_details(self):
        return self.details

    async def company_files(self):
        return [{"Id": "cf1", "Name": "Tweed Coast Vet",
                 "Uri": "https://api.myob.com/accountright/cf1"}]


class FakeDeputy:
    def __init__(self, employees):
        self.employees = employees

    async def list_employees(self, active_only=True):
        return self.employees


@pytest.fixture
def env(db, monkeypatch):
    details = [
        _details("a", "Cahill, Helen", HourlyRate=32.5),
        _details("b", "Sam Lee", basis="Salary", status="FullTime",
                 AnnualSalary=78000),
        _details("c", "Jo Brown", status="Casual", HourlyRate=30),
    ]
    deputy_emps = [
        {"Id": 20, "DisplayName": "Helen Cahill"},
        {"Id": 21, "DisplayName": "Joanne Brown"},
    ]
    monkeypatch.setattr(mcp_server, "_user", lambda: {"user_id": "u1"})
    monkeypatch.setattr(mcp_server, "_myob", lambda: FakeMyob(details))
    monkeypatch.setattr(mcp_server, "_client", lambda: FakeDeputy(deputy_emps))
    return details


def test_name_matching_handles_last_first_and_ambiguity():
    deputy = [{"Id": 1, "DisplayName": "Helen Cahill"},
              {"Id": 2, "DisplayName": "Ann Marie Smith"},
              {"Id": 3, "DisplayName": "Tom Ng"},
              {"Id": 4, "DisplayName": "Tom Ng"}]
    got = payroll.match_deputy_ids(
        {"a": "Cahill, Helen", "b": "Ann Smith", "c": "Tom Ng", "d": "Cher"},
        deputy,
    )
    assert got == {"a": 1, "b": 2}


def test_list_payroll_employees_derives_pay_type_and_hides_tfn(env):
    out = run(mcp_server.list_payroll_employees())
    by_name = {e["name"]: e for e in out["employees"]}
    assert by_name["Cahill, Helen"]["pay_type"] == "hourly"
    assert by_name["Cahill, Helen"]["deputy_employee_id"] == 20
    assert by_name["Sam Lee"]["pay_type"] == "salaried"
    assert by_name["Sam Lee"]["expects_timesheet"] is False
    assert by_name["Jo Brown"]["pay_type"] == "casual"
    assert out["unlinked_to_deputy"] == ["Jo Brown"]
    assert "123 456 789" not in repr(out)


def test_set_pay_profile_links_deputy_and_overrides(env):
    row = run(mcp_server.set_pay_profile(
        "Jo Brown", deputy_employee_id=21, expected_hours=12.5))
    assert row["deputy_employee_id"] == 21 and row["deputy_link"] == "profile"
    assert row["expected_hours"] == 12.5
    row = run(mcp_server.set_pay_profile("Sam", expects_timesheet=True))
    assert row["pay_type"] == "salaried" and row["expects_timesheet"] is True
    out = run(mcp_server.list_payroll_employees())
    assert out["unlinked_to_deputy"] == ["Sam Lee"]
    with pytest.raises(ValueError):
        run(mcp_server.set_pay_profile("Sam", pay_type="contractor"))


def test_pay_notes_lifecycle(env):
    standing = run(mcp_server.add_pay_note(
        "EMPb", "salaried, no timesheets", one_off=False))
    assert standing["kind"] == "standing_notes"
    bonus = run(mcp_server.add_pay_note(
        "Sam Lee", "add $200 bonus", pay_period_end="2026-12-13"))
    row = run(mcp_server.get_pay_profile("Sam Lee"))
    assert [n["note"] for n in row["standing_notes"]] == ["salaried, no timesheets"]
    assert [n["note"] for n in row["open_pay_notes"]] == ["add $200 bonus"]
    assert payroll.notes_due(row, "2026-12-06") == []
    assert len(payroll.notes_due(row, "2026-12-20")) == 1
    run(mcp_server.resolve_pay_note("Sam Lee", bonus["saved"]["id"]))
    assert run(mcp_server.get_pay_profile("Sam Lee"))["open_pay_notes"] == []


def test_resolve_errors(env):
    with pytest.raises(ValueError, match="No MYOB employee"):
        run(mcp_server.get_pay_profile("Nobody"))
    rows = [{"name": "Sam Lee", "employee_uid": "x"},
            {"name": "Sam Lee-Wong", "employee_uid": "y"}]
    with pytest.raises(ValueError, match="several"):
        payroll.resolve(rows, "Sam")


def test_select_company_file_stores_encoded_sign_in(env, db):
    out = run(mcp_server.select_myob_company_file("cf1", "Administrator", ""))
    assert out["company_file_name"] == "Tweed Coast Vet"
    conn = store.get_myob_connection("u1")
    assert conn["cf_token"] == "QWRtaW5pc3RyYXRvcjo="
    assert conn["company_file_uri"].endswith("/cf1")


def test_connect_myob_requires_api_key(env, monkeypatch):
    import config
    import myob
    monkeypatch.setattr(config, "myob_credentials",
                        lambda: {"client_id": "", "client_secret": ""})
    with pytest.raises(myob.MyobError, match="not configured"):
        run(mcp_server.connect_myob())
    monkeypatch.setattr(config, "myob_credentials",
                        lambda: {"client_id": "key", "client_secret": "s"})
    out = run(mcp_server.connect_myob())
    assert out["login_url"].startswith("https://secure.myob.com/")
    assert "client_id=key" in out["login_url"]


def test_name_matching_accents_and_shared_names():
    deputy = [{"Id": 1, "DisplayName": "Ana Lí"},
              {"Id": 2, "DisplayName": "Sean O'Brien"},
              {"Id": 3, "DisplayName": "Kim Park"}]
    got = payroll.match_deputy_ids(
        {"a": "Lê, Ana", "b": "O'Brien, Seán", "c": "Kim Park",
         "d": "Park, Kim"},
        deputy,
    )
    assert got == {"b": 2}
    assert payroll.name_tokens("Zoë  Lê") == {"zoe", "le"}


def test_select_login_company_file_when_list_is_empty(env, db, monkeypatch):
    class NoList(FakeMyob):
        conn = {"company_file_id": "biz9", "access_token": "t"}

        async def company_files(self):
            return []

    monkeypatch.setattr(mcp_server, "_myob", lambda: NoList(env))
    out = run(mcp_server.select_myob_company_file("biz9"))
    assert out["company_file_uri"].endswith("/biz9")
    import myob
    with pytest.raises(myob.MyobError, match="not found"):
        run(mcp_server.select_myob_company_file("other"))


def test_name_tokens_keep_non_latin_vowel_signs():
    assert payroll.name_tokens("राम कुमार") != payroll.name_tokens("रीमा कुमार")
    assert payroll.name_tokens("Smith, John-Paul") == {"smith", "john", "paul"}
