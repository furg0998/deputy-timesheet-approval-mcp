"""Allowlist for MCP client OAuth redirect URIs.

Codes are only sent to well-known AI client callbacks, loopback addresses
(native/CLI clients, RFC 8252) or URIs approved in the DynamoDB registry.
Anything else is rejected and recorded so it can be reviewed and approved
with scripts/redirect_registry.py.
"""

from urllib.parse import urlsplit

import store

KNOWN_REDIRECT_URIS = {
    # Claude.ai / Claude Desktop / Claude mobile custom connectors
    "https://claude.ai/api/mcp/auth_callback",
    "https://claude.com/api/mcp/auth_callback",
    # ChatGPT connectors
    "https://chatgpt.com/connector_platform_oauth_redirect",
    # VS Code / GitHub Copilot (web)
    "https://vscode.dev/redirect",
    "https://insiders.vscode.dev/redirect",
    # Cursor
    "cursor://anysphere.cursor-retrieval/oauth/user-mcp/callback",
}

_LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}
MAX_URI_LENGTH = 2048


def is_loopback(uri: str) -> bool:
    try:
        parts = urlsplit(uri)
        _ = parts.port
    except ValueError:
        return False
    return (
        parts.scheme == "http"
        and parts.hostname in _LOOPBACK_HOSTS
        and not parts.username
        and not parts.password
        and not parts.fragment
    )


def is_builtin_allowed(uri: str) -> bool:
    return uri in KNOWN_REDIRECT_URIS or is_loopback(uri)


def is_allowed(uri: str) -> bool:
    if not uri or len(uri) > MAX_URI_LENGTH:
        return False
    return is_builtin_allowed(uri) or store.is_redirect_approved(uri)


def check(uri: str, source: str, client_id: str = "", client_name: str = "") -> bool:
    """Return whether `uri` may receive auth codes; record it if not."""
    if is_allowed(uri):
        return True
    try:
        store.record_rejected_redirect(
            (uri or "")[:MAX_URI_LENGTH], source, client_id, client_name
        )
    except Exception as exc:
        print(f"failed to record rejected redirect_uri: {exc!r}")
    return False
