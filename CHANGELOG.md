# Changelog

All notable changes to Wizard are documented here. Format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/); versions before this
file existed are reconstructed from tags, release notes, and milestone commits.

## [Unreleased]

### Added
- **A held-out benchmark** (`benchmarks/heldout/`): a seeded repair-workshop
  dataset with its own ground truth and grader, in a domain no prompt was tuned on.
- **`wizard init` asks which install you want.** It reads RAM and GPU, suggests
  `cloud` or `local/full`, and offers the PostgreSQL driver (`psycopg`, LGPL).
  `--profile` and `--database-driver` set them from scripts; `update` keeps the
  choice. DuckDB and sqlite-vec are now in every install.
- `wizard mcp` and `wizard skills` can use `WIZARD_PYTHON` or a checkout's `.venv`.
- **Durable Workflow DAG Engine (`core/workflows/engine.py`) and `/api/workflows`**:
  `ExecutionDAG` (`core/agent/dag.py`) now supports serializable `EdgePredicate`
  transitions, per-node retries/timeouts, mid-run `apply_patch` adaptation,
  `ConsentBroker` gate pauses, SQLite persistence (`workflow_runs`,
  `workflow_nodes`), and live SSE event streaming over `SessionEventBus`.
- **Hierarchical Sub-Agent Swarm & Shared Mailbox (`core/agent/swarm.py`)**:
  Typed specialist roles (`profiler`, `sql_analyst`, `modeler`, `visualizer`,
  `critic`, `researcher`), inheritable `SubagentBudget` depth/child limits,
  RAM-aware concurrency throttling for non-co-resident local models, and
  conflict-serialized `ConsentBroker` approval locks.
- **Federated Read-Only SQL & Hybrid RAG**: `core/tools/sql_tool.py` adds
  AST-validated read-only `SELECT`/`WITH`/`EXPLAIN` queries over session tables
  (DuckDB with SQLite fallback) and saved connectors; `ContextRetriever` now
  fuses dense and lexical scores via Reciprocal Rank Fusion and optional
  cross-encoder reranking.
- **Headless CLI & UI Workflow Controls**: Added `wizard run` and
  `wizard workflow` CLI commands, non-blocking supervisor restart backoff with
  healthy-uptime reset (`cli/internal/daemon/supervisor.go`), and a live
  Workflows & Swarm panel in the frontend artifacts drawer.

### Security

- **A code sandbox that failed to start ran the model's code inside Wizard
  itself**, with no boundary, unless `HOST_SANDBOX=require`. It is now refused
  with the reason, whatever that setting.
- The WebSocket chat can now authenticate when `API_KEY` is set: the browser sends
  the key as a subprotocol token, never in the URL.
- A cloud planner was sent the previous turn's code unfiltered under `schema_only`.
- The code guard now refuses `posix` and `nt`, and writes through a symlink that
  leads outside the allowed folders. Runtime helper files and the macOS sandbox
  profile are written without following links.
- Saved connections refuse credentials placed in their options and never return
  them; object-store errors no longer echo the endpoint URL.
- Under local-only, telemetry is no longer exported to a remote endpoint.
- Settings no longer print API keys in errors, and the test suite no longer reads
  your `.env` (blank test values did not override it).
- A workflow now waits for approval before profiling, and duplicate step IDs are
  rejected.

- Code from a failed or earlier step is now filtered before a cloud worker sees
  it; the values come back when its answer is run.
- Under `schema_only`, values could still reach a cloud model through workflow
  SQL rows handed to a subagent, replies about a dataset since removed, working
  memory, generated code shown to reviewers, stored examples and MultiIndex
  column labels. All are filtered now.
- The macOS sandbox no longer lets generated code read file metadata anywhere on
  the machine, or anything in `/etc` beyond the timezone file. In `require` mode
  the self-test now needs proof that an outbound connection was blocked, and its
  outside-write marker has a unique name so it cannot clobber a file in your home.
- Approving a web search in one workflow run also authorized the same query in later runs of that session. The approval now applies to that turn only.
- A workflow SQL step returned preview rows to the model under `schema_only` when no provider was assigned to the manager role and the default provider was a cloud one.
- **Schema-only now covers execution output.** Cloud-bound prompts under `schema_only` carried printed rows, identifiers and error messages quoting values. They now carry computed summaries and error types: rows, column dumps and identifier, contact, name and free-text values are withheld. Cloud reviewers, previously skipped under this policy, now run on the filtered output. This is best effort, not anonymisation (see `docs/security.md`).
- Updated `cross-spawn` (7.1.2), `minimatch` (11.0.10, through `typescript-eslint` 8.74.0) and `langgraph` (1.2.25) to close four Dependabot alerts. The two npm packages are build-time lint tools only.
- **Workflow approval gates now wait for a decision.** Under the `auto-approve`
  profile a step created with `require_approval` ran without asking, as did a
  plan paused for review once the run was resumed. Approving one run also
  approved the same step in every later run of that session. Each approval now
  applies to one run only.
- **macOS: generated code was running with no OS sandbox.** The `sandbox-exec`
  profile lacked one rule, so the interpreter aborted under it, the probe
  reported the sandbox unsupported, and code ran unconfined, including under
  `HOST_SANDBOX=require`, while `/api/sandbox/selftest` returned `ok: true`.
  The profile now works, and was tightened: no outbound connections (loopback
  included, so code cannot call Wizard's API or a local model server), no shared
  `/tmp`, no keychain or other system services, no read access to Wizard's own
  source and `.env` (the last also applies to Linux). `require` now refuses to run code when files or
  network cannot be contained, and the self-test fails on any escape.
- **Next.js 16.3.8 to 16.4.3.** 16.0.0 to 16.4.0 carry an unauthenticated remote
  code execution (GHSA-2464-fhr4-w9xw, GHSA-673q-mjm6-r5xr) and an App Router
  denial of service. `wizard start` serves the frontend on 127.0.0.1 and the app
  defines no server actions, so a CLI install was not reachable from the network;
  a `docker compose` install was (see below). `source-map-js`, `undici`,
  `brace-expansion` and `js-yaml` move to patched versions too; `pnpm audit`
  reports nothing, shipped or build-time.
- **Python dependencies with known vulnerabilities upgraded:** pillow 12.3.0 to
  13.0.0 (37 advisories), pypdf 6.19.0 to 6.21.2 (11), urllib3 2.7.0 to 2.8.0,
  certifi, and langgraph-sdk; in the CI tool locks, gitpython, aiohttp,
  multidict and filelock. `pip-audit --strict` is clean on all three lockfiles,
  and the audit job now scans the two tool locks as well as the runtime one.
- **The analysis toolkit generated code runs with is patched too.** The local
  runtime (`requirements-local.txt`) pinned pillow 12.3.0, and the Docker
  sandbox image pinned pillow 10.4.0 (66 advisories), pyarrow 17.0.0,
  lightgbm 4.5.0 and geopandas 1.0.1. They move to pillow 13.0.0, pyarrow
  23.0.1, lightgbm 4.6.0 and geopandas 1.1.2. Dependabot does not read pins
  inside a Dockerfile, so nothing had flagged them. The backend builds the
  sandbox image only when its tag is missing, so an existing image keeps the
  old libraries: remove it (`docker image rm wizard-sandbox:standard`, or your
  tier) and the next Docker session rebuilds it.
- **`docker compose` publishes its ports on 127.0.0.1.** It used to bind 3000,
  8000, 80 and Redis's 6379 on every interface, which put a backend that mounts
  the Docker socket on the local network. Set `WIZARD_BIND_ADDRESS=0.0.0.0` to
  serve other machines; Redis stays on loopback regardless.

### Fixed

- **The first question after a start froze the whole server** for about ten
  seconds with a remote embedding model: installed skills were embedded one passage
  per request on the event loop, and every turn embedded on it as well, to look
  up earlier work and to save the new one. All of it now runs off the loop, with
  one request per skill.
- A failed `str.replace` with a missing replacement now tells the model how to fix
  it when "Summaries only" hides the error text.
- Local-only now refuses an Ollama on another machine when you pick it, and names it
  in the error instead of moving the session to an empty LM Studio.

- With several tables loaded, the model is now told every table's columns, so it can join the right one. It is no longer also told to re-read some of the files with `read_csv`.
- Switching data mode never moves a role to another provider or model. Roles the
  new mode forbids are named on screen, their calls are refused until you pick a
  model, and a switch to local-only with no local provider at all is refused. The
  model list shows what each role will really use.
- A Docker sandbox whose daemon never answers now stops the run instead of letting the code execute inside the API process.
- A busy local model server (503) no longer makes Wizard switch to, and load, a second local model.
- Wizard never switches chat models on its own. Every failed model call, including
  timeouts, the chart description, the statistical caveat and AI cleaning, now names
  the model and the reason and asks you to pick another. Global role pins only bind
  to their configured provider.
- A model pick is saved as soon as it is made, so it survives a restart, and changing
  models while a question is running is refused instead of mixing two providers.
- The model picker says why the server refused a choice, and upload warnings (including
  skipped AI cleaning) are shown instead of discarded.
- The first code run of every chat was about ten seconds slower under the sandbox:
  each runtime rebuilt matplotlib's font list. It now starts with the backend's copy.
- Gemini embeddings ignored `GEMINI_BASE_URL` and always went to Google's host.
- When the embedding model fails, search still falls back, and now says which model
  failed, why, and what is standing in: on document upload, during a question that
  searches documents, and on the Settings page.
- Attaching a document under "Summaries only" now says its text is still sent to
  the cloud provider. The setting covers datasets, not documents.
- The web UI shows errors that were swallowed (data mode, permissions, model list,
  session refresh), keeps your draft and the approval prompt when the connection
  drops, and can assign the vision model.
- A failed web search says so instead of looking like a search with no results.
- Checking a table in an answer no longer rebuilds every row of the data; on a
  60,000 row table that took half a second per answer.
- The answer cache treats a changed provider endpoint as a different setup.
- A session now remembers each dataset's policy, the permission profile and rulings
  and the data mode across a restart; busy sessions are not evicted; a model change
  waits for the running turn; the newest 200 memories are kept, not the oldest.
- Documents indexed with a different or unrecorded embedding model are re-embedded
  before ranking. An embedding reply with unusable values falls back instead of
  failing, and an installed local model that will not load is reported.
- Replaying a dead-letter entry finds it however old it is, and connection lists
  show only the end of an S3 access key ID.
- Docker runtimes restart after their daemon dies, a timeout cannot interrupt the
  next run, and very large printed output is capped while it streams.
- Replaying a dead-letter job runs it again; deleting one that does not exist is 404.
- Malformed CSV rows are counted in a warning instead of dropped silently, and an
  object-store import cut short by the size limit says it is partial.
- A pinned `SYSTEM_PROFILE` now sets the context window, and `gemini-2.5-pro` is
  no longer hidden from the model list.
- `docker compose` no longer overrides the provider settings in `backend/.env`, and
  the frontend image takes the API address at build time.
- `wizard init --base-url` applies to the configured provider, `wizard stop` also
  ends orphaned children it can verify, and `wizard update` restarts on your ports.
- Choosing `EXECUTION_BACKEND=docker` no longer runs code on the host when Docker is
  down: the code is refused with the reason. Light turns no longer move to a smaller
  model on their own; only a `FAST_MODEL_NAME` you set does that.
- Pandas 3 `.describe()` (`numeric_only`) and `to_html()` positional-argument mistakes are surfaced clearly under schema-only redaction, verification prompts receive redacted code and reference documents, and confidence refinement respects the turn deadline.
- Exact-repeat caching and Phase 14 verification keys now cover all loaded tables, active table key, and sorted reference document state; empty or interrupted answer synthesis marks `answer_degraded` cleanly and keeps terminal responses authoritative in the UI.
- Workflow gate approvals share the run-scoped grant key for pre-upgrade paused nodes, and unready Docker sandboxes clean up, bound ping deadlines strictly, and block execution when `HOST_SANDBOX=require`.
- When a cloud model is overloaded (503/504), the message now says which other model to pick.
- An answer with unfilled values, or raw output shown because the model was unreachable, is no longer saved and replayed as the answer to a repeat question.
- The planner is now told about every loaded table, not only the active one, so it can plan against the right file.
- Under schema-only, a wrong function call (unknown, repeated or missing argument) is now named to the model, so it can correct its code instead of retrying blind.
- Under schema-only, a failed run told the cloud model only the error type and
  a line number inside pandas, so it retried blind. It now gets the line in its
  own code and, for common failures, a fixed hint; library message text still
  stays local. Wizard's own refusals (a blocked import, a syntax error, a time
  limit) now reach the model, which had kept repeating them.
- A turn whose last code step failed could finish with no warning.
- `wizard init --database-driver postgres` installed psycopg without
  SQLAlchemy, so no PostgreSQL connection could open. Both are installed now.
- With the Docker backend, the first run of every session was reset: readiness
  only checked the port, which Docker opens before the daemon is listening.
- A date column mixing plain dates and `...Z` UTC stamps stayed text, and code
  parsing it failed with "Mixed timezones". The `Z` form is now read at load,
  and the date advice given to models handles mixed zones.
- `qwen3:4b` printed its whole chain of thought as the answer: its template
  ignores "do not think". Models like that now keep the thought separate and get
  room for it.
- Browsing a PostgreSQL connection listed `information_schema` tables ahead of
  the user's own; server catalogues are no longer listed.
- `/api/workflows/sql` answered a missing driver or a failed query on a
  connection with a bare 500; it now says what is wrong (501 or 400).
- The sidebar's "Data" link was a 404: an unrelated commit had removed the
  page, and `.gitignore`'s `data/` pattern hid the folder (v1.0.13 to v1.0.15
  too).
- The code prompt said `tables` is keyed by filename (`tables['orders.csv']`)
  when it is keyed `orders`, so multi-table code failed with `KeyError`.
- The formatted-number warning now says not to guard the cleanup with
  `dtype == object`, which is False for text columns on pandas 3.
- Greetings and schema questions ignored `MODEL_NAME` and went to the smallest
  installed model. A pinned name is now used unless `FAST_MODEL_NAME` is set.
- A Parquet, Excel, JSON or TSV upload was saved in the sandbox as CSV text
  under its own name, so code that opened it by name failed. Each is now written
  in its own format.
- Under schema-only, an answer could show internal tokens such as `<value_7>` for
  figures the code never printed. They now read `n/a`, with a warning.
- A per-minute Gemini free-tier limit was reported as "0 free-tier quota". Only a
  limit of zero says that now.
- Revenue stored as text like `$4,378.22` could be silently counted as zero. The
  model is now told which columns, in every loaded table, hold formatted numbers.
- Running the test suite rewrote `backend/.env`, leaving the host sandbox and the
  schema-only default switched off. If you have run it from a checkout, check
  `EXECUTION_BACKEND`, `DATA_SCHEMA_ONLY` and `DATA_MODE` there.
- Saving a setting with no `.env` present created `backend/backend/.env`, which
  was not read when Wizard started from the repository root.
- A percentage written from a printed fraction (`0.85` as 85%) was flagged as a
  figure that appears in no output.
- The planner and coder are now told when a loaded table repeats whole rows, so
  totals are not inflated by duplicates carried through a join.
- Code that verification rejected is no longer cached, so a repeat cannot serve
  its answer without the warning.
- Under `schema_only` an answer said `<redacted>` where you should see your own
  value. The model now gets a numbered placeholder that is filled in on your
  machine.
- A summary grouped by a small lookup table (workshops, branches) had its rows
  withheld from the model, leaving holes in the answer.
- A chat reply whose model call failed (data-mode violation, bad key, quota, unreachable provider) answered with a canned greeting and reported success. It now fails with the reason, and a hosted provider's error is no longer followed by advice to install a model.
- Comparisons naming only the end of a compound column ("contract value" for `annual_contract_value`, "segments" for `customer_segment`) were treated as small talk.
- The code prompt recommended duckdb, scikit-learn and statsmodels even on an install without them, so generated code failed on import. The advice is now conditional on what is installed, and mixed-format date columns have explicit parsing guidance.
- AI cleaning on upload could only be requested through the API. The web UI has an "Also clean with AI" switch, off by default.
- **An uploaded glossary was ignored unless the model thought to look it up.** Reference documents small enough to include whole now reach the planner and the code writer, inside the same untrusted-content boundary. With several tables loaded, the prompt lists them and their shared key columns, and the code writer is told to state the date range it used, treat an unfinished period as incomplete, and caveat the largest of many gaps.
- **A failed analysis could still read as a successful one.** When no generated code ran, the model was still asked to write the answer, and a small local model reported invented figures and said the code had executed. Such a turn now says it could not complete, shows the last error, and makes no model call.
- **The answer cache reused code for questions that were only similar.** "Total revenue 2025" could return the code written for 2026, and "top 5" the code for "bottom 5". Code is now reused only for the same question (case included) on the same data, models, providers, mode, data mode, redaction policy, reference documents and preceding questions. `SEMANTIC_CACHE_THRESHOLD` is removed and ignored if still set.
- `/health`, `/health/ready`, `/api/config` and `/api/sandbox/variables` reported `sandbox_available: false` and "development host subprocess" whenever Docker was not in use, including on a Linux host enforcing Landlock and seccomp. They now report what actually confines generated code, with a new `sandbox_mechanism` field (`docker`, `landlock+seccomp`, `sandbox-exec`, `unconfined`, `refused`, or the Windows mechanism). Windows is still `sandbox_available: false` because it does not restrict reads. Production readiness still requires Docker. The web UI labels follow the same field.
- **Local embeddings were never used when remote embeddings were off.** A model on
  this machine is now used. Without any model, retrieval ranks by BM25 instead of
  hashed vectors. Saved feedback records its encoder, and a vector index changes
  width with the encoder.
- **"What share of Enterprise accounts signed up in September?" got a chat reply.**
  Routing now recognises columns by their words (`account_id` as "accounts",
  `signup_date` as "signed up"), treats share, proportion and fraction as
  calculations, and reads a month as a filter.
- **Uploads no longer wait on a model.** Cleaning is by rule: currency, number and
  date text is converted only when every value parses; ambiguous `01/02/2026`
  dates and identifier-like digits are left alone. A column with one bad amount
  is no longer silently blanked. LLM cleaning needs `?clean=true`.
- **A banned import no longer ends the analysis.** When the safety guard rejects
  generated code, the model is told why and rewrites it, within the usual retry
  limit; the rejected program never runs. A turn that produced no successful
  result now reports `failed` instead of `completed`.
- **Code runtime failing to start on busy Linux and macOS accounts.** The process
  limit counted every process the user already had; it is now that baseline plus
  `SANDBOX_PIDS_LIMIT`.
- **Plots failing with out-of-memory under the host runtime.** The default ceiling
  is 4 to 8 GiB of address space, and native thread pools are capped at four.
- **Unreachable Docker ran code inside the API process.** It no longer does.
- **Small local models finish.** Models of 4B or less use the compact loop, are
  capped at 1,024 output tokens and run with Ollama thinking off.
- **`WORKER_PROVIDER` and `VISION_PROVIDER`** run those roles on another provider,
  and redaction follows them there.
- **Cloud outages fail in seconds.** Clients retry once, and a 503/504 says so.
- **CLI against a running backend.** `run`, `run-follow`, `sessions`, `workflow`
  and `status --url` work outside a checkout, flags may follow a verb or ID
  (`sessions list --json`), and `status` honours `--url` and `WIZARD_API_URL`.
- **Missing database driver errors now give a command that works.** They name the
  missing module and install it into the backend's own interpreter (a CLI
  install's `uv` environment has no `pip`), using the binary PostgreSQL wheels.
- **SQL panel showed no rows.** `/api/workflows/sql` applied model redaction to
  the result it returned to you, so a data-private session saw an empty table.
  Rows are now returned to the caller; results headed to a model stay redacted.
- **Security and isolation hardening**: Stripped backend environment secrets
  from `HostSession` child processes, signalled `interrupt()` when a runtime
  daemon execution times out, closed `CodeGuard` AST denylist gaps (`pathlib`,
  `builtins`, `glob`, `sqlite3`, `runpy`, `httpx`, `aiohttp`, `ssl`,
  `socketserver`, aliased `eval`/`exec`/`compile`/`__import__`, and unpacked
  reflection args), removed dangerous builtins from daemon `exec_globals`,
  reported actual macOS/host sandbox containment status accurately, validated
  Docker container configs with `validate_container_config()`, and enforced
  `X-API-Key` across read, preview, workspace, SSE, and workflow routes when
  `API_KEY` is configured.
- **Control-plane and persistence fixes**: Fixed multi-step self-heal
  trajectory recording to use `retries_total`, deduplicated re-looped
  validator/critic findings, wired `HypothesisSet` evidence transitions and
  `check_table_grounding()`, pruned orphaned `evidence_edges`, evicted
  disposed `session_locks`, released idempotency locks on busy 409s, and
  enforced `grounding_ok` in `scripts/benchmark_harness/grading.py`.
- **`import lightgbm` failed in every standard and full Docker sandbox.** Its
  wheel needs the system OpenMP runtime (`libgomp1`), which `python:slim` does
  not ship, while the capability probe still told the model lightgbm was
  available. The image installs it now; rebuild the image as described above.
- **Dependabot could not open a single Python security update.** The
  requirements files named a private Safety.dev package index that Dependabot
  cannot authenticate to, so every pip update failed. They resolve from public
  PyPI now; release archives already did.
- The lockfile had drifted from `requirements.txt` again (it pinned pandas 3.0.5
  and langchain-core 1.6.3 where the source file asks for 3.0.6 and >=1.6.4),
  so CI tested an older stack than the one declared. Regenerated.
- `test_host_sizing.py` read the developer's `backend/.env`, so a local
  `LLM_NUM_CTX` failed the suite on that machine while CI stayed green.

### Changed

- An exact repeat of a question reuses the stored answer, without a model call,
  when rerunning its code produces the same output.
- Dependabot auto-merges patch and minor updates only. A major update (zod 3 to
  4 merged unreviewed while the audit was failing) now waits for a person.
  TypeScript majors are held back until typescript-eslint supports TS 7, since
  one major in the frontend group failed the build for all 61 updates in it.

## [v1.0.15] - 2026-09-21

### Fixed
- **Uploading a file and asking about it could answer "I need a dataset for that."**
  After a backend restart (an upgrade, `wizard stop` then `start`) a tab left open
  ended up with two sessions: the page's REST calls, including the upload, used one,
  and the chat socket was attached to another that had never seen the file. Recovery
  overwrote the session the socket had adopted, and the socket never checked the
  stored id again. The stored id is now the authority: recovery keeps an id the socket
  adopted while it was minting, a session frame no longer overwrites a newer stored id,
  and the socket moves to the stored id whenever it changes (waiting for a running turn
  to finish rather than interrupting it), including when another tab stores a new id.
  Reloading the tab was the workaround.

## [v1.0.14] - 2026-09-21

### Added
- **Stable and pre-release channels.** A release tagged `vX.Y.Z-beta.N` (or
  `alpha`, `rc`) is published as a GitHub pre-release. Nothing changes for
  anyone who does not opt in: the installers, `wizard update`, Homebrew, Scoop
  and the website all follow the latest stable release, which GitHub never
  points at a pre-release, and a pre-release renders no package metadata,
  notifies no downstream repository and does not move the container `latest`
  tag. To opt in: `wizard channel pre-release`, `wizard update --pre-release`,
  or `install.sh --pre-release` / `install.ps1 -PreRelease`. `wizard channel`
  shows or changes the choice; `wizard doctor` and `wizard update --check`
  report it. A stable release wins as soon as it is newer than the pre-release
  you are on, and Wizard never downgrades. See "Stable and pre-release channels"
  in the README.
- **Wizard answers a message with the smallest workflow that serves it.** Every
  message used to run plan, loop, verify, answer, so `hi` after an analysis
  planned, wrote code and ran it. Each message is now routed before any model is
  called (`docs/routing.md`): a greeting or a thank-you is one conversational
  reply, a question about the dataset's structure is answered from the data
  frame in one call, a single figure or chart is one code call and an answer,
  and a complex investigation keeps the full plan, loop and verification. The
  router reads evidence from the message and the session, not a phrase list; when
  it is unsure the conversational reply itself asks for the data and the same
  turn continues as analysis.
- **You can chat before you upload anything.** Messages without a dataset get a
  normal reply, and a question that needs data says so and offers the upload,
  instead of an error.
- **Stopping and interrupting work.** Every turn ends in exactly one closing
  frame. Stop sends a `cancelled` frame and leaves the composer usable. Typing
  "stop" while a task runs cancels it; any other message sent mid-run is refused
  as busy and returned to the composer instead of failing the running task.
- **Each answer says what was done**: "Answered directly", "Investigated",
  "Planned, then investigated", "Plan only", with the router's reasons on hover.
- **One place decides output limits** (`llm/generation.py`), with provider
  adapters for Ollama, OpenAI-compatible servers and Anthropic, and a text-free
  `Turn trace` log line per turn (route, models, call count, budgets, latency).

### Changed
- **Depth (Auto, Fast, Deep) is a preference, not an intent.** It changes how
  hard Wizard works on an analytic question and never turns a greeting or a
  schema question into an analysis. Fast still means no planner and no
  verification; Deep means a full, verified investigation for analytic work.
  Fast no longer shrinks output budgets, so a program is not cut off mid-line.
- Task state (a plan waiting for approval, the last chart's code) is now its own
  record on the session. Typing "execute the plan" runs the plan that was
  waiting, against the question it was made for, and switching datasets clears it.
- Prompt sections that grow with a session (history, previous code, findings,
  transcripts) are capped so a long session does not grow every prompt.
- **The cloud provider clients are now core dependencies.** `langchain-openai`
  (OpenAI, Gemini, LM Studio, custom gateways) was already in
  `requirements.txt` but missing from the lockfile, so CI never had it;
  `langchain-anthropic` moves in from `requirements-optional.txt`, and
  `langchain-core` is declared because `src/core/llm` imports it directly.
  `pypdf` and `python-docx` are declared too: PDF and Word context documents
  are a feature the UI offers, and the error for a missing package pointed at
  an "optional extra" that did not exist.
- **`wizard init` and `wizard update` no longer install
  `requirements-optional.txt`.** They added it whenever a cloud or hybrid
  provider was configured, only to get the provider clients, which pulled in
  Redis and every database and object-store driver nobody had asked for. The
  clients are core now, so the install is the same for every provider and data
  mode. The file still ships in the package; install it by hand for Redis or a
  connector driver.
- The lockfile is regenerated from `requirements.txt`. It had drifted (it pinned
  `pandas 2.3.3` and `langchain 1.3.17` where the source file declares
  `3.0.5` and `>=1.4.0`), so CI was testing a different stack than the one
  declared.

### Removed
- The substring-based `SLMRouter` and the `is_simple` shortcut, which routed by
  message length and phrase fragments (`hi` matched inside `which`).

### Fixed
- **Code that never ran was stored as the answer to a question.** Declining a
  library install leaves code that was written but not executed, with no error
  and no block, and the answer cache took that as a success. Asking the same
  question again replayed the unrun code and asked for the same install again.
  Only code whose last execution succeeded is cached now. Found by running the
  routing flow against a live model.
- **Council reviewers and chart descriptions ignored the data policy.** A
  reviewer sent execution output to its model without the session's data mode
  or redaction rule, and a chart (the data drawn) went to a cloud vision model
  under a schema-only policy. Both now follow the same rule as the manager: a
  reviewer whose model the policy does not trust with values does not ask, and
  such a chart is not described. A schema question under a schema-only policy
  sends column names, types and counts, never example values.
- **Two browser tabs on one session could run turns at the same time**, and a
  dataset could be switched, uploaded or deleted under a running turn. One
  turn at a time per session now holds across the WebSocket, REST and SSE, and
  dataset changes answer `409` while a turn runs.
- **The answer cache replaced entries instead of keeping them.** It was keyed on
  the question alone, so the same words asked of another dataset overwrote the
  earlier solution. It is now keyed on the question and the data it was written
  for; existing caches are upgraded in place on first start.
- A message that only names a column ("my region is Europe") no longer runs an
  analysis; "outline the analysis but do not run it" plans and stops; creating a
  column is treated as a transformation, not a question about structure.
- The escalation marker only counts when it is the whole reply, so text echoed
  from data cannot start an analysis.
- Typing "go ahead" (or anything else) clears the earlier message's stale
  Approve box. Slow clients no longer lose the frame that ends a turn.
- **A browser tab left open across a backend restart** (an upgrade, `wizard
  stop` then `start`) showed four `404 Session not found` errors on load
  (`/api/data-mode`, `/api/usage`, `/api/permissions`, `/api/session`) and kept
  creating throwaway sessions. The frontend now replaces the dead session once
  and replays the failed reads. Writes are not replayed, and only a "Session not
  found" 404 counts, so a missing file no longer costs the session.

## [v1.0.13] - 2026-09-20

### Fixed
- **`brew install wizard` failed on every Mac** with "Formula reports different
  checksum". The formula's SHA-256 values had been copied from a maintainer's
  local build instead of the archives CI published. Package metadata is now
  generated from a release's published `SHA256SUMS` and from nothing else.
  The Scoop manifest had the same defect.
- **`wizard update` never worked from v1.0.10 to v1.0.12.** The published
  `SHA256SUMS` listed `./Wizard-...zip`, which the updater rejected
  (`checksum list does not contain ...`). The updater now accepts that form and
  new releases publish bare names.
- **`wizard init` failed on a clean Mac** after offering to install Node: it
  installed the keg-only `node@20`, which Homebrew never links onto PATH, so the
  recheck failed. Missing tools are now installed as the current, linked release.
- **`wizard init` reported an installed Node or pnpm as missing** when nvm, fnm,
  Volta, asdf or mise was not loaded in the shell. Those directories are now
  searched (after your own PATH).
- **`wizard init` died with `exec format error`** for a working pnpm 12, whose
  `pnpm` is a script with no `#!` line that a shell runs but `exec` refuses.
  Such tools now run through `sh`.
- **A failed `wizard update` left a working service stopped**; it now restarts it.
- Release downloads no longer fail on slow links: the updater's 20-second
  whole-request timeout has become a per-request bound.
- **Windows:** the update helper built its junction through Go's argument quoting,
  which `cmd.exe` cannot parse, and a failed swap could leave no `current`
  junction. It now builds the new junction first, swaps by rename and rolls back.
  The installer no longer converts `%VARIABLES%` in your user PATH to literal
  text (`REG_EXPAND_SZ` is preserved), no longer follows a junction when
  replacing it, and fails cleanly on Windows ARM64 instead of requesting an
  archive that does not exist.
- **Linux/macOS installer:** no longer edits only the first startup file it
  finds (a fresh Mac has no `~/.zshrc`, so new terminals had no `wizard`), no
  longer breaks under `dash` (`[[`, `echo -e`), and no longer falls back to a
  hardcoded old version when the release lookup fails.
- `--help` on any command exits 0; stray arguments, out-of-range ports and
  negative `--tail` values are usage errors instead of being ignored.
- `wizard doctor` on a checkout-less install, and every command's error when the
  bundled files cannot be found, now explain what to do instead of printing a
  bare error.
- Pressing **Escape** in an interactive menu no longer freezes it until two more
  keys are typed (it clears the type-ahead search instead).
- `wizard doctor` probes the backend on the port `wizard start` actually used, not
  always 8000.
- **Windows:** an interrupted `wizard update` no longer leaves a `wizard.exe.next`
  that makes every later update fail.
- `wizard update` sends `GITHUB_TOKEN` / `GH_TOKEN` (to `api.github.com` only) when
  set, and says so when GitHub's anonymous rate limit is the reason it failed.
- **Installers:** running the Linux/macOS installer again no longer adds a blank
  line to your shell startup file each time; the PowerShell installer no longer
  fails on machines that block `Add-Type` (AppLocker/WDAC) or have no
  `USERPROFILE`, and applies `NO_PROXY` per host instead of only for github.com.

### Added
- **`wizard doctor`** is now a real diagnostic (it was an alias of `status`):
  PASS / WARN / FAIL with a fix for each, `--json`, `--network`, exit code 3 on
  failure, and it works when the bundled files cannot be found.
- **`wizard uninstall`**, with `--purge` (alias `--all`) to remove the whole
  system: program, PATH entries, settings, API keys, logs and the Python
  environment. Without it your data is kept and `backend/.env` is backed up.
- **Interactive `wizard init`**: real dropdown menus (highlight, scrolling,
  type-to-jump, collapsing to one line); API keys shown as one `•` per character
  with a receipt (length and last four characters) and verified against the
  provider; models are listed from what the provider actually offers, so nobody
  types a model name or a provider URL; hybrid setups pair a cloud provider.
- Installer options: `--version`, `--install-dir`, `--no-modify-path`, `--force`,
  `--verbose` (and `-Version`, `-InstallDir`, `-NoModifyPath`, `-Force` for
  PowerShell), plus `WIZARD_RELEASE_BASE_URL` for an internal mirror.
- Both installers verify the archive's SHA-256 before unpacking, run the new
  program before switching to it, and are safe to run again.
- Exit codes: `3` for a missing dependency or broken install, `4` for a network
  error. Global `--no-color` and `--verbose`. `did you mean` for a mistyped command.
- `wizard init` keeps a private copy of `backend/.env` in the settings directory
  and restores it after a package-manager upgrade replaces the package.
- Releases include `install.sh`, `install.ps1`, a machine-readable
  `release.json`, and the rendered `wizard.rb` and `wizard.json`.

### Changed
- **Prerequisites are minimums, not pins.** Python 3.12+ and Node 20+ mean any
  newer version works and is used as is; only missing tools are installed.
- `wizard update` recognises Homebrew and Scoop installs and prints their
  upgrade command instead of touching their files.
- The Homebrew formula installs the application into `libexec` and uses
  `on_arm`/`on_intel`; its test checks the installed version.
- One `VERSION` file is the source of truth; the release build refuses a tag
  that disagrees with it and the binary must report the tag it was built for.
- The output of `--help`, `doctor` and `init` is consistent and adapts to the
  terminal (colour and Unicode only where supported; plain ASCII in pipes/CI).

### Removed
- `scripts/wizard.json`, the hand-maintained Scoop manifest (superseded by the
  generated one attached to each release).

### Security
- Installers and the updater verify each archive against the release's
  `SHA256SUMS` before unpacking (integrity, not a signature), reject unsafe
  archive paths and use a private temporary directory.
- `wizard uninstall` refuses to delete `$HOME`, `/`, package-manager files or
  git checkouts, and never follows the `current` link into a package.
- API keys are never printed, and never placed in a URL or an error message.

### Upgrading
- **Homebrew:** `brew update && brew upgrade wizard`, then `wizard init`
  (your settings are restored). If you hit the old checksum error, `brew update`
  first: the tap is fixed.
- **Installer script or PowerShell installer:** run `wizard update`. Releases
  through v1.0.12 could not update themselves (see above), so on v1.0.12 or
  earlier re-run the installer once instead:
  `curl -fsSL https://wizardw2.vercel.app/install.sh | sh` (macOS/Linux) or
  `irm https://wizardw2.vercel.app/install.ps1 | iex` (Windows).
- **Scoop:** `scoop update wizard`.

## [v1.0.12] - 2026-09-11

### Fixed
- Reused any usable Python 3.12+ interpreter, including versioned Python
  commands such as `python3.14`, instead of reinstalling a compatible version.
- Improved Windows prerequisite discovery after Winget installs by refreshing
  user/system PATH values, checking common installation roots, and resolving
  the Python launcher to the concrete interpreter passed to `uv`.
- Added an actionable new-PowerShell hint when Windows still cannot expose a
  newly installed prerequisite to the running process.

## [v1.0.11] - 2026-09-10

### Fixed
- Shipped optional cloud-provider dependencies in release archives.
- Corrected detached-daemon PID tracking, duplicate starts, and orphan cleanup.
- Hid interactive API-key entry and made embedding-model reset reliable.
- Preserved currency-formatted values during deterministic dataset ingestion.
- Updated release metadata and frontend security dependencies.

## [v1.0.10] - 2026-09-07

### Added
- `wizard update --check` reports whether a newer release is available.
- Managed release installations stage a platform package, verify its published
  SHA-256 checksum, and activate it only after verification while preserving
  the prior package for rollback.
- Production readiness controls add sandbox readiness checks, bounded request
  telemetry, backup lifecycle controls, feature kill switches, scoped cache
  isolation, and fail-safe runtime fallback.
- Hybrid document retrieval now exposes source-aware citations and retrieval
  provenance for grounded answers.

## [v1.0.9] - 2026-09-07

### Added
- `wizard init` now offers an interactive first-run setup for provider, data
  mode, privacy, models, embeddings, and relevant API credentials. Use
  `--non-interactive` for automation or `--interactive` to force the wizard.
- Added guarded `wizard delete` cleanup for Wizard user data and local
  configuration, with `--yes` and `--keep-env` options.
- Linux and Windows installers now persist the bundled checkout location, so
  installed `wizard init` and `wizard start` work from any directory.

## [v1.0.8] - 2026-09-06

### Fixed
- **Clean Execution Runtime & Monkeypatch Removal:** Eliminated ad-hoc runtime overrides on `pd.DataFrame` and `scikit-learn` in `execution.py`, restoring standard, predictable Python library semantics with AST-based security controls.
- **Universal Data Engineering Standards in Prompting:** Enforced core data science best practices across code generation prompts (numeric isolation for aggregations/correlations, NaN inspection and imputation, linear model coefficient array flattening, and strict schema adherence).
- **Context-Enriched Self-Correction:** Augmented execution error prompts to include the executed `<failed_code>`, live `<runtime_diagnostics>` (actual DataFrame shape, columns, precise dtypes, and null counts), enabling models to self-heal dynamically across any dataset.
- **Remote GPU Acceleration Tuning:** Optimized Ollama context budgeting (`LLM_NUM_CTX=4096`) ensuring 100% GPU VRAM residence (0% CPU offload) on 8 GB cards (e.g. RTX 2060 SUPER) with ~85 t/s on `qwen3:4b` and ~55 t/s on `qwen2.5-coder:7b` over Tailscale.
- **KaTeX Math Rendering:** Enhanced LaTeX equation delimiters (`$$...$$`, `\[...\]`, `\(...\)`), normalized escaped delimiters, and fixed paragraph DOM nesting in frontend markdown rendering.

## [v1.0.7] - 2026-08-30

### Fixed
- **Markdown Table Block Parsing:** Fixed a parsing bug where tables preceded by paragraphs were swallowed into plain text. Table header detection (`| Column | ...`) and row boundaries now parse accurately and render into interactive, styled data tables with zebra striping and tabular numbers.
- **Gemini Free Tier Model Prioritization:** Updated default model suggestions to prioritize high-capacity Flash models (`gemini-2.5-flash` and `gemini-3.7-flash`) over quota-exhausted preview models (`gemini-3.1-pro`), ensuring zero-friction out-of-the-box performance for Google AI Studio keys.
- **LLM Error Sanitization:** Added intelligent exception sanitization that parses HTTP 429 quota/rate-limit and 401 authentication errors into clean, actionable advice with retry timers instead of raw JSON exception tracebacks.
- **WebSocket Session Auto-Minting:** WebSocket connection handshakes with stale or expired session tokens now self-heal by automatically minting fresh sessions, preventing infinite reconnect loops on browser refresh.
- **Sandbox Capability Diagnostics:** Refined macOS capability diagnostics to cleanly report OS-level security constraints (Apple Silicon seatbelt deprecation and `RLIMIT_AS` memory capping behavior) with clear recommendations for Docker kernel sandboxing.
- **Default Execution Runtime:** Defaulted execution backend to `host` with auto-approve permissions for seamless autonomous data analysis out of the box.

## [v1.0.6] - 2026-08-30

### Added
- **Tri-Model System Architecture:** Formalized the architecture into three decoupled, first-class model roles: **Manager** (hypothesis generation, reasoning, synthesis), **Worker** (Python/SQL code generation, execution self-correction), and **Embeddings** (semantic chunk indexing, hybrid search, RAG retrieval). Each role can be independently configured across **Local** (air-gapped Ollama/LM Studio), **Hybrid** (selective schema redaction), and **Cloud** (frontier model APIs), with zero-disk deterministic Blake2b hashing fallback.
- **User Choice for Local & Cloud Embeddings:**
  - Added `--embedding-provider` and `--embedding-model` flags to `wizard init`.
  - Updated `wizard init --pull-models` to automatically pull `nomic-embed-text` on Ollama by default, ensuring semantic vector search works out-of-the-box.
  - Added `EMBEDDING_PROVIDER` and `EMBEDDING_MODEL` status diagnostics to `wizard status` / `wizard doctor`.
  - Added dynamic embedding configuration in `GET /api/config` and `PATCH /api/config` with hot re-warming.
  - Added an **Embeddings & Vector Model** card in the Frontend Settings Workbench with active backend status indicators.
- **SRE Health Honesty & Kubernetes Probes:**
  - Added dedicated `/health/live` (process liveness) and `/health/ready` (cluster readiness probing SQLite writeability, Redis reachability, and Docker socket health with HTTP 503 on degradation).
  - Implemented single-flight cache stampede protection and atomic session execution locks to eliminate race conditions.
  - Implemented online WAL checkpointing and automated background SQLite backup scheduler with retention pruning (`backups/`).
  - Added Dead Letter Queue (DLQ) routing with exponential backoff for failed async analysis jobs.
- **Dynamic Hybrid Vector & BM25 Search Engine:**
  - Integrated `sqlite-vec` KNN cosine vector search with FTS5 BM25 keyword search using Reciprocal Rank Fusion (RRF).
  - Integrated `CrossEncoderReranker` with FlashRank ONNX cross-attention scoring.
  - Batched chunk vectorization (`encode_many`) to eliminate single-item HTTP round-trip overhead.
- **Enterprise Distributed Observability & Metrics:**
  - Full OpenTelemetry distributed tracing (`telemetry.py`) with W3C `traceparent` propagation across HTTP, WebSockets, background tasks, and supervisor daemons. Zero-overhead `DummyTracer` fallback when unconfigured.
  - Added Prometheus metrics (`/metrics`) exposing rolling p50/p90/p95/p99 latency quantiles, Time-To-First-Token (TTFT), and token generation counters.
  - Added `SessionEventBus` powered by Redis Pub/Sub with in-process `asyncio.Queue` fallback for horizontal multi-worker state synchronization.
- **Stateful Resumable DAG Agent Architecture:**
  - Implemented `ExecutionDAG`, `DAGNode`, and `DAGEdge` in `dag.py` with Kahn's algorithm cycle detection, topological dependency ordering, and JSON checkpoint serialization (`to_dict` / `from_dict`) for graceful crash recovery.
- **Multi-Worker Scaling, Reverse Proxy & Server-Sent Events (SSE):**
  - Added production `deploy/nginx.conf` with least-connection upstream balancing, IP rate limiting (`limit_req_zone`), WebSocket upgrades, and `proxy_buffering off`.
  - Added `POST /api/chat/stream` SSE fallback for environments blocking bidirectional WebSockets or experiencing buffer shedding.
  - Added `RedisJobQueue` with distributed Redis list leasing (`brpop`) and worker heartbeats.
- **Sandbox Security Hardening & Continuous Verification:**
  - Implemented `validate_container_config` enforcing read-only root filesystems (`read_only=True`), unprivileged non-root users (`user="1000:1000"`), and blocking `/var/run/docker.sock` mounts.
  - Added automated canary rollout script (`scripts/canary_deploy.py`) and GitHub Actions workflow (`.github/workflows/canary.yml`) with automated rollback if error rate > 1.0% or p95 latency > 3.0s.
  - Added CI benchmark drift detector (`scripts/check_benchmark_drift.py`) gating quality drops > 2%, and mutation testing harness (`scripts/run_mutation_tests.py`).
  - Added cell-by-cell Markdown table numerical grounding check (`check_table_grounding`).
  - Added in-process `SLMRouter` fast-tracking metadata and chitchat turns.

### Fixed
- Fixed silent 200 OK responses on degraded dependencies in `/health`.
- Fixed WebSocket buffer overflows during heavy token streams by implementing a 256-frame bounded backpressure queue with client frame shedding.
- Fixed unbounded memory growth in SQLite analysis logs via automatic date-partitioned pruning (`prune_old_analysis_data`).

## [v1.0.5] - 2026-08-28

### Fixed
- **Dataset Preview "No rows to show" Bug:** Corrected PyArrow schema inference in `_arrow_chunks` — schema was derived from a 0-row empty slice (`df.iloc[:0]`), causing `pa.null()` type inference for string/object columns and an `ArrowInvalid` exception that silently aborted the streaming response. Schema is now inferred from actual data rows.
- **CORS Missing Arrow Headers:** Added `X-Arrow-Total-Rows` and `X-Arrow-Offset` to the CORS `expose_headers` list so frontend pagination can read total row count from the response.
- **DataGrid Loading Flash:** Initialized `loading` state to `true` in `data-grid.tsx` to prevent a momentary "No rows to show" flash before the fetch fires.

### Changed
- **Universal Model Filtering:** Added `EXCLUDED_MODEL_PATTERNS` allowlist in `registry.py` that filters out embeddings, TTS, audio, image/video generation, robotics, deep-research, and other non-chat endpoints from cloud providers (Gemini, OpenAI, Anthropic). Gemini model list reduced from 54 raw models to 18 usable chat/coding/reasoning models. `models/` prefix is stripped, and capabilities (`vision`, `code`, `reasoning`, `chat`) are tagged per model.
- **Local Provider Preservation:** Ollama and LM Studio model lists no longer run through the aggressive cloud exclusion filter — local models are user-installed intentionally, so only name normalization is applied. Fixes 3 failing unit tests in `test_providers.py`.

### Added
- **Settings UI Environment Controls:** Added comprehensive controls in the Settings Workbench for `API_PROVIDER`, `DATA_MODE`, `DATA_SCHEMA_ONLY`, `GATEWAY_API_URL`, `GATEWAY_API_KEY`, `SUBAGENT_MAX_ITERATIONS`, `SANDBOX_EXEC_TIMEOUT`, `COUNCIL_ENABLED`, `VISION_ENABLED`, `CONTEXT_DOCS_ENABLED`, and `SKILLS_ENABLED` — all with full persistence to `backend/.env` via the `PATCH /api/config` endpoint.

## [v1.0.4] - 2026-08-28

### Added
- **Global Persistent Workspace State Across Route Navigation:**
  - Implemented top-level `WorkspaceProvider` encapsulating streaming turn state, active WebSocket connection, dataset management, and investigation trail at the root layout. Navigating across `/`, `/data`, `/skills`, `/models`, and `/settings` preserves active turn execution and chat history without interruptions or session loss.
- **Real-Time Datasets Sidebar & Live Execution Pulse:**
  - Integrated a persistent dataset panel in the main navigation sidebar with active dataset indicators, row/column counts, quick switching, and a global dataset loader trigger.
  - Added real-time "Live" pulsing status badge indicating background turn execution during navigation.
- **Interactive Runtime & Environment Settings Workbench:**
  - Replaced read-only setting views with a full-featured control panel for execution backends (`host`, `docker`, `inprocess`), host OS sandboxing, outbound network policies, agent reasoning depths, verification gates, grounding checks, temperature, context windows, and cloud/local LLM provider configurations.
  - Added `PATCH /api/config` and `POST /api/config` backend endpoints with atomic `.env` file persistence.
- **Synchronized OpenAPI & TypeScript Contracts:**
  - Generated and validated end-to-end type safety across backend schemas and frontend TypeScript models.

## [v1.0.3] - 2026-08-28

### Added
- **Universal 1-Command Installers for Linux, Windows & macOS:**
  - `curl -fsSL https://wizardw2.vercel.app/install.sh | bash` for automated Linux installation (Ubuntu, Debian, Fedora, Arch, Alpine, RHEL) with dynamic kernel arch detection (`x86_64`, `aarch64`), HTTP/1.1 resilient downloads, and shell PATH injection.
  - `irm https://wizardw2.vercel.app/install.ps1 | iex` for Windows 10/11 PowerShell with persistent User Environment registry updates.
  - Scoop package manager manifest (`scoop install https://wizardw2.vercel.app/wizard.json`).
  - Homebrew tap integration (`brew tap Wizard-AIA/wizard && brew install wizard`).
- **Fixed 3-Column Documentation Architecture:**
  - Redesigned documentation shell with pinned, independently scrollable sidebars (`Left Navigation` | `Middle Reading Content` | `Right Table of Contents`), preventing sidebars from detaching or scrolling offscreen during document navigation.
- **Dedicated Blueprint Architecture Diagram Canvas:**
  - High-contrast blueprint canvas with non-ligature monospace font grid and `System Architecture & Flow` validation badges for all ASCII and workflow diagrams.
- **Global CLI Symlink Path Resolution:**
  - Resolved `os.Executable()` symlink traversal in `cli/internal/repo/repo.go`, enabling `wizard` supervisor commands to execute from any arbitrary system directory outside the repository checkout.
- **CodeGuard AST & Sandbox Hardening:**
  - Expanded static security policy across 31 banned modules, 11 builtins, and 22 dunder reflection patterns.
  - Graceful `LLMUnavailableError` handling for missing local/cloud provider SDKs.

## [v1.0.2] - 2026-08-26

### Added
- **Ecosystem Documentation Overhaul:** Refreshed MkDocs documentation site with custom styling (`extra.css`), glassmorphism card layouts, and interactive Mermaid architecture flowcharts.
- **Community Skill Registry:** Populated the `skills` repository with curated domain skills (`cohort-analysis`, `data-quality-triage`, `outlier-detection`, `time-series-forecasting`) and added automated `registry.json` compilation.
- **Standardized Issue Forms:** Cross-platform GitHub issue forms with dropdown selectors for Operating System, Execution Backend, and LLM Provider.
- **Organization Profile Refresh:** Direct standalone download matrix for macOS (arm64/amd64), Linux (amd64/arm64), and Windows.

## [v1.0.1] - 2026-08-25

### Added
- **Polars Engine Integration:** Added Polars alongside DuckDB and Pandas for fast, multi-threaded DataFrame processing on large datasets (#113).
- **Smart Tiered Task Router:** Deterministic classifier for `LIGHTWEIGHT`, `STANDARD`, and `REASONING_HEAVY` turns with safe dynamic downscaling to smaller installed models (#117).
- **Zero-Copy Apache Arrow Streaming:** Binary Arrow IPC streaming endpoint (`/api/workspace/stream-arrow`) and frontend decoder for instant large dataset previews (#114).
- **Continuous Fuzzing & Security:** Property-based fuzz testing for AST code guards and file ingest headers, plus OpenSSF Scorecard token permissions (#104).
- **Caching & RAG:** Integrated Semantic Result Cache (#115) and Dynamic Skill RAG retrieval (#116).

## [v1.0.0] - 2026-08-25

### Added
- **First Consumer Release:** Shipped pre-compiled standalone zip packages for macOS (arm64/amd64), Linux (amd64/arm64), and Windows (amd64).
- **Supervised CLI Daemon:** Introduced `./cli/wizard init` and `./cli/wizard start` supervisor binary.
- **Evidence-Backed Control Plane:** Multi-hypothesis tracking, adversarial verification, result grounding checks, and transparent assumption extraction.
- **OS-Native Sandboxing:** Secure subprocess execution with Landlock/seccomp on Linux, `sandbox-exec` on macOS, and Windows Job Objects.
- **Autonomous Feedback Loop:** Manager/Worker ReAct agent cycle with automatic Python traceback recovery.

## [v2.0.0-w2-planning] - 2026-08-07

Wizard w2 — a from-the-ground-up evolution of the w1 codebase, delivered as
ten milestones (see `docs/wizard-evolution-spec.md` for the full spec):

1. Provider-agnostic model layer with an explicit local/cloud/hybrid data mode
2. Two independent dials — agent depth and permission profile
3. Host-primary execution with Docker made optional, OS-native sandboxing
   (Landlock/seccomp on Linux, `sandbox-exec` on macOS, a job object on Windows)
4. Expanded data connectivity — relational databases and object storage
5. A `SKILL.md`-based skills system the agent can cite and promote to
6. A GitHub-based public skill registry, with install/update/diff review
7. Subagents for parallel, isolated sub-investigations
8. `wizard`, a single static Go binary managing the stack as a background
   service, replacing the manual `uvicorn`/`npm run dev`/`docker compose` dance
9. Re-runnable export (script/notebook) and unified results actions
10. Versioning, docs, and release polish for the w2 line

### Added
- `MAINTAINERS.md`, upstream URL fixes for the org migration.

## [v2.2.1] - 2026-01-30
Dependency bumps and CI housekeeping.

## [v2.2.0] - 2026-01-29
### Added
- Documentation link-checking in CI (Lychee).
### Changed
- CI Action version bumps.

## [v2.1.1] - 2026-01-29
### Added
- Repository CI/CD, code-quality, and automation workflows; README badges.
### Changed
- README clarity pass; model-availability and Docker-prerequisite disclaimers.

## [v2.1.0] - 2026-01-29
### Added
- `MODEL_PATH` environment variable and a read-only backend volume mount.

## [v2.0.0] - 2026-01-29
Initial public foundation: FastAPI backend (CSV upload, chat, validation),
the first agent framework and skills, and the CI/CD bootstrap (linting,
dependency auditing, API contract tests).

[v1.0.13]: https://github.com/Wizard-AIA/Wizard-w2/compare/v1.0.12...v1.0.13
[v1.0.12]: https://github.com/Wizard-AIA/Wizard-w2/compare/v1.0.11...v1.0.12
[v1.0.11]: https://github.com/Wizard-AIA/Wizard-w2/compare/v1.0.10...v1.0.11
[v1.0.10]: https://github.com/Wizard-AIA/Wizard-w2/compare/v1.0.9...v1.0.10
[v1.0.9]: https://github.com/Wizard-AIA/Wizard-w2/compare/v1.0.8...v1.0.9
[v1.0.6]: https://github.com/Wizard-AIA/Wizard-w2/compare/v1.0.5...v1.0.6
[v1.0.5]: https://github.com/Wizard-AIA/Wizard-w2/compare/v1.0.4...v1.0.5
[v2.0.0-w2-planning]: https://github.com/Wizard-AIA/Wizard-w2/compare/v2.2.1...v2.0.0-w2-planning
[v2.2.1]: https://github.com/Wizard-AIA/Wizard-w2/compare/v2.2.0...v2.2.1
[v2.2.0]: https://github.com/Wizard-AIA/Wizard-w2/compare/v2.1.1...v2.2.0
[v2.1.1]: https://github.com/Wizard-AIA/Wizard-w2/compare/v2.1.0...v2.1.1
[v2.1.0]: https://github.com/Wizard-AIA/Wizard-w2/compare/v2.0.0...v2.1.0
[v2.0.0]: https://github.com/Wizard-AIA/Wizard-w2/releases/tag/v2.0.0
