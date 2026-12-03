# Security, Data Mode & Permissions

> Deep reference for the Wizard w2 security architecture, data modes, permission profiles,
> redaction, and credential storage.
> Concise rules live in [`backend/CLAUDE.md`](../backend/CLAUDE.md).

---

## Data Mode — `core/data_mode.py`

**This is the mechanism behind the local-first promise.** Before it, "your
data stays local" was a property of how somebody happened to configure their
`.env`.

`local-only` / `cloud-only` / `hybrid`, one setting for the whole server: seeded
from `settings.data_mode`, and a switch is saved to `DATA_MODE` and applied to
every live session.

**Enforcement lives in `LLMProvider.resolve`** — the one function all nine LLM
call sites already pass through. A violation raises `DataModeViolation`.

### Three Axes

- **Mode**: which providers a role may resolve to (`local-only` refuses cloud).
- **Policy** (`DataPolicy`): how much of the data a cloud-bound prompt carries.
- **Tools**: `web_search` is *unavailable* under `local-only`. `SEARCH:`
  directive is dropped with a warning. `disabled_tools()` feeds the UI.

Switching mode **never moves a role** to another provider or model. Roles the new
mode forbids are reported (`blocked_roles`) and their calls refused until the user
picks a model; `local-only` with no local provider at all is refused.

Embeddings are a role like any other — but a forbidden encoder **degrades to
the hashing fallback** instead of raising.

---

## Redaction — `should_redact` + `prompts.py`

`generate_system_context(..., redact=True)` keeps shape, column names, dtypes,
null rates and semantic types, and drops every real value. It adds a line
telling the model values were withheld.

**Decided per prompt, from the provider that prompt is going to**, not once per
turn. Under `hybrid` with a cloud manager and a local worker, the planner is
redacted and the code generator is not.

Execution output is filtered at each model boundary when that prompt's role is
cloud-bound under `schema_only` (`core/execution_output.py`). The output is
compared with the loaded data rather than judged by its layout:

- a line holding two cells of one data row, one of them unique, is dropped;
- five or more unique cells of one column (a column dump) are dropped;
- values of identifier, contact, person-name and free-text columns are masked
  as `<redacted>`, as are email addresses;
- an error keeps its type, line number and any column or code name it mentions,
  not its message.

A **lookup table** is exempt from the row rule, so a summary grouped by it keeps
its labels. All of these must hold: at most 30 rows and 6 columns; a unique
`<thing>_id` (or `_code`, `_key`) beside a text column that names the thing
(`<thing>`, `<thing>_name`, `_label`, `_title`, `_type`); no numeric or date
column besides the key; another table repeating the key at least ten times per
row on average; and nothing about people (no personal or person-name column, no
customer, patient, case, account and similar names). Such a table is treated as
reference data: its labels reach the model.

In the **answer prompt** a masked value is a numbered placeholder
(`<value_1>`). The model writes the placeholder and Wizard puts the value back
on this machine, so the person reading sees it and the provider does not. The
same number means the same value, which is all it tells the provider.

The filter also covers the code shown to reviewers and the answer model,
stored examples, working memory, earlier replies (including ones whose dataset
has since been removed) and what a workflow step hands to a subagent. **What you
type is sent as you typed it**, now and as conversation history.

Computed summaries, grouped totals and category labels reach the model so it can
answer. Local model calls and sessions with `schema_only` off get the original
output, and the UI always shows it in full.

This is best effort, not anonymisation. Values the code transformed, encoded or
derived (rounded, for example) are not recognised, up to four values of one
column can pass, a printout of only common values (for example two
category columns) can pass, an aggregate can imply something about a person, and
a summary line that happens to repeat a row's cells is withheld.

**`schema_only` covers datasets, not reference documents.** A document you attach
is context to be read, so its passages are sent to a cloud model (recognised
secrets and identifiers masked in prompts) and, with a remote embedder, its text
is sent as written so it can be searched. The upload says so. Do not attach a
document you would not send, or use `local-only`.

Settable **per source** as well as per session (`DataPolicy.per_dataset`).
"Follow default" is a real third state. An override is dropped with its
dataset.

---

## Permission Profile — `core/permissions.py` + `agent/consent.py`

**Two independent dials.** Depth (`fast`/`auto`/`deep`) is how hard the agent
works; the profile (`auto-approve`/`ask-always`/`custom`) is how often it
stops to ask. **Data mode outranks the profile, always.**

### Categories

| Category | Live | Trigger |
|---|---|---|
| `library_install` | yes | `imported_modules(code) - runtime.missing_modules(...)`, checked **before** execution |
| `network` | yes | The plan's `SEARCH:` directive; installing a skill from GitHub |
| `workspace_write` | yes | A literal path the guard rejected, defaulting to `deny` |
| `db_connect` | yes | Opening a saved connection |
| `db_write` | yes | Writing a session table back to a source (`always_ask`, subject `connection:table`) |
| `tool_use` | **no** | Declared for a later milestone |

### Key Rules

- `db_write` carries `always_ask=True`: it never resolves to `allow` from a
  profile, and `set_ruling` raises rather than silently clamping.
- **Default is `ask-always`, not `auto-approve`.** Defaulting to auto-approve
  would have made an upgrade silently stop asking about web search.
- **The guard is not weakened.** A `workspace_write` grant records the
  directory in `PermissionState.extra_roots`; the code is then re-scanned.
  `GuardVerdict.only_paths` ensures a program mixing a path violation with a
  banned import is never offered for consent.
- Grants are session-scoped and **not persisted**. Tightening clears them.
- `AGENT_REQUIRE_APPROVAL` stays separate — that gate is about the plan,
  turn-terminating. It is wrong for an action chosen at iteration four, which
  is why `consent.py` exists.

### ConsentBroker

`ConsentBroker.ask` parks the turn on a future keyed by session id. Timeout,
cancel, disconnect and `abandon()` all resolve as denied. `orchestrator.run(can_prompt=...)`
is how a transport declares it has a reply channel; REST and CLI pass `False`.

A denial does **not** end the turn. `_act_code` records a failed `Step` and
returns, so the loop routes around it.

`chat.py`'s receive loop no longer awaits the run — an `approval` frame with
an `id` is routed to the broker before the "a run is already in progress"
check.

---

## Credentials — `core/credentials.py`

Keys live in `credentials.json` under the platform config directory
(`utils/appdirs.py`). `WIZARD_CONFIG_DIR` overrides it; the test suite pins it.

This is not encryption at rest — the guarantee is the OS's access control.
OS keychain integration is deliberately not taken (three platform backends plus
a dependency, and Secret Service is often absent on headless Linux).

### File Permissions

- POSIX: `0600`.
- Windows: inheritance stripped, single-user ACL via `icacls` granted to the
  **SID from the process token** (`whoami /user`), never `%USERNAME%`.
  Result verified afterwards; rolled back to inherited permissions if the file
  came back unwritable.

Resolution order: **environment/settings first, then the store.** Keys are
never logged and **never returned by any route**.
