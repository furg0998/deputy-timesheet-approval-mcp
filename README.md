# deputy-timesheet-approval-mcp

A remote MCP server for approving Deputy timesheets, hosted serverless on
AWS (Lambda + API Gateway HTTP API + DynamoDB). Users log in with their
Deputy account via OAuth; the server stores per-user Deputy tokens plus a
local augmentation layer (employee notes, watch flags, approval history)
so the agent learns which approvals look unusual over time.

## How it works

- **OAuth proxy** - the server implements the MCP OAuth 2.1 flow and brokers
  to Deputy's OAuth (`once.deputy.com`). MCP clients register dynamically,
  get bounced to Deputy to log in, and receive server-issued tokens (PKCE).
  Deputy access/refresh tokens are stored per-user in DynamoDB along with
  their install endpoint (`{install}.{geo}.deputy.com`), so any Deputy
  tenant works.
- **Approval tools** - wraps the Deputy TSA v2 endpoints plus the v1
  Resource API for querying timesheets.
- **Memory** - every approve/unapprove/discard action is recorded in
  DynamoDB per employee, alongside notes and flags you set via tools.
  `get_approval_queue` joins pending timesheets with this history and
  surfaces anomalies per timesheet (long shifts, missing meal breaks or
  rest-break-only shifts, empty sheets, $0 cost before pay approval,
  employee-created sheets with no roster, disputed sheets, flagged
  employees, and hours far off the employee's norm once history exists).

## Tools

> **Live payroll warning:** the server talks to a real Deputy account. The
> approve / unapprove / discard / reinstate / comment tools are
> *transactional* - they change live timesheets and pay. Do not call them to
> test or explore; ask the account owner first and only run them on a
> timesheet they name. Their tool descriptions start with `TRANSACTIONAL`
> and carry the MCP `destructiveHint` annotation so clients can prompt for
> confirmation. Everything else is read-only against Deputy (notes and flags
> only touch this server's DynamoDB table).

Dates are interpreted in the business's local time zone, set by the
`DEPUTY_TIMEZONE` Lambda environment variable (default `Australia/Sydney`).

| Tool | Purpose |
| --- | --- |
| `get_approval_queue` | Pending timesheets grouped by employee, with history/flags/anomalies |
| `list_timesheets` | Timesheet query by shift date, filterable by employee id/name, approval, export state, modified-since, and optionally including discarded; capped by `limit` with a `truncated` flag |
| `get_timesheets` | Summaries for up to 100 timesheet IDs in one Deputy call |
| `get_timesheet_detail` | Timesheet summary + anomalies + pay-range summary + required questions (`full=true` for the raw record) |
| `suggest_rounding` | Deputy's rounding suggestion |
| `approve_timesheet` | **Transactional.** Approve time + pay (optional overrides/question answers) |
| `approve_time_only` | **Transactional.** Approve time only |
| `batch_approve` | **Transactional.** Approve many at once |
| `unapprove_timesheet` / `unapprove_pay` | **Transactional.** Reverse approval |
| `discard_timesheet` / `reinstate_timesheet` | **Transactional.** Discard / restore |
| `add_timesheet_comment` | **Transactional.** Attach a comment |
| `save_employee_note` / `flag_employee` / `clear_employee_flags` | Augmentation layer |
| `get_employee_profile` / `get_approval_history` | Read the memory layer |
| `check_connection` | Verify Deputy auth + permissions |
| `save_shortcut` / `list_shortcuts` / `run_shortcut` / `delete_shortcut` | Per-user saved multi-step workflows |
| `save_rule` / `list_rules` / `delete_rule` | Per-user standing instructions for the AI |

### MYOB AccountRight payroll

MYOB is linked to the same account: `connect_myob` returns a
secure.myob.com login link, and `/myob/callback` stores the MYOB tokens
(and the company file picked during login) in DynamoDB. The MYOB API has
no endpoints for processing pay runs, STP lodgement, super or bank
payments, so those stay in MYOB; these tools only make GET calls to MYOB.

| Tool | Purpose |
| --- | --- |
| `connect_myob` / `myob_status` / `disconnect_myob` | Link, check or forget the MYOB connection |
| `list_myob_company_files` / `select_myob_company_file` | Pick the company file (optional file sign-in for files with their own password) |
| `list_payroll_employees` | MYOB payroll employees with pay basis, rate/salary, hours, linked Deputy id, notes |
| `get_pay_profile` / `set_pay_profile` | Per-employee pay type (salaried/hourly/casual), whether a timesheet is expected, usual hours/gross, Deputy link override |
| `add_pay_note` / `resolve_pay_note` | Standing notes, and one-off reminders for a pay run (e.g. "add $200 bonus") |

Pay type defaults from MYOB's `Wage.PayBasis` (Salary = salaried, no
timesheet expected) and `EmploymentStatus` (Casual). Deputy employees are
linked to MYOB employees by name (MYOB's "Last, First" is handled); set
`deputy_employee_id` with `set_pay_profile` when names differ. Tax file
numbers and bank details are never returned.

Weekly pay run (periods default to weekly ending Sunday; change with
`set_pay_run_settings`):

| Tool | When | What it does |
| --- | --- | --- |
| `prepare_pay_run` | Before processing in MYOB | Deputy sheets not approved/exported, hourly/casual staff with no timesheet, salaried staff with timesheets, Deputy exported vs MYOB timesheet hours, hours off last period/usual/expected, new starters, terminations, rate changes, one-off notes due |
| `compare_pay_runs` | After processing, before STP/super/bank | Processed pays (MYOB payroll advice) vs last period and the average: gross/hours swings, people missing or new, no super, no PAYG; totals for gross, PAYG, super and net (the bank payment) |
| `pay_run_status` / `update_pay_run_step` | Throughout | Deputy approved -> exported -> MYOB pay run (detected) -> STP -> super -> bank (ticked), with notes; flags earlier runs left unfinished |

Ask the assistant to save `prepare_pay_run` + `pay_run_status` with `save_shortcut` to run both in one call.

MYOB setup (once): apply for API access at developer.myob.com, then in
my.MYOB > Developer > Register App use the stack output `MyobRedirectUrl`
(`https://<api-id>.execute-api.ap-southeast-2.amazonaws.com/myob/callback`)
and add the key/secret as the `MYOB_CLIENT_ID` / `MYOB_CLIENT_SECRET` repo
secrets. Scopes default to `sme-company-file sme-contacts-employee
sme-payroll` (override with the `MYOB_SCOPE` env var).

### Shortcuts and rules

Each user can save **shortcuts**: a named list of steps that the AI replays
with one `run_shortcut` call. **Rules** are standing instructions (e.g.
"always flag shifts over 10h") that the AI is told to load with `list_rules`
at the start of a session. Both are stored per user in DynamoDB with no
expiry.

A step either calls a tool or transforms earlier results in-process:

| Step | What it does |
| --- | --- |
| `{"tool": ..., "args": {...}}` | Call one of this server's tools |
| `{"tool": ..., "foreach": ref, "args": {...}}` | Call the tool once per item (max 100), using `{{item.<path>}}` in args |
| `{"op": "filter", "input", "where", "sort_by", "descending", "limit"}` | Keep items matching all `where` conditions (`==`, `!=`, `>`, `>=`, `<`, `<=`, `in`, `not_in`, `contains`, `exists`) |
| `{"op": "pick", "input", "fields"}` | Keep or rename fields (`["a", "b.c"]` or `{"new": "path"}`) |
| `{"op": "join", "left", "right", "on", "as", "how", "many"}` | Attach the matching `right` item(s) to each `left` item under `as` (`how`: `left` or `inner`) |
| `{"op": "value", "value": ...}` | Build the final output from earlier results |

Any value can reference run-time parameters (`{{params.start}}`) and earlier
step outputs (`{{steps.queue.queue.*.employee_id}}`; path segments are keys,
list indexes or `*` to map over a list). A value that is exactly one
reference keeps its type.

Example `save_shortcut` call that flags employees with many pending sheets:

```json
{
  "name": "flag-busy-employees",
  "description": "Flag employees with more than N pending timesheets",
  "params": {"start": "first day of the pay period, YYYY-MM-DD", "min": "pending count"},
  "defaults": {"min": 5},
  "steps": [
    {"id": "queue", "tool": "get_approval_queue", "args": {"date_from": "{{params.start}}"}},
    {"id": "busy", "op": "filter", "input": "{{steps.queue.queue}}",
     "where": [{"field": "pending_count", "op": ">", "value": "{{params.min}}"}]},
    {"id": "flags", "tool": "flag_employee", "foreach": "{{steps.busy}}",
     "args": {"employee_id": "{{item.employee_id}}", "reason": "{{item.pending_count}} pending sheets"}},
    {"op": "pick", "input": "{{steps.busy}}", "fields": ["employee_name", "pending_count"]}
  ]
}
```

If a shortcut contains a transactional tool, `run_shortcut` returns
`requires_confirm` without running anything until it is called with
`confirm=true`.

The feature lives in `src/shortcuts.py` and has no Deputy or AWS dependency.
Another FastMCP server can reuse it by passing its own storage backend and a
function that returns the current user id:

```python
shortcuts.Shortcuts(mcp, store.ShortcutStorage(), lambda: current_user_id()).register()
```

Tests: `pip install pytest && pytest tests`.

## Deploy

### One-time AWS setup (run locally after `aws login`)

```bash
./scripts/create-deploy-bucket.sh          # creates s3 artifact bucket
ARTIFACT_BUCKET=<bucket> ./scripts/setup-github-oidc.sh
```

The OIDC script auto-detects GitHub's *immutable OIDC subject* setting via
`gh api` (sub becomes `repo:owner@ID/name@ID:...`). If `gh` isn't
available and your repo has it enabled, pass the prefix manually:
`GITHUB_SUB_PREFIX=repo:owner@ID/name@ID`.

Then in GitHub repo settings:

- Variables: `AWS_DEPLOY_ROLE_ARN`, `AWS_REGION`, `ARTIFACT_BUCKET`
- Secrets: `DEPUTY_CLIENT_ID`, `DEPUTY_CLIENT_SECRET`, and optionally
  `MYOB_CLIENT_ID`, `MYOB_CLIENT_SECRET` (MYOB tools report "not
  configured" until these are set)

Also set your Deputy OAuth client's redirect URI to
`https://<api-id>.execute-api.ap-southeast-2.amazonaws.com/oauth/callback`
(you'll know the exact URL after the first deploy; until then the OAuth
login will fail at the callback step).

Every push to `main` then builds the zip, uploads it, and runs
`aws cloudformation deploy`.

### Manual deploy

```bash
DEPUTY_CLIENT_ID=.. DEPUTY_CLIENT_SECRET=.. ARTIFACT_BUCKET=.. \
  ./scripts/deploy-local.sh
```

## Local dev

```bash
pip install -r requirements.txt
TABLE_NAME=deputy-mcp DEPUTY_CLIENT_ID=.. DEPUTY_CLIENT_SECRET=.. \
  ISSUER_URL=http://localhost:8000 python src/app.py
```

Requires AWS creds (DynamoDB + secrets fall back to env vars for Deputy
credentials). MCP endpoint at `http://localhost:8000/mcp`.

## Connecting a client

Point any MCP client that supports remote servers + OAuth at
`https://<api-id>.execute-api.ap-southeast-2.amazonaws.com/mcp`. It will
discover auth via `/.well-known/oauth-protected-resource`, register
dynamically, and open a Deputy login.

### Allowed client redirect URIs

`/register` and `/authorize` only send auth codes to redirect URIs that are:

- a well-known AI client callback (`KNOWN_REDIRECT_URIS` in
  `src/redirects.py`: Claude.ai/Desktop, ChatGPT, VS Code/Copilot, Cursor),
- a loopback address on any port (`http://localhost`, `127.0.0.1`, `[::1]`),
  used by Claude Code and other CLI/desktop clients, or
- approved in the DynamoDB redirect registry.

Anything else gets a 400 and is recorded in the registry (with hit count,
client name and last seen time; rejected entries expire after 90 days).
Review and approve them with AWS credentials for the deployed account:

```bash
python scripts/redirect_registry.py list --status rejected
python scripts/redirect_registry.py approve 'https://example.com/callback' --note "Devin"
python scripts/redirect_registry.py revoke 'https://example.com/callback'
```

## Weekly approval flow

1. `get_approval_queue` (defaults to last 14 days) - the agent shows each
   employee's pending timesheets plus anomalies from history.
2. Review flagged employees (`get_timesheet_detail`,
   `get_employee_profile`); `flag_employee` / `save_employee_note` to
   remember anything odd.
3. `batch_approve` the clean timesheets; `approve_timesheet` or
   `discard_timesheet` for the rest.
