#!/usr/bin/env python3
"""Review and approve MCP client redirect URIs rejected by the server.

Usage (needs AWS credentials for the deployed account):
  python scripts/redirect_registry.py list [--status rejected|approved]
  python scripts/redirect_registry.py approve <uri> [--note "Devin"]
  python scripts/redirect_registry.py revoke <uri>

Uses TABLE_NAME (default deputy-mcp) and AWS_REGION (default ap-southeast-2).
"""

import argparse
import sys
import unicodedata
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import redirects  # noqa: E402
import store  # noqa: E402


def _safe(value) -> str:
    """Escape control characters so untrusted values can't forge output."""
    text = "" if value is None else str(value)
    return "".join(
        c.encode("unicode_escape").decode("ascii")
        if unicodedata.category(c).startswith("C") or c == "\\"
        else c
        for c in text
    )


def _when(ts) -> str:
    if not ts:
        return "-"
    return datetime.fromtimestamp(int(ts), timezone.utc).strftime("%Y-%m-%d %H:%M")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    ls = sub.add_parser("list", help="show recorded redirect URIs")
    ls.add_argument("--status", choices=["rejected", "approved"])
    ap = sub.add_parser("approve", help="allow a redirect URI")
    ap.add_argument("uri")
    ap.add_argument("--note", default="")
    rv = sub.add_parser("revoke", help="disallow a previously approved URI")
    rv.add_argument("uri")
    args = parser.parse_args()

    if args.cmd == "list":
        entries = store.list_redirect_registry(args.status)
        if not entries:
            print("No entries.")
        for e in entries:
            print(
                f"[{_safe(e.get('status'))}] {_safe(e.get('uri'))}\n"
                f"    hits={e.get('hits', 0)} first={_when(e.get('first_seen'))}"
                f" last={_when(e.get('last_seen'))}"
                f" via={_safe(e.get('last_source', '-'))}"
                f" client={_safe(e.get('last_client_name') or e.get('last_client_id') or '-')}"
                + (f" note={_safe(e['note'])}" if e.get("note") else "")
            )
        return 0

    if args.cmd == "approve":
        if redirects.is_builtin_allowed(args.uri):
            print("Already allowed by the built-in list.")
            return 0
        store.set_redirect_status(args.uri, "approved", args.note)
        print(f"Approved: {args.uri}")
        return 0

    store.set_redirect_status(args.uri, "rejected", "revoked")
    print(f"Revoked: {args.uri}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
