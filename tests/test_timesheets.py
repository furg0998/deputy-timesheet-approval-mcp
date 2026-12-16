import asyncio
import sys
from decimal import Decimal
from pathlib import Path

import pytest
from boto3.dynamodb.types import TypeSerializer

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import deputy  # noqa: E402
import mcp_server  # noqa: E402
import store  # noqa: E402


def _ts(id_, **kw):
    base = {
        "Id": id_,
        "Employee": 20,
        "Creator": 19,
        "Date": "2026-11-24T00:00:00+11:00",
        "StartTime": 1795469400,
        "EndTime": 1795500000,
        "TotalTime": 8.5,
        "Cost": 646,
        "Roster": 4096,
        "PayRuleApproved": True,
        "TimeApproved": True,
        "Exported": False,
        "Mealbreak": "2026-11-24T00:30:00+11:00",
        "Slots": [_slot("M")],
        "Created": "2026-11-26T09:22:18+11:00",
        "Modified": "2026-11-26T09:22:18+11:00",
        "_DPMetaData": {"EmployeeInfo": {"DisplayName": "Helen Cahill"}},
    }
    base.update(kw)
    return base


def _slot(kind, minutes=30):
    return {
        "blnEmptySlot": False,
        "strType": "B",
        "intStart": 0,
        "intEnd": minutes * 60,
        "mixedActivity": {"strBreakType": kind},
    }


def test_breaks_from_slots_and_mealbreak_fallback():
    assert mcp_server._breaks(_ts(1, Slots=[_slot("R")])) == [
        {"type": "rest", "minutes": 30}
    ]
    assert mcp_server._breaks(_ts(1, Slots=[])) == [
        {"type": "meal", "minutes": 30}
    ]


def test_clean_timesheet_has_no_anomalies():
    assert mcp_server._timesheet_anomalies(_ts(1)) == []


def test_timesheet_anomalies():
    a = mcp_server._timesheet_anomalies(
        _ts(
            2972,
            TotalTime=11,
            Cost=0,
            PayRuleApproved=False,
            Creator=20,
            Roster=None,
            Mealbreak="2026-11-24T00:00:00+11:00",
            Slots=[_slot("R")],
        )
    )
    assert a == [
        "timesheet 2972 (2026-11-24): long shift: 11.0h",
        "timesheet 2972 (2026-11-24): 11.0h shift with no meal break "
        "(rest break only)",
        "timesheet 2972 (2026-11-24): $0 cost (pay rules not yet approved)",
        "timesheet 2972 (2026-11-24): created by the employee with no "
        "rostered shift",
    ]
    empty = mcp_server._timesheet_anomalies(
        _ts(3, TotalTime=0, EndTime=None, Slots=[])
    )
    assert "empty: no hours or missing start/end time" in empty[0]


def test_anomalies_run_without_history():
    out = mcp_server._anomalies(
        20, [_ts(1, Slots=[], Mealbreak=None)], {}, []
    )
    assert out == ["timesheet 1 (2026-11-24): 8.5h shift with no break recorded"]


def test_anomalies_compare_with_history():
    out = mcp_server._anomalies(
        20, [_ts(1, TotalTime=4)], {}, [{"total_time": 8}]
    )
    assert out == [
        "timesheet 1: 4.0h is >30% off this employee's usual 8.0h"
    ]


class FakeClient:
    def __init__(self, sheets):
        self.sheets = sheets
        self.calls = []

    async def query_timesheets(self, *args, **kw):
        self.calls.append(kw)
        return self.sheets

    async def query_employees(self, ids):
        self.calls.append({"employees": ids})
        return [{"Id": i, "DisplayName": "Helen Cahill"} for i in ids]

    async def get_timesheets(self, ids):
        return [t for t in self.sheets if t["Id"] in ids]


@pytest.fixture
def client(monkeypatch):
    fake = FakeClient(
        [
            _ts(1),
            _ts(2, Exported=True, Modified="2026-11-25T10:00:00+11:00"),
            _ts(3, _DPMetaData={"EmployeeInfo": {"DisplayName": "Kate K"}}),
        ]
    )
    monkeypatch.setattr(mcp_server, "_client", lambda: fake)
    return fake


def _list(**kw):
    return asyncio.run(
        mcp_server.list_timesheets("2026-11-23", "2026-11-29", **kw)
    )


def _ids(result):
    return [t["id"] for t in result["timesheets"]]


def test_list_filters(client):
    assert _ids(_list(employee_name="helen")) == [1, 2]
    assert _ids(_list(exported=False)) == [1, 3]
    assert _ids(_list(modified_since="2026-11-26")) == [1, 3]
    assert _ids(_list(modified_since="2026-11-25T09:00:00+11:00")) == [1, 2, 3]
    client.sheets.append(_ts(5, Modified=None, Created="2026-11-26T10:00:00+11:00"))
    assert _ids(_list(modified_since="2026-11-26")) == [1, 3, 5]
    client.sheets.pop()


def test_list_timesheets_discarded_filtering(monkeypatch):
    fake = FakeClient(
        [
            _ts(1, Discarded=None),
            _ts(2, Discarded=False),
            _ts(3, Discarded=True),
        ]
    )
    monkeypatch.setattr(mcp_server, "_client", lambda: fake)
    assert _ids(_list()) == [1, 2]
    assert _ids(_list(include_discarded=True)) == [1, 2, 3]


def test_get_approval_queue_discarded_filtering(monkeypatch):
    fake = FakeClient(
        [
            _ts(1, Employee=20, TimeApproved=False, Discarded=None),
            _ts(2, Employee=20, TimeApproved=False, Discarded=False),
            _ts(3, Employee=20, TimeApproved=False, Discarded=True),
        ]
    )
    monkeypatch.setattr(mcp_server, "_client", lambda: fake)
    monkeypatch.setattr(mcp_server, "_user", lambda: {"user_id": "u1"})
    monkeypatch.setattr(store, "get_employee_profiles", lambda uid, ids: {})
    monkeypatch.setattr(store, "get_approval_history", lambda uid, eid, limit=30: [])

    res = asyncio.run(mcp_server.get_approval_queue("2026-11-23", "2026-11-29"))
    assert res["employee_count"] == 1
    assert [t["id"] for t in res["queue"][0]["pending_timesheets"]] == [1, 2]
    assert res["queue"][0]["pending_count"] == 2
    assert res["truncated"] is False


def test_query_timesheets_discarded_client_side_filter():
    rows = [
        _ts(1, Discarded=None),
        _ts(2, Discarded=False),
        _ts(3, Discarded=True),
    ]
    requests = []

    class StubDeputy(deputy.DeputyClient):
        async def _request(self, method, path, json_body=None):
            requests.append((method, path, json_body))
            return rows

    dc = StubDeputy({"endpoint": "example.au.deputy.com"})

    active = asyncio.run(dc.query_timesheets(discarded=False))
    assert [t["Id"] for t in active] == [1, 2]
    search = requests[-1][2]["search"]
    assert all(pred["field"] != "Discarded" for pred in search.values())

    only_discarded = asyncio.run(dc.query_timesheets(discarded=True))
    assert [t["Id"] for t in only_discarded] == [3]
    search = requests[-1][2]["search"]
    assert any(
        pred == {"field": "Discarded", "data": 1, "type": "eq"}
        for pred in search.values()
    )

    all_rows = asyncio.run(dc.query_timesheets(discarded=None))
    assert [t["Id"] for t in all_rows] == [1, 2, 3]
    search = requests[-1][2]["search"]
    assert all(pred["field"] != "Discarded" for pred in search.values())


def test_name_filter_resolves_missing_names(client):
    client.sheets.append(_ts(4, Employee=21, _DPMetaData={}))
    assert _ids(_list(employee_name="helen")) == [1, 2, 4]
    assert client.calls[-1] == {"employees": [21]}


def test_list_limit_reports_truncation(client):
    result = _list(limit=2)
    assert result["count"] == 3
    assert result["truncated"] is True
    assert _ids(result) == [1, 2]


def test_get_timesheets_reports_missing(client):
    result = asyncio.run(mcp_server.get_timesheets([1, 3, 99, 1]))
    assert [t["id"] for t in result["timesheets"]] == [1, 3]
    assert result["not_found"] == [99]


class FakeTable:
    def __init__(self):
        self.items = []
        self._serializer = TypeSerializer()

    def put_item(self, Item):
        # boto3's TypeSerializer raises TypeError on any Python float
        self._serializer.serialize(Item)
        self.items.append(Item)


def test_record_approval_event_converts_floats_to_decimal(monkeypatch):
    table = FakeTable()
    monkeypatch.setattr(store, "_t", lambda: table)

    store.record_approval_event(
        "u1",
        20,
        3063,
        "approve",
        _ts(3063, TotalTime=8.5, Cost=245.67),
        extra={"nested": {"rate": 32.25, "flags": [True, 1.5]}},
    )
    assert len(table.items) == 1
    saved = table.items[0]
    assert saved["total_time"] == Decimal("8.5")
    assert saved["cost"] == Decimal("245.67")
    assert saved["nested"] == {"rate": Decimal("32.25"), "flags": [True, Decimal("1.5")]}

    public = store._public(saved)
    assert public["total_time"] == 8.5
    assert public["cost"] == 245.67


def test_approve_timesheet_records_float_hours_and_cost(monkeypatch):
    table = FakeTable()
    monkeypatch.setattr(store, "_t", lambda: table)
    monkeypatch.setattr(mcp_server, "_user", lambda: {"user_id": "u1"})

    ts = _ts(3063, TotalTime=7.75, Cost=310.5)

    class ApproveClient:
        async def get_timesheet(self, tid):
            return ts

        async def approve(self, tid, **kw):
            return {"success": True, "id": tid}

    monkeypatch.setattr(mcp_server, "_client", lambda: ApproveClient())
    res = asyncio.run(mcp_server.approve_timesheet(3063))
    assert res == {"result": {"success": True, "id": 3063}, "recorded": True}
    assert len(table.items) == 1
    assert table.items[0]["total_time"] == Decimal("7.75")
    assert table.items[0]["cost"] == Decimal("310.5")


def test_deputy_batch_builds_full_tsa_query():
    requests = []
    sheets = [
        _ts(3063, Date="2026-12-10T00:00:00+11:00"),
        _ts(3070, Date="2026-12-16T00:00:00+11:00"),
    ]

    class StubDeputy(deputy.DeputyClient):
        async def _request(self, method, path, json_body=None):
            requests.append((method, path, json_body))
            if path == "/api/v1/resource/Timesheet/QUERY":
                return sheets
            return {"success": True, "operationId": "op-1"}

    dc = StubDeputy({"endpoint": "example.au.deputy.com"})

    res = asyncio.run(dc.batch("approve", [3063, 3070], timesheets=sheets))
    assert res == {"success": True, "operationId": "op-1"}
    assert len(requests) == 1
    assert requests[0] == (
        "POST",
        "/api/tsa/v2/timesheets:batch-approve",
        {
            "query": {
                "timesheetIds": [3063, 3070],
                "includeAllTimesheets": False,
                "includeAllLocations": True,
                "includeAllEmployees": True,
                "approvalStatus": "ANY",
                "issueStatus": "ISSUES_INCLUDED",
                "dateFrom": "2026-12-10",
                "dateTo": "2026-12-16",
            }
        },
    )

    # Without pre-fetched timesheets, batch fetches them for dateFrom/dateTo.
    requests.clear()
    asyncio.run(dc.batch("approve", [3063, 3070]))
    assert [r[1] for r in requests] == [
        "/api/v1/resource/Timesheet/QUERY",
        "/api/tsa/v2/timesheets:batch-approve",
    ]
    assert requests[1][2]["query"]["dateFrom"] == "2026-12-10"
    assert requests[1][2]["query"]["dateTo"] == "2026-12-16"


def test_batch_approve_tool_fetches_once_and_records_floats(monkeypatch):
    table = FakeTable()
    monkeypatch.setattr(store, "_t", lambda: table)
    monkeypatch.setattr(mcp_server, "_user", lambda: {"user_id": "u1"})

    sheets = [
        _ts(3063, Employee=20, TotalTime=8.5, Cost=245.67, Date="2026-12-10T00:00:00+11:00"),
        _ts(3070, Employee=21, TotalTime=9, Cost=300.0, Date="2026-12-16T00:00:00+11:00"),
    ]
    batch_calls = []

    class BatchClient:
        async def get_timesheets(self, ids):
            return [t for t in sheets if t["Id"] in ids]

        async def batch(self, action, ids, timesheets=None):
            batch_calls.append((action, ids, timesheets))
            return {"success": True, "operationId": "op-2"}

    monkeypatch.setattr(mcp_server, "_client", lambda: BatchClient())
    res = asyncio.run(mcp_server.batch_approve([3063, 3070, 3063]))
    assert res == {"result": {"success": True, "operationId": "op-2"}, "recorded": 2}
    assert batch_calls == [("approve", [3063, 3070], sheets)]
    assert len(table.items) == 2
    assert table.items[0]["total_time"] == Decimal("8.5")
    assert table.items[1]["cost"] == Decimal("300.0")

    empty = asyncio.run(mcp_server.batch_approve([]))
    assert empty == {"result": {"success": True}, "recorded": 0}


def test_get_timesheets_chunks_over_500_and_batch_counts_recorded(monkeypatch):
    requests = []

    class ChunkedDeputy(deputy.DeputyClient):
        async def _request(self, method, path, json_body=None):
            requests.append(json_body)
            ids = json_body["search"]["s1"]["data"]
            return [_ts(i) for i in ids]

    dc = ChunkedDeputy({"endpoint": "example.au.deputy.com"})
    all_ids = list(range(1, 503))
    fetched = asyncio.run(dc.get_timesheets(all_ids))
    assert len(fetched) == 502
    assert [len(r["search"]["s1"]["data"]) for r in requests] == [500, 2]

    table = FakeTable()
    monkeypatch.setattr(store, "_t", lambda: table)
    monkeypatch.setattr(mcp_server, "_user", lambda: {"user_id": "u1"})

    class PartialClient:
        async def get_timesheets(self, ids):
            return [_ts(3063, Employee=20)]

        async def batch(self, action, ids, timesheets=None):
            return {"success": True}

    monkeypatch.setattr(mcp_server, "_client", lambda: PartialClient())
    res = asyncio.run(mcp_server.batch_approve([3063, 9999]))
    assert res["recorded"] == 1
    assert len(table.items) == 1
