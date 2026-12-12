# Gizmo changelog

Before a version jump, identify the installed Core version, the build or commit,
the workspace profile, and the worker skill SHA-256. Read every applicable
entry between the current and target builds and apply its upgrade notes in order.
Verify the target against a disposable workspace or a consistent backup copy.
Install intermediate versions only when a release explicitly requires that step.
If you cannot establish the source build or a required transition, report the
gap and keep live writes paused until the upgrade path is confirmed.

When publishing a release, move its notes from **Unreleased** under the
published version and date. Record changes to setup, worker instructions,
storage compatibility and rollback so the notes remain useful across jumps.

## Unreleased

- **Text arguments arrive as sent, even when they are JSON.** The MCP SDK parses a string argument as JSON whenever its type is not exactly `str`, so an optional text field (`str | None`) did too. `capture_file` refused a `.json` file sent as text ("Input should be a valid string", because it arrived as an object or array), and a field whose text was `null` or `true` became a missing value or a boolean. Every Core, evolution and worker tool now keeps arguments that accept text exactly as sent. A list or object sent as JSON text, such as `tags`, is still parsed. Stored records are unchanged.
- **Agents can add and capture inventory items, not only move and correct them.** The inventory rules have always implemented `capture`, `reconcile`, `dismiss`, `add`, `dispose`, `plan`, `complete`, `cancel`, `lend` and `return`, but `propose_operation` offered only `move` and `correct`, so an agent asked to record a new item had to refuse. All twelve are now registered. `capture` records what the user said as a pending observation without deciding whether it is a new or an existing item; `reconcile` later links it to an item or creates one (with the duplicate check), and `dismiss` closes it. `add` creates a new item and still requires `confirmed_new`, plus `confirmed_distinct` when similar items exist. Preview and confirmed execution are unchanged. Pending observations now appear in inventory search (`get_context`). Inventory tasks from `plan` do not appear in `list_tasks`.
- **Operation forms come from the rules.** The forms `discover` shows (required and optional arguments, notes, an example) now live next to `transition` in `inventory.py`, which rejects missing or unexpected arguments against them, so the agent-facing list cannot drift from what the rules do. The `propose_operation` description and its "unsupported operation" message are built from the same list. Unknown item, observation, task or loan IDs, and malformed records, get a plain error instead of a `KeyError`. Any operation's changes are written generically: every changed table, and new ledger lines appended (`observations.json` and `corrections.jsonl` are created when first needed). Previews add `changes` (records added or updated per table) and `items`; `source_id`, `location` and `record_id` remain when one item or one new record is involved.
- **Agents record rather than refuse when no operation fits.** The server instructions, the "unsupported operation" message and `discover`'s guidance for write requests now say: keep the user's words with `capture_input` and record a pending observation (inventory `capture`, or `capture_observation` linked to entities), then say what is still open. Inventory guidance now offers the operations for add, record and similar requests, not only move and correct.

- **A capture skill for agents, and clearer capture guidance.** `discover` has pointed agents at `skills/capture/SKILL.md`, which wasn't in this repository. It is now: how to copy a source exactly, leave out page interface text and counts, keep each social post's URL and time and the full target of every link, record figures and text read off images, save transcripts, fill each metadata field, and keep commentary out of the input. `discover`'s capture guidance gains one step that says the same in short. Worker instructions are unchanged.
- **Capture dates keep the source's precision.** `captured` on `capture_input`, `capture_image` and `capture_file` now takes a `YYYY-MM-DD` date or an RFC 3339 timestamp with its offset (`2026-01-01T17:20:42-08:00`, or `Z`), so a post's exact time is kept, and each of the three tool descriptions now gives these formats (before, only `capture_input`'s gave one). A time without an offset is refused with a message asking for the offset or the date alone; before, any timestamp got Python's "Invalid isoformat string". Stored values are kept as sent. Input paths and a recipe's `source.captured_on` use the date part, so they stay dates. Existing records are unchanged.
- **`capture_file` keeps where a file came from.** It takes optional `source_url` (absolute HTTP(S) with a valid port, no embedded credentials, no spaces or unprintable characters, at most 2048 characters) and `media_note`, stored like `capture_input`'s, so `find_input_captures(source_url=...)` finds a downloaded page saved as a file. Before, a file had only `source_ref`, and a note about what it held (an automatic transcript, a publisher's write-up around a speaker's words) had nowhere to go. The capture skill gains a section on long or downloaded documents: prefer the publisher's full text, ask before downloading, save it with `capture_file` by path with these fields, and name each author when a page mixes voices. It also says how to fix a saved input: a linked new version (`version_of_source_id`) or withdraw and save again; `correct_record` does not change inputs.
- **An undated input can become a recipe.** `create_recipe` copied the input's `captured` into `source.captured_on`, and the recipe check required a date, so a recipe saved as an input with an unknown date (`captured: null`, as Core asks) was refused with "Expected an ISO date" unless the agent invented one. The recipe now gets `captured_on: null`, which the check accepts as unknown; a source that omits `captured_on` altogether is still refused.
- **`get_input_passage` says which revision it wants.** Given a revision other than the source's own capture revision, it answered "Source revision differs; retrieve the current source reference", so apps passed the workspace revision from a response's top level and could not tell what to fix. The refusal and the tool's docstring now say to pass the source's own revision, `expansion.revision` in its `get_context` match, not the workspace revision. Which revisions are accepted is unchanged.
- **Git works inside the agents' sandbox.** Core's workspace Git dropped every `GIT_` variable, including the sandbox's `GIT_CONFIG_GLOBAL=/dev/null`, so Git fell back to `~/.gitconfig`, which the sandbox denies, and failed. Tests that build a workspace failed for the fixer, builder and reviewer unless they moved `HOME` themselves. Workspace Git, and the development tests' workspace fixture, now keep `GIT_CONFIG_GLOBAL`, `GIT_CONFIG_SYSTEM` and `GIT_CONFIG_NOSYSTEM`, which only choose config files; `GIT_DIR`, `GIT_CONFIG_PARAMETERS` and the rest are still dropped. The agents' sessions also set `XDG_CONFIG_HOME` inside their temporary folder, so Git stops warning about `~/.config/git`. The fixer now uses the reviewer's environment plus its commit identity.
- **Remote access for hosted connectors.** New `gizmo-core serve-http` (module `remote_gateway.py`) serves MCP Streamable HTTP at `/mcp` on loopback (default `127.0.0.1:8231`; any other address is refused) for an operator to publish behind a TLS-terminating tunnel or proxy. Every request needs a bearer token checked by RFC 7662 introspection: active, matching `--issuer`, audience or resource `--resource-url`, unexpired, subject `--owner-subject`, client in `--allowed-client`; otherwise 401 with a Bearer challenge naming `/.well-known/oauth-protected-resource/mcp` (RFC 9728 metadata). Scope `gizmo.read` gets the read profile, `gizmo.write` the `--write --apply` profile; review, worker, evolution write, `get_backend_identity` and `capture_file` tools are never served, there are no file roots, and relay file facts in `_meta` are dropped. Only POST is served. Bodies over 256 KiB get 413. Tokens never accepted before share 30 introspection calls a minute and get 429 past it; an accepted token is re-checked once a minute outside that budget and gets 60 requests a minute. During a flood, a new token's first use can still get 429. An unreachable or failing introspection endpoint gives 503 with `Retry-After`, not 401. Accepted introspections are cached up to 60 seconds and never past expiry. Each request writes one content-free `remote_request` line to the call log; lines for unverified requests are capped at 60 a minute with a count of those left out, unknown tool names are never logged, tool errors are logged as `tool_error`, and remote failures reach the problems log without their message, which can repeat arguments. Introspection credentials come from a JSON file that must be owner-only. Setup: nothing changes for existing subcommands; to use it, register a client with an OAuth provider and publish the port yourself (see README "Remote access").
- **The decision judge stays on Gizmo questions.** Its workspace precedent is now limited to domain `gizmo-core` (`CORE_DOMAIN`): it is told not to search, read or cite the owner's other domains (job search, personal life, inventory), which belong to workspace judges outside this repository. The planned source of proposed decisions takes only `gizmo-core` questions. `docs/JUDGE.md` describes the boundary; it is an instruction, not yet enforced by a domain-limited reader profile. Record Gizmo design decisions with `record_decision(domain="gizmo-core")` so the judge can use them.
- **New problems are triaged before the fixer spends a session on them.**
  - **Fixer:** write conflicts (error category `Conflict`, such as "Workspace changed while loading; retry.") are refusals the app retries with the same operation ID, so the fixer now skips them until one reaches 20 occurrences in its 14-day window (`CONFLICT_SPIKE`), which may mean real contention. Its daily sessions go to failures that can be defects.
  - **Judge, shadow mode:** a new `triage` question source. Each open problem with no triage mark and no fixer attempt (regressed problems and skipped conflicts excluded) is asked once: fix, expected or wontfix, or held when the answer is a change to a limit, rule or design. The question carries the problem's brief and the owner's 20 most recent triage marks as precedent, citable as `triage:<signature>`. As before, nothing acts on the prediction: the owner's later mark, or a deployed fix (`fixed`), scores it in `gizmo_judge.py report`. It reads problems without collecting them and shares the judge's daily cap.
- **Feature requests become pull requests.** `tools/gizmo_feature.py` runs hourly as `local.gizmo.feature` (`ops/install.sh feature`). It is the fixer's counterpart for new work: the fixer starts from failures, the builder from requests the owner approved.
  - **Intake:** a request is a workspace input of type `feature-request` with only the product specification. `gizmo_feature.py approve <input ID>` (with `GIZMO_POSTGRES_DSN` set) reads it through the `reader` profile, refuses other input types, partial coverage, empty text or more than 20,000 characters, runs the privacy check over the text, and pins it in `feature/requests/` by SHA-256. A request whose pinned text changes is not built. `withdraw` takes one off the queue.
  - **Builder:** `claude-opus-5-5`, medium effort, no fallback, 150 turns and 90 minutes, in the fixer's sandbox. It commits with `Builds feature <ID>` and reports `built`, `partial` (a tested part that works on its own, with what remains) or `not_built`.
  - **Publishing:** the scheduler requires the feature ID, a changed test, no model IDs, no session files and no change to a gate file (review, fix, feature, deploy and privacy tools, `.github/`, AGENTS.md, SECURITY.md, LICENSE), and runs the privacy check over the tree, the commit messages and the PR text, which includes the request. The PR is labelled `agent-ready` and `hold-for-owner`; `approve --auto-merge` drops the hold for a full build. Patches of every session's commits stay in its ledger folder.
  - **Budget:** one feature PR open at a time, at most 1 builder session per local day (counted in `feature/ledger/`), separate from the fixer's 3. A request is attempted once; approving it again queues it again. `automerge.disabled` stops it.
- **The privacy check allows addresses that can't point at anyone's machine.** Besides `127.0.0.1` and `0.0.0.0`, it now allows all of loopback (`127.0.0.0/8`, `::1`) and the RFC 5737 documentation ranges (`192.0.2.0/24`, `198.51.100.0/24`, `203.0.113.0/24`). The feature builder's first run was refused for a test that checks the server rejects such addresses. Private, public and invalid addresses are still flagged.
- **The review gate holds `hold-for-owner` PRs and gives feature PRs more time.** A PR with that label is reviewed like any `agent-ready` PR, then left for the owner. Branches under `feature/` get 60 turns and 30 minutes of review instead of 30 and 15, with the same pin. The review record now stores the turns and time it ran with.
- **`get_input_passage` says which line bound it refused.** One message, "Use a valid range of 1–200 source lines", covered non-integer lines, a start below 1, a reversed range and a span over 200 lines, and read as though only lines 1 to 200 existed. Each case now has its own message: lines are 1-based and inclusive, and the 200-line limit applies per call anywhere in the source, so longer spans take successive calls. The messages still echo no arguments.
- **The reviewer is sandboxed like the fixer.** Code from the pull request it reviews used to run with your account's full reach: Python outside any sandbox, Edit and Write unscoped, and a worktree that shared the gate's own Git folder, where planted hooks would run. It now gets a standalone clone in the system temporary folder, its shell runs in Claude Code's sandbox (writes only in the clone, no network, no reads in the home folder), its file tools are scoped to the clone, and its environment is an allowlist with no credentials. After editing `src/` it reinstalls offline. The fixer uses the same sandbox settings, now defined once in `tools/gizmo_review.py`.
- **The fixer starts when launchd runs it.** Its sandbox now denies reading the whole home folder instead of a list of folders. Naming privacy-protected folders such as `~/Documents` made the session wait forever on a permission prompt nobody saw, so scheduled runs timed out after 30 minutes without starting; runs from a terminal were not affected. The session folder is refused if it would fall inside the home folder.
- **Decision judge, shadow mode.** `tools/gizmo_judge.py`, designed in `docs/JUDGE.md`, runs hourly as `local.gizmo.judge` (`ops/install.sh judge`).
  - **Questions:** plain code finds questions waiting for the owner: open PRs from the owner's own branches without `agent-ready` or held by the review gate, and problems the fixer reported as a correct refusal or not fixable and still untriaged.
  - **The judge:** `claude-fable-5-2`, medium effort, no fallback, 30 turns and 15 minutes, at most 10 per local day counted in `judge/ledger/`, with the stream-json pin check. It predicts each question once: decide (with an allowed answer and at least one citation, otherwise it counts as a hold), ask or hold.
  - **Access:** no shell or write tools. Read, Grep and Glob are scoped to a throwaway checkout of main. Its workspace tools come only from `gizmo-core` with the `reader` profile and no `--write`. Its environment carries no credentials, and the database DSN reaches only that server.
  - **Shadow only:** predictions go to `judge/predictions.jsonl` (0600) and nowhere else. The tool's GitHub access refuses anything but `pr list`, `pr view` and `pr diff`, and it never writes to the workspace.
  - **Report:** `gizmo_judge.py report [--json]` resolves predictions against the owner's merges, closes and triage marks, and reports coverage, agreement and disagreements by source. `automerge.disabled` stops it.
- **Collected problems say how a run failed and which record to open.** A failed coordinator run or worker dispatch is now a problem for each way it failed: hit its time limit, exited with an error, failed before or while starting, or ran on another model. Before, every failure was one "coordinator run failed". Collected problems also carry the ID of their record (run, dispatch, release, PR or backup), and the fix brief lists it. The fixer's first real run asked for this: it couldn't tell how a coordinator run had failed. The run's note and output are still never copied.
- **Flow metrics in the report.** `gizmo_report.py report` (and `--json`) has a Flow section. Durations are medians in hours.
  - Deploys per day.
  - Lead time from PR opened to merged to deployed. A deploy covers every PR merged up to the commit it shipped. Merges with no runtime change, and merges not yet deployed, are counted apart.
  - The review pass rate, reviews without a verdict, and the wait from PR opened to its first verdict.
  - How long PRs wait for the owner: unlabelled PRs and PRs the gate held, merged and still open.
  - The change-failure rate (rollbacks per deploy) and time to restore (deploy to rollback).
  - The time from a problem's first occurrence to the deploy that marked it fixed.

  Pull requests come from GitHub through `gh`. `--no-github`, or GitHub being unreachable, leaves out lead time and owner wait and keeps the rest.
- **Problems from outside tool calls.** Before, only failed MCP tool calls became problems. `gizmo_problems.py` now also collects:
  - shared-server tracebacks and starts that never reached listening, from `runtime/mcp.log`
  - failed, rolled-back and held deploys, but not a schema-change hold, which waits by design
  - reviews with no verdict and refused merges
  - failed nightly backups
  - failed coordinator runs, and worker dispatches that failed or ran on another model
  - slow-call regressions: a day's p95 for a tool more than twice the median of its daily p95 over the previous 14 days, at least 500 ms slower, on a day with 5 or more calls and with 5 or more earlier days to compare

  Every problem now has a `source` (`call` for failed calls), shown in `list`, `brief` and the report. Collection only reads those files. It runs when problems are listed, so the hourly fixer and the report keep it current, and `gizmo_problems.py collect` runs it on demand. Each event is collected once: cursors and seen IDs live in `problems/sources.json`. Rows go to `problems/collected-YYYY-MM.jsonl` (0600, kept three months), never into Core's telemetry, so the deploy's rollback watch still sees only failed calls. Rows keep a normalized message without IDs, numbers, quoted text or log detail. **Not covered:** successful calls that return wrong or empty answers, and conversations where an agent should have saved something but never called Gizmo.
- **Open problems become pull requests on their own.** `tools/gizmo_fix.py` runs hourly as `local.gizmo.fixer` (`ops/install.sh fixer`). Plain code picks one problem: the most frequent open or regressed one, with no open PR and no attempt still waiting. After a PR, the problem waits until it happens again. After a reported refusal or a "can't fix", it waits a week, and after a failed run, a day. The fixer is a pinned Claude Code session: `claude-opus-5-5`, medium effort, no fallback, 60 turns and 30 minutes. A run whose model differs counts as failed. It works in a throwaway clone with its own virtual environment. Its shell is sandboxed (writes only inside the clone, no network, no reads anywhere in the home folder), and its file tools are scoped to the clone. Its environment is an allowlist with no GitHub, Git, Gizmo or API credentials. It writes a failing test on fictional data first, then the fix, and commits with `Fixes problem <signature>`. The scheduler fetches the commits into its own clone, so nothing the session planted runs. It requires the signature, a changed test, no model IDs and no session files, and runs its own privacy check over the tree, the commit messages and the PR text. Then it pushes and opens the PR labelled `agent-ready`, or unlabelled with a notification when a held path changed. At most 3 sessions per local day, counted in `fix/ledger/`; problem attempts and PRs are in `fix/state.json`. `automerge.disabled` stops it too.
- **The reviewer is told exactly which shell commands it may run, and must run a test.** On its first real review, one compound shell line was refused and the reviewer concluded it couldn't run anything, so it passed the change without running a test. The prompt now lists the allowed command forms (`.venv/bin/python`, `git diff`, `git log`, `git show`, `git status`, one per call, with no pipes or `;`). It also requires at least one test command that exercises the change, quoted with its result in the summary.
- **The committed build stamp no longer names an old commit.** `BUILD.json` in the repository named a commit from the old development repository. It now has no commit, so an install from a checkout reports `0.9.0.dev8`, and the deployer stamps the commit it builds (`0.9.0.dev8+<sha>`).
- **Adversarial review and auto-merge.** `tools/gizmo_review.py` reviews the owner's `agent-ready` pull requests (never forks or other authors) with a pinned Claude Code reviewer: `claude-fable-5-2`, medium effort, no fallback, 30 turns and 15 minutes. The reviewer works in a throwaway checkout with its own virtual environment and no GitHub credentials, and is asked to break the change with evidence. A blocker or major finding fails the review whatever the model's own verdict says, and a run whose model differs from the pin counts as no verdict. The verdict is posted as the commit status `review/adversarial` and a PR comment, keyed by the PR's diff so updating the branch doesn't cost another review. The gate merges, with the head commit pinned, and deploys only when the review passed, CI passed and no held path changed. At most 10 reviews a day. `automerge.disabled` stops it. `ops/install.sh review` installs it as `local.gizmo.review`, every 15 minutes.
- **Deploys skip merges that change no runtime file, and clean up after themselves.** A merge that touches nothing under `src/`, `tools/` or `pyproject.toml`, such as docs, CI or `ops/` scripts, is recorded but not deployed, so it doesn't restart the server. `deploy --force` overrides this. After each deploy, the deployer keeps the newest 10 release folders, always including the live and previous ones, and the newest 10 `predeploy-*` backups. Nightly backups are untouched.
- **Each merge deploys itself.** `tools/gizmo_deploy.py` builds a commit on `main` from a clean clone into `runtime/releases/gizmo-<sha>`, with the live release's pinned dependencies and the commit stamped in `BUILD.json`. It smoke-tests the build read-only against the live workspace, takes and verifies a backup, switches `releases/current`, restarts the shared server and checks through its socket that the new build answers. A failed check switches back at once. During a 30-minute watch, a new kind of internal error, or three failed calls of new kinds, rolls the release back, and a rolled-back commit is never redeployed. Schema changes and failed backups hold the deploy and show a notification. Commits that say `Fixes problem <signature>` mark that problem fixed when they deploy. `ops/install.sh deploy` installs the deployer in `runtime/bin` and a 15-minute backstop (`local.gizmo.deploy`). `deploy --dry-run` builds and smoke-tests without switching.
- **Relay updates no longer need app restarts.** The relay notices when its own file is replaced and restarts itself in place at the next quiet moment: no call waiting for an answer, no partly read message from the app, and a live server connection. It keeps the same process and pipes, reconnects and replays the app's `initialize`, as after a server restart. It runs only a file that has stayed unchanged for a second, ends with its normal last lines and compiles; anything else is skipped until it is replaced again. `install.sh mcp` now installs the relay atomically and keeps `gizmo-relay.py.prev`. `GIZMO_RELAY_SELF_UPDATE=0` turns this off. **Upgrade note:** relays started before this release don't have the feature, so each app needs one last restart to pick it up.
- **Licensed under Apache-2.0.** `LICENSE` holds the text and the package metadata declares it. The package keeps its do-not-upload classifier until a release is published.
- **Development moved here.** This repository is now Gizmo's development source instead of a reviewed copy. The development suite (`tests/development/`), the worker and report tools (`tools/`), the macOS launch agents and scripts (`ops/`) and the guides moved with the code. `run_tests.py` runs all of it against the installed package. Tests that needed private recipe and people records stayed behind. CI is now **CI** and also runs `tools/privacy_check.py`, which fails on non-example email addresses, credential shapes, IP addresses, home-directory paths and unreviewed binaries. A local terms file covers private names. The detailed evolution and reference-first sections of the README moved to `docs/`.
- **Failed calls are kept as problems.** Through the MCP server, a failed tool call was recorded only as an error type in the content-free metrics, so the cause could not be found afterwards. Core now also writes each failed call to `telemetry/problems-YYYY-MM.jsonl` in the profile, kept three months. Each row has the message with secrets removed and any input the argument validator echoed omitted, and the innermost Core frames (`file:line function`). Arguments are never recorded. `tools/gizmo_problems.py` groups failures by tool, error and message into problems with a signature, prints a fix brief, and records triage in `problems/state.json`. A problem marked fixed that happens again shows as regressed. `tools/gizmo_report.py report` lists the open ones.
- **Saved files keep their own name, folder and source ID.** A file saved by path through the local relay was always stored under the file's own name, even when the chat gave a clearer one, so five transcript recordings were all saved as `transcript.md`. Now `filename` keeps the chat's name, and `original_filename` and `source_folder` record the file's own name and the one folder it sits in. The relay sends these in the call's `_meta`, which a chat can't set, and Core records them only when their SHA-256 matches the saved bytes. A new optional `source_ref` (on `capture_file`, `capture_image` and `capture_input`) holds a stable source ID such as `recorder:33FA8C`.
- **Repeat saves are reported.** A save whose bytes or `source_ref` match an earlier input is kept and returns `same_content_as` / `same_source_ref_as`. `find_input_captures` now also looks up by `content_sha256`, `source_ref` or `paths` (the relay sends only each file's SHA-256), so a batch import can skip files already saved.
- **Backfill for earlier saves.** Operator command `backfill-file-origins --scan DIR [--apply]` matches saved inputs to files on disk by SHA-256 and records their own name and folder. It is a dry run without `--apply`, and a file found in several places is reported, not guessed.
- **Fewer false duplicate flags.** A handle is no longer flagged as possibly the same as one of a different stated kind only because their names overlap, such as a person and a course named after them. Shared keys and exact names are still flagged. The rule also applies when reading, so such flags saved earlier no longer show.
- **Upgrade note:** the relay changed. Copy `gizmo_relay.py` to `runtime/bin/gizmo-relay.py` with the release. Apps use the new relay after their next restart. An older relay keeps working, but it overwrites a chat's file name and sends no file facts.

- **Places and people can be corrected.** New tool `correct_entity` renames an entity handle, changes its kind, adds or removes names and identity keys, or retires a handle created by mistake (`status="retired"`; `"active"` restores it). Before, a wrong place or person could not be fixed or removed: `withdraw_record` refused it with a generic error, so agents created a second handle and left the wrong one in lookups. `withdraw_record` now points to `correct_entity` for entity handles. The ID keeps working and each correction keeps its reason.

- **Reads no longer fail when another app saves.** On PostgreSQL, every read call (`get_context`, `discover`, `query_domain` and the other read tools) now runs in one read-only snapshot. Before, a read that overlapped any save in the workspace failed with "Workspace refs changed during read" and had to be retried. Reads also open one database connection instead of several. The git-backed store keeps its existing check.

- **Recipe catalog operations.** `propose_operation` adds three recipe actions:
  - `revise_recipe` publishes a new current revision and keeps earlier ones. The source carries over; cite corrected text with `input_id`.
  - `record_feedback` records a person-attributed rating or comment pinned to a revision.
  - `archive_recipe` retires a recipe.

  Each uses the same preview, confirm and execute flow. Previews for creating and revising list every problem at once: unsupported units (with the allowed list), unknown ingredients (with existing matches), duplicate new ingredients and unknown step references. `stick` is now an accepted unit.

- **Smaller `discover`.** A general `discover` call lists only operation names for each domain, for example `"recipes": ["archive_recipe", "create_recipe", ...]`. Fields, notes and examples come with `discover(domain=...)` or when the task concerns that domain. Adding an operation now adds a name to the general reply, not its field list.

- **Shared local server (DR-026).** `gizmo-core serve-socket --socket PATH` serves
  local clients on an owner-only Unix socket (0700 folder, 0600 socket, peer uid
  checked, no TCP port), with a forked child per connection. Apps launch the
  standard-library relay `gizmo_relay.py`, which reconnects after a server
  restart and replays the app's own `initialize`; a call cut off by a restart
  gets a retryable error. Upgrade note: install the relay outside the release
  folders and restart each client once to load it. Afterwards a deploy only
  restarts the server.
- **Apply permission level.** `--apply` (with `--write`) lets clients run
  `execute_operation` on previews the user confirmed, without `--execute`'s
  evolution review tools. Upgrade note: clients that used `--execute` only to
  apply confirmed changes should switch to `--apply`.
- **Save provenance.** Inputs, records and corrections carry `saved_at` (local
  time with offset), `core` (version+commit), and when known `saved_by`, `app`
  and `session`. `capture_input` takes an optional `conversation` reference.
  Release `BUILD.json` records `source_commit` and `source_dirty`.
- **Images.** Originals are accepted up to 20 MiB and 50 MP, and HEIC/HEIF is
  checked structurally (no new dependency). Through the relay, a `path` given to
  `capture_image` or `capture_file` is read on the client side; chat upload
  folders are allowed. `get_image_original` replies arrive as a local file,
  with a JPEG preview for HEIC on macOS.
- **Writes.** Captures that only add a record accept a stale
  `expected_revision` and apply to the current state. Edits to existing records
  stay strict. Claim saves reuse one Core snapshot per write, instead of
  reloading it for every source check.
- **Worker skill.** New guidance on when to set `effective_from`/`effective_to`.
  New jobs pin the new skill digest; existing jobs keep theirs.
- **Telemetry.** Call timings record the Core build, app and client session.
  Recipe catalog changes verify attributions against the store's people records.

- **MCP reads and diagnostics (local candidate).** Request-local snapshot and
  verification reuse with a concurrent-publication fence; no persistent cache or
  new canonical storage format. Ordinary results are ranked and limited to 20,
  with explicit pagination. Full contract inspection is opt-in. Consumers that
  need every candidate must follow the pagination metadata. Exact full-input
  reads remain available, with a new revision-checked line-passage operation.
- **Evidence framing.** Candidate/no-match and unknown answer sufficiency are
  separate from domain registration. Saved recipe fallback does not establish a
  canonical record; coverage, authorship and original line coordinates survive
  expansion. No saved personal claims are migrated or repaired.
- **Operational metrics.** Content-minimized actual MCP attempts use bounded
  asynchronous local telemetry; usage reports accept the new records. Old logs
  are not rewritten. `GIZMO_REQUEST_METRICS=off` disables this instrumentation.
  See the MCP replay guide for unknown transport/queue fields and shutdown drops.
  No recurring job or external export is installed.

- **Evolution workers.** Adds sealed batches, bounded nested drafting,
  cohort and contextual date evidence, and extraction-coverage reporting.
  Existing jobs keep their original instruction bytes, specification and
  result schema.
- **Before resuming evolution writes.** Upgrade every MCP process using the
  workspace. Sealing a batch, queuing a v4 draft or bootstrapping a nested
  contract can write evolution format 5. Older runtimes reject that format.
  A normal worker action can nominate a v4 draft, so coordinate the upgrade
  before resuming work.
- **Worker handoff.** Restart each connection and verify role and skill SHA-256
  using the [upgrade runbook](REPAIR.md#updating-existing-worker-sessions).
  Verify the build or commit as well as the reported version when comparing
  development builds. Test a fictional assignment and query its results from
  a separate reader before resuming approved live dispatch.
- **Optional desktop dispatch.** The [direct-dispatch pilot](REPAIR.md#optional-direct-dispatch-for-codex-desktop-chats)
  describes how a coordinator can test immediate handoffs between existing
  Codex desktop chats. Upgrading leaves current schedules in place.
- **MCP clients.** Adds SDK tool annotations, capture-receipt recovery and
  original PNG and JPEG handling. Hosted approval persistence and resumption
  and deployed image transport still require qualification. Include the
  private image sidecar in backups once originals are stored.

## 0.9.0.dev8

- Adds separate repair proposal and independent repair-review assignments.
  A reviewer uses `--repair-reviewer` and a different worker ID. Refresh
  that session's instructions before giving it repair work.
- Creating repair work can write evolution format 4. Earlier runtimes reject
  it. Restoring a consistent pre-upgrade copy is the binary rollback path.
- The SQLite reference-first profile has a separate format 4 and [explicit
  upgrade command](README.md#upgrading-an-earlier-pilot-workspace). The Git-backed
  worker instructions do not apply to that store.

## Earlier compatibility boundary

- Beginning with `0.9.0.dev4`, ordinary evolution writes can create format 3.
  Runtimes before dev4 reject it. Preserve a pre-upgrade backup for a binary
  rollback and keep older writers disconnected once the new format is written.
