import hashlib
import json
import time
import uuid
from decimal import Decimal
from typing import Any

import boto3
from boto3.dynamodb.conditions import Attr, Key

import config

_table = None


def _t():
    global _table
    if _table is None:
        _table = boto3.resource(
            "dynamodb", region_name=config.AWS_REGION
        ).Table(config.TABLE_NAME)
    return _table


def _put(item: dict) -> None:
    item.setdefault("ttl", int(time.time()) + 60 * 60 * 24 * 365)
    _t().put_item(Item=item)


def _get(pk: str, sk: str) -> dict | None:
    return _t().get_item(
        Key={"pk": pk, "sk": sk}, ConsistentRead=True
    ).get("Item")


def _delete(pk: str, sk: str) -> None:
    _t().delete_item(Key={"pk": pk, "sk": sk})


_INTERNAL_KEYS = {"pk", "sk", "ttl"}


def _plain(value: Any) -> Any:
    """Convert DynamoDB Decimals to int/float, recursively."""
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, list):
        return [_plain(v) for v in value]
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    return value


def _public(item: dict) -> dict:
    """Strip storage keys and normalise numbers for tool output."""
    return {k: _plain(v) for k, v in item.items() if k not in _INTERNAL_KEYS}


def _query(pk: str, sk_prefix: str, limit: int = 50, descending: bool = True):
    return _t().query(
        KeyConditionExpression=Key("pk").eq(pk) & Key("sk").begins_with(sk_prefix),
        Limit=limit,
        ScanIndexForward=not descending,
        ConsistentRead=True,
    ).get("Items", [])


# --- Users (Deputy tokens + install info) ---


def put_user(user_id: str, data: dict) -> None:
    _put({"pk": f"USER#{user_id}", "sk": "PROFILE", "user_id": user_id, **data})


def get_user(user_id: str) -> dict | None:
    return _get(f"USER#{user_id}", "PROFILE")


def update_user_tokens(
    user_id: str, access_token: str, refresh_token: str, expires_at: int
) -> None:
    _t().update_item(
        Key={"pk": f"USER#{user_id}", "sk": "PROFILE"},
        UpdateExpression=(
            "SET deputy_access_token = :a, deputy_refresh_token = :r,"
            " deputy_expires_at = :e"
        ),
        ExpressionAttributeValues={
            ":a": access_token,
            ":r": refresh_token,
            ":e": expires_at,
        },
    )


# --- Employee profiles (augmentation layer) ---


def get_employee_profile(user_id: str, employee_id: int) -> dict:
    item = _get(f"USER#{user_id}", f"EMP#{employee_id}")
    if item:
        return _public(item)
    return {
        "employee_id": employee_id,
        "notes": [],
        "flags": [],
        "watch": False,
    }


def get_employee_profiles(user_id: str, employee_ids: list[int]) -> dict[int, dict]:
    if not employee_ids:
        return {}
    keys = [
        {"pk": f"USER#{user_id}", "sk": f"EMP#{eid}"} for eid in employee_ids
    ]
    out = {}
    # BatchGetItem accepts at most 100 keys per request.
    for i in range(0, len(keys), 100):
        resp = _t().meta.client.batch_get_item(
            RequestItems={
                config.TABLE_NAME: {
                    "Keys": keys[i:i + 100], "ConsistentRead": True
                }
            }
        )
        for item in resp.get("Responses", {}).get(config.TABLE_NAME, []):
            out[int(item["employee_id"])] = _public(item)
    return out


def save_employee_note(user_id: str, employee_id: int, note: str) -> dict:
    profile = get_employee_profile(user_id, employee_id)
    notes = profile.get("notes", [])
    notes.append({"note": note, "at": int(time.time())})
    _put(
        {
            "pk": f"USER#{user_id}",
            "sk": f"EMP#{employee_id}",
            "employee_id": employee_id,
            "notes": notes,
            "flags": profile.get("flags", []),
            "watch": profile.get("watch", False),
            "employee_name": profile.get("employee_name"),
        }
    )
    profile["notes"] = notes
    return profile


def set_employee_flag(
    user_id: str,
    employee_id: int,
    reason: str,
    flag_type: str = "watch",
    employee_name: str | None = None,
) -> dict:
    profile = get_employee_profile(user_id, employee_id)
    flags = profile.get("flags", [])
    flags.append(
        {"type": flag_type, "reason": reason, "at": int(time.time())}
    )
    _put(
        {
            "pk": f"USER#{user_id}",
            "sk": f"EMP#{employee_id}",
            "employee_id": employee_id,
            "notes": profile.get("notes", []),
            "flags": flags,
            "watch": True,
            "employee_name": employee_name or profile.get("employee_name"),
        }
    )
    profile["flags"] = flags
    profile["watch"] = True
    return profile


def clear_employee_flags(user_id: str, employee_id: int) -> dict:
    profile = get_employee_profile(user_id, employee_id)
    _put(
        {
            "pk": f"USER#{user_id}",
            "sk": f"EMP#{employee_id}",
            "employee_id": employee_id,
            "notes": profile.get("notes", []),
            "flags": [],
            "watch": False,
            "employee_name": profile.get("employee_name"),
        }
    )
    profile["flags"] = []
    profile["watch"] = False
    return profile


# --- Approval history ---


def record_approval_event(
    user_id: str,
    employee_id: int,
    timesheet_id: int,
    action: str,
    timesheet: dict | None = None,
    extra: dict | None = None,
) -> None:
    ts = timesheet or {}
    _put(
        {
            "pk": f"USER#{user_id}",
            "sk": (
                f"HIST#{employee_id}#{int(time.time())}#{timesheet_id}"
                f"#{uuid.uuid4().hex[:8]}"
            ),
            "employee_id": employee_id,
            "timesheet_id": timesheet_id,
            "action": action,
            "at": int(time.time()),
            "date": ts.get("Date"),
            "start_time": ts.get("StartTime"),
            "end_time": ts.get("EndTime"),
            "total_time": ts.get("TotalTime"),
            "cost": ts.get("Cost"),
            "employee_name": (
                (ts.get("_DPMetaData") or {}).get("EmployeeInfo") or {}
            ).get("DisplayName"),
            **(extra or {}),
        }
    )


def get_approval_history(
    user_id: str, employee_id: int | None = None, limit: int = 50
) -> list[dict]:
    prefix = f"HIST#{employee_id}#" if employee_id is not None else "HIST#"
    return [_public(i) for i in _query(f"USER#{user_id}", prefix, limit=limit)]


# --- MYOB connection (tokens + selected company file) ---


def get_myob_connection(user_id: str) -> dict | None:
    item = _get(f"USER#{user_id}", "MYOB")
    return _public(item) if item else None


def update_myob_connection(user_id: str, data: dict) -> dict:
    conn = {**(get_myob_connection(user_id) or {}), **data}
    _put({"pk": f"USER#{user_id}", "sk": "MYOB", **conn})
    return conn


def delete_myob_connection(user_id: str) -> None:
    _delete(f"USER#{user_id}", "MYOB")


# --- Pay profiles (per MYOB employee: pay type, expectations, notes) ---


def get_pay_profiles(user_id: str) -> dict[str, dict]:
    items = _query(f"USER#{user_id}", "PAYPROFILE#", limit=1000, descending=False)
    return {i["employee_uid"]: _public(i) for i in items}


def get_pay_profile(user_id: str, employee_uid: str) -> dict:
    item = _get(f"USER#{user_id}", f"PAYPROFILE#{employee_uid}")
    if item:
        return _public(item)
    return {"employee_uid": employee_uid, "standing_notes": [], "pay_notes": []}


def put_pay_profile(user_id: str, profile: dict) -> dict:
    profile = {**profile, "updated_at": int(time.time())}
    _put(
        {
            "pk": f"USER#{user_id}",
            "sk": f"PAYPROFILE#{profile['employee_uid']}",
            **json.loads(json.dumps(profile), parse_float=Decimal),
            "ttl": int(time.time()) + 60 * 60 * 24 * 365 * 10,
        }
    )
    return profile


# --- Shortcuts and rules (no TTL; kept until the user deletes them) ---


class ShortcutStorage:
    """DynamoDB backend for shortcuts.Shortcuts. Items are stored as JSON
    so arbitrary step arguments (floats, nesting) round-trip unchanged."""

    @staticmethod
    def _sk(kind: str, key: str = "") -> str:
        return f"{kind.upper()}#{key}"

    def put(self, user_id: str, kind: str, key: str, item: dict) -> None:
        _t().put_item(
            Item={
                "pk": f"USER#{user_id}",
                "sk": self._sk(kind, key),
                "data": json.dumps(item),
            }
        )

    def get(self, user_id: str, kind: str, key: str) -> dict | None:
        item = _get(f"USER#{user_id}", self._sk(kind, key))
        return json.loads(item["data"]) if item else None

    def list(self, user_id: str, kind: str) -> list[dict]:
        items = _query(
            f"USER#{user_id}", self._sk(kind), limit=500, descending=False
        )
        return [json.loads(i["data"]) for i in items]

    def delete(self, user_id: str, kind: str, key: str) -> bool:
        resp = _t().delete_item(
            Key={"pk": f"USER#{user_id}", "sk": self._sk(kind, key)},
            ReturnValues="ALL_OLD",
        )
        return "Attributes" in resp


# --- Pay run settings and step tracking (JSON blobs) ---


def _get_json(user_id: str, sk: str) -> dict | None:
    item = _get(f"USER#{user_id}", sk)
    return json.loads(item["data"]) if item else None


def _put_json(user_id: str, sk: str, data: dict) -> dict:
    _put({"pk": f"USER#{user_id}", "sk": sk, "data": json.dumps(data)})
    return data


def get_pay_settings(user_id: str) -> dict | None:
    return _get_json(user_id, "PAYSETTINGS")


def put_pay_settings(user_id: str, settings: dict) -> dict:
    return _put_json(user_id, "PAYSETTINGS", settings)


def get_pay_run(user_id: str, period_end: str) -> dict:
    return _get_json(user_id, f"PAYRUN#{period_end}") or {
        "period_end": period_end, "steps": {}}


def put_pay_run(user_id: str, run: dict) -> dict:
    return _put_json(user_id, f"PAYRUN#{run['period_end']}", run)


def list_pay_runs(user_id: str, limit: int = 10) -> list[dict]:
    return [json.loads(i["data"])
            for i in _query(f"USER#{user_id}", "PAYRUN#", limit=limit)]


# --- OAuth flow state (short-lived) ---


def put_auth_session(session_id: str, data: dict) -> None:
    _put(
        {
            "pk": f"AUTH#{session_id}",
            "sk": "SESSION",
            **data,
            "ttl": int(time.time()) + config.AUTH_SESSION_TTL,
        }
    )


def pop_auth_session(session_id: str) -> dict | None:
    item = _get(f"AUTH#{session_id}", "SESSION")
    if item:
        _delete(f"AUTH#{session_id}", "SESSION")
    return item


def put_auth_code(code: str, data: dict) -> None:
    _put(
        {
            "pk": f"CODE#{code}",
            "sk": "CODE",
            **data,
            "ttl": int(time.time()) + config.AUTH_CODE_TTL,
        }
    )


def pop_auth_code(code: str) -> dict | None:
    item = _get(f"CODE#{code}", "CODE")
    if item:
        _delete(f"CODE#{code}", "CODE")
    return item


def put_refresh_token(token_hash: str, user_id: str) -> None:
    _put(
        {
            "pk": f"RTOK#{token_hash}",
            "sk": "TOK",
            "user_id": user_id,
            "ttl": int(time.time()) + config.REFRESH_TOKEN_TTL,
        }
    )


def get_refresh_token(token_hash: str) -> dict | None:
    return _get(f"RTOK#{token_hash}", "TOK")


def delete_refresh_token(token_hash: str) -> None:
    _delete(f"RTOK#{token_hash}", "TOK")


# --- Redirect URI registry (rejected / approved MCP client callbacks) ---

REJECTED_REDIRECT_TTL = 60 * 60 * 24 * 90


def _redirect_pk(uri: str) -> str:
    return f"REDIRECT#{hashlib.sha256(uri.encode()).hexdigest()[:32]}"


def is_redirect_approved(uri: str) -> bool:
    item = _get(_redirect_pk(uri), "ENTRY")
    return bool(item) and item.get("status") == "approved" and item.get("uri") == uri


def record_rejected_redirect(
    uri: str, source: str, client_id: str = "", client_name: str = ""
) -> None:
    now = int(time.time())
    try:
        _record_rejected_redirect(uri, source, client_id, client_name, now)
    except _t().meta.client.exceptions.ConditionalCheckFailedException:
        pass  # approved meanwhile; leave the approval untouched


def _record_rejected_redirect(
    uri: str, source: str, client_id: str, client_name: str, now: int
) -> None:
    _t().update_item(
        Key={"pk": _redirect_pk(uri), "sk": "ENTRY"},
        UpdateExpression=(
            "SET #uri = :uri, #status = if_not_exists(#status, :rejected),"
            " first_seen = if_not_exists(first_seen, :now), last_seen = :now,"
            " last_source = :source, last_client_id = :cid,"
            " last_client_name = :cname, #ttl = :ttl ADD hits :one"
        ),
        ExpressionAttributeNames={"#uri": "uri", "#status": "status", "#ttl": "ttl"},
        ExpressionAttributeValues={
            ":uri": uri,
            ":rejected": "rejected",
            ":now": now,
            ":source": source,
            ":cid": client_id[:200],
            ":cname": client_name[:200],
            ":ttl": now + REJECTED_REDIRECT_TTL,
            ":one": 1,
        },
        ConditionExpression="attribute_not_exists(#status) OR #status = :rejected",
    )


def set_redirect_status(uri: str, status: str, note: str = "") -> None:
    if status not in ("approved", "rejected"):
        raise ValueError("status must be 'approved' or 'rejected'")
    now = int(time.time())
    names = {"#uri": "uri", "#status": "status", "#ttl": "ttl", "#note": "note"}
    values = {":uri": uri, ":status": status, ":now": now, ":note": note}
    expr = "SET #uri = :uri, #status = :status, reviewed_at = :now, #note = :note"
    if status == "approved":
        expr += " REMOVE #ttl"
    else:
        expr += ", #ttl = :ttl"
        values[":ttl"] = now + REJECTED_REDIRECT_TTL
    _t().update_item(
        Key={"pk": _redirect_pk(uri), "sk": "ENTRY"},
        UpdateExpression=expr,
        ExpressionAttributeNames=names,
        ExpressionAttributeValues=values,
    )


def list_redirect_registry(status: str | None = None) -> list[dict]:
    filt = Attr("pk").begins_with("REDIRECT#") & Attr("sk").eq("ENTRY")
    if status:
        filt = filt & Attr("status").eq(status)
    items, kwargs = [], {"FilterExpression": filt}
    while True:
        resp = _t().scan(**kwargs)
        items.extend(resp.get("Items", []))
        if "LastEvaluatedKey" not in resp:
            break
        kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]
    return sorted(
        (_public(i) for i in items),
        key=lambda i: i.get("last_seen") or 0,
        reverse=True,
    )
