# Changelog

All notable changes to Wizard are documented here. Format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/); versions before this
file existed are reconstructed from tags, release notes, and milestone commits.

## [Unreleased]

## [v1.0.16] - 2026-12-03

### Back up your history before upgrading
**Upgrading does not carry over your chat history, memory or uploaded files.** They are
stored inside the installed version's own folder. Saved connections are kept. Earlier
releases behaved the same way; a fix is planned for 1.0.17. Copying the folders brings
the records and files back; sessions opened in 1.0.15 are not listed again.

**Homebrew** deletes the old folder during the upgrade, so back up first:

```sh
wizard stop
OLD="$(brew --prefix wizard)/libexec"
mkdir -p ~/wizard-backup
cp -R "$OLD/backend/data" "$OLD/backend/.env" "$OLD/workspace" ~/wizard-backup/
brew update && brew upgrade wizard
wizard init
NEW="$(brew --prefix wizard)/libexec"
cp ~/wizard-backup/.env "$NEW/backend/.env"
mkdir -p "$NEW/backend/data" "$NEW/workspace"
cp -R ~/wizard-backup/data/. "$NEW/backend/data/"
cp -R ~/wizard-backup/workspace/. "$NEW/workspace/"
wizard start
```

The backup holds your API keys; delete it once your history is back.

**Install script (macOS, Linux)** keeps the old folder, so copy after updating:

```sh
wizard update
wizard stop
cp -R ~/.wizard/Wizard-v1.0.15-*/backend/data/. ~/.wizard/current/backend/data/
cp -R ~/.wizard/Wizard-v1.0.15-*/workspace/. ~/.wizard/current/workspace/
wizard start
```

**Windows** (installer or Scoop) works the same way: run `wizard stop`, then copy
`backend\data` and `workspace` from the 1.0.15 folder into the new one. The old folder
is under `%LOCALAPPDATA%\Wizard` or `%USERPROFILE%\scoop\apps\wizard`. Do not run
`scoop cleanup` before copying.

**Docker Compose** keeps your data in the checkout; nothing to do.

### Upgrading
- **Reload any open browser tab** after the update.
- **Switching data mode no longer moves your models.** Roles the new mode forbids are
  named on screen and refused until you pick a model.
- **Code is refused when its sandbox cannot start**, or when Docker is chosen and
  unreachable. It used to run somewhere weaker. The message says why.
- **`docker compose` users:** rebuild both images, and remove the old sandbox image
  (`docker image rm wizard-sandbox:standard`, or your tier) so it is rebuilt.
- **The first search re-indexes** documents embedded with another or unrecorded model.
- `SEMANTIC_CACHE_THRESHOLD` is gone and ignored if still set.

### Security
- **macOS: generated code was running with no OS sandbox.** The `sandbox-exec` profile
  lacked one rule, so the interpreter aborted under it, the probe reported the sandbox
  unsupported, and code ran unconfined, including under `HOST_SANDBOX=require`, while
  `/api/sandbox/selftest` returned `ok: true`. The profile now works and is tighter: no
  outbound connections (loopback included), no shared `/tmp`, no keychain or other system
  services, no file metadata across the machine, and no read access to Wizard's own source
  and `.env` (the last also on Linux). `require` refuses to run code when files or network
  cannot be contained, and the self-test fails on any escape.
- **Code never falls back to running inside Wizard itself.** A host sandbox that failed
  to start, or a Docker daemon that was down or never answered, could run model code in
  the API process, which holds the keys. It is now refused with the reason.
- **"Summaries only" now covers execution output and errors.** Cloud-bound prompts under
  `schema_only` carried printed rows, identifiers and error messages quoting values,
  previous code, workflow SQL rows, working memory, stored examples and column labels.
  They now carry computed summaries and error types, and cloud reviewers run on the
  filtered output. Best effort, not anonymisation (see `docs/security.md`). Attached
  documents are not covered, and the upload says so.
- **Next.js 16.3.8 to 16.4.3** (remote code execution, GHSA-2464-fhr4-w9xw and
  GHSA-673q-mjm6-r5xr, and a denial of service). A CLI install listens on 127.0.0.1 and
  was not reachable from the network; a `docker compose` install was.
- **`docker compose` publishes its ports on 127.0.0.1** instead of every interface. Set
  `WIZARD_BIND_ADDRESS=0.0.0.0` to serve other machines; Redis stays on loopback.
- **Vulnerable dependencies upgraded:** pillow, pypdf, urllib3, certifi, langgraph,
  langgraph-sdk, pyarrow, lightgbm, geopandas, `cross-spawn`, `minimatch`, `source-map-js`,
  `undici`, `brace-expansion` and `js-yaml`, in the app, the local analysis toolkit and the
  Docker sandbox image.
- **Workflow approvals apply to one run only.** Under `auto-approve` a step marked
  `require_approval` ran without asking, an approval (a web search included) carried into
  later runs, and profiling could start before approval.
- The code guard closes more routes (`pathlib`, `posix`, `nt`, aliased `eval` and
  `__import__`, unpacked reflection arguments, writes through a symlink leading outside),
  and runtime helper files are written without following links.
- Saved connections refuse credentials in their options and never return them, show only
  the end of an S3 access key ID, and object-store errors no longer echo the endpoint.
- Settings errors no longer print API keys, and the test suite no longer reads your `.env`.
- Under `local-only`, telemetry is not exported to a remote endpoint.
- With `API_KEY` set, the read, preview, workspace, streaming and workflow routes require it
  too, and the browser chat can now authenticate (a subprotocol token, never in the URL).
  Child runtimes no longer inherit the backend's secrets.

### Added
- **Durable workflows** (`/api/workflows`): multi-step runs with approval gates, retries,
  persistence and live events, plus a Workflows & Swarm panel in the web UI.
- **Sub-agents** with budgets and a shared mailbox.
- **Read-only SQL** over session tables and saved connections, and hybrid retrieval.
- **Headless commands:** `wizard run`, `run-follow`, `workflow`, `sessions` and `mcp`.
- **`wizard init` asks which install you want** (`cloud`, or `local`/`full`) from your RAM
  and GPU, and offers the PostgreSQL driver. `--profile` and `--database-driver` set them
  from scripts; `update` keeps the choice.
- **`WORKER_PROVIDER` and `VISION_PROVIDER`** run those roles on another provider, and
  redaction follows them there.
- A held-out benchmark in `benchmarks/heldout/`.

### Changed
- **Wizard never switches models, providers or backends on its own.** No light-turn
  downshift (only a `FAST_MODEL_NAME` you set), no swap on a busy local server, no move on a
  data-mode change, and role pins bind only to their provider. Every failed model call names
  the model and the reason and asks you to pick. A pick is saved at once, and changing
  models during a running question is refused.
- An answer is reused only for the same question on the same data and settings, and only
  when rerunning its code gives the same output.
- Uploads are cleaned by rule and no longer wait on a model; LLM cleaning is opt-in
  ("Also clean with AI").
- Dependabot auto-merges patch and minor updates only.

### Fixed

**Answers**
- A failed analysis could read as a successful one, or invent figures; it now says it could
  not complete and shows the error. A turn whose last code step failed warns.
- A failed chat call no longer answers with a canned greeting.
- The model is told every loaded table's columns, how `tables` is keyed, which columns hold
  formatted numbers and which tables repeat rows, so multi-table totals are right.
- Small attached documents, such as a glossary, always reach the planner and the coder.
- Questions comparing or sharing by part of a column name are analysed, not chatted about.
- Under `schema_only` you see your own values in answers instead of `<redacted>`, labels
  from small lookup tables stay, and failed code gives the model enough to correct itself.
- Mixed date formats, pandas 3 argument changes and missing libraries no longer cause
  repeated failures. A blocked import is rewritten instead of ending the analysis.
- Figures written as percentages or rounded are not flagged as invented.
- Small local models (4B or less) finish instead of running out of budget, and `qwen3:4b`
  no longer prints its reasoning as the answer.

**Files, search and storage**
- Parquet, Excel, JSON and TSV uploads keep their format in the sandbox.
- Malformed CSV rows are counted in a warning, and a size-limited import says it is partial.
- Local embeddings are used when remote ones are off; with no model, search ranks by
  keywords. A failed embedding model is named. Gemini embeddings respect `GEMINI_BASE_URL`.
- A failed web search says so.
- A failed `str.replace` with a missing value now tells the model how to fix it.
- Sessions remember dataset policy, permissions, data mode and model picks across restarts;
  busy sessions are not evicted; the newest 200 memories are kept.

**Install, CLI and runtime**
- The first code run of every chat was about ten seconds slower under the sandbox.
- The first question after a start no longer freezes the server for about ten seconds
  while skills are embedded with a remote model.
- Runtimes start on busy accounts, plots no longer run out of memory, and Docker runtimes
  restart cleanly after their daemon dies. `lightgbm` imports in the Docker sandbox.
- `wizard init --base-url` applies to your provider, `--database-driver postgres` installs
  what it needs, `wizard stop` ends verified orphans, and `wizard update` keeps your ports.
- `docker compose` no longer overrides provider settings in `backend/.env`.
- Health and settings pages report what actually confines generated code
  (`sandbox_mechanism`).
- Cloud outages and quota limits fail fast and say what to do.
- The web UI shows errors it used to swallow, keeps your draft when the connection drops,
  and can assign the vision model. The sidebar's "Data" page is back.
- Running the tests no longer rewrites `backend/.env`. If you ran them from a checkout,
  check `EXECUTION_BACKEND`, `DATA_SCHEMA_ONLY` and `DATA_MODE`.

### Known limits
- Large Excel, JSON and Parquet files are loaded fully into memory.
- Anyone with a shared `API_KEY` can resume or export any session.
- `local-only` still lets you download models, packages and skills.
- Prompts name the session's folder by its full path, which on most installs includes
  your computer account name.
- Under "Summaries only", a result that is a single row (one campaign, one account) is
  withheld from a cloud model, so the written answer may not name it. It is still shown
  on screen.
- Cloud answers can still be wrong in method. In testing with `gemini-2.5-flash`, per
  account dollar amounts were wrong on two questions while the rankings were right.
- `POST /api/models` with a provider and no model still picks a suggested model (API
  only).
- A provider variable exported in your shell takes precedence over `backend/.env` under
  `docker compose`.
- Windows restricts what generated code writes, not what it reads, and is tested only in CI.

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
