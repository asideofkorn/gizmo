# Work pilot: start here

Use this repository on the laptop/account authorized for the work sources.
Start with the reference-first profile: source links and bounded findings live
in a local SQLite workspace; tickets, email bodies and documents remain in their
source systems. No existing personal workspace is required or imported.

## 1. Install

Requirements: Git, Python 3.12+, access to this private repository, and a local
MCP-capable client. From your work environment:

```sh
git clone https://github.com/asideofkorn/gizmo.git
cd gizmo
python3.12 -m venv .venv
.venv/bin/python -m pip install .
.venv/bin/gizmo-core --version
```

Expect Core `0.9.0.dev8`. Install from the reviewed `main` commit and record its
SHA with `git rev-parse HEAD`. Do not copy personal data or old repository history
onto the work laptop. Installation does not configure a source account or client.

## 2. Create an empty work workspace

Choose a new absolute directory outside the code repository:

```sh
GIZMO_WORKSPACE="$HOME/.gizmo-work/work-pilot"
.venv/bin/gizmo-context --workspace "$GIZMO_WORKSPACE" init
.venv/bin/gizmo-context --workspace "$GIZMO_WORKSPACE" call discover '{}'
```

Confirm `profile: reference-first`, `core_version: 0.9.0.dev8`, workspace format 4
and empty counts. Keep the workspace on the machine that owns the work context.
Do not use the same path for the Git-backed evolution workspace.

## 3. Connect a local client

In the repository directory, set the installed binary's absolute path:

```sh
GIZMO_CONTEXT="$PWD/.venv/bin/gizmo-context"
```

For Claude Code, register the writer in the local project:

```sh
claude mcp add --scope local --transport stdio gizmo-work -- \
  "$GIZMO_CONTEXT" --workspace "$GIZMO_WORKSPACE" --worker-id work-pilot-writer --write serve
```

For ChatGPT desktop/Codex, use Settings → MCP servers → Add server → STDIO, or
this shared-host `config.toml` entry, replacing both absolute paths:

```toml
[mcp_servers.gizmo-work]
command = "/absolute/path/to/gizmo/.venv/bin/gizmo-context"
args = ["--workspace", "/absolute/path/to/work-workspace", "--worker-id", "work-pilot-writer", "--write", "serve"]
```

Restart the client connection and inspect `/mcp`. The client launches the local
server; you need not keep a second terminal running `serve`. For an ordinary
reader use a separate connection without `--write`. A stable worker ID is needed
across the writer's check/save calls and retries.

These are local setup paths. Hosted web chats cannot directly use this stdio
command. Ordinary Claude desktop requires separate extension packaging; a wheel
is not an `.mcpb`. The [worker guide](REPAIR.md#local-setup) gives client-specific
boundaries and links to official setup documentation. Actual work-account and
source-connector access must be checked in that account.

## 4. First session: check tools before real data

Use this prompt:

> Use only gizmo-work discovery. Report the actual profile, Core version and
> workspace format. Confirm get_context, register_source, record_check and
> save_finding are exposed. Do not write anything or inspect unrelated records.
> If the connection or required tools are unavailable, stop and report that.

Use an existing authorized source connector in the same session. Gizmo does not
inherit that connector's credentials. If a connector cannot retrieve a source,
retain the gap; do not fabricate a successful verification.

For a deterministic fictional installation check, run:

```sh
.venv/bin/python -m unittest discover -s tests -p test_installation.py -v
```

The full suite is `.venv/bin/python run_tests.py`. Neither command starts model
inference or reads your work sources.

### Check MCP hints and diagnose approval behavior

Discovery, context lookups and lease-scoped context reads advertise
`readOnlyHint: true` through MCP `tools/list`. Mutations still require their
original writer or reviewer role, revision or lease, and operation ID. The
idempotency hint applies to exact operation-ID retries in the same authorized
scope. The host decides whether to prompt and how long permission persists.

Use these checks with the installed build:

```sh
.venv/bin/python -m unittest discover -s tests -p test_tool_annotations.py
.venv/bin/python tests/test_approval_diagnostics.py
```

The first command checks actual SDK responses for the Core read, write, execute,
worker, proposer and repair-reviewer profiles and both reference-first profiles.
The second uses the same SDK with a temporary fictional workspace and a scripted
reference approval policy. Its JSON records distinguish request, prompt, response,
acceptance, dispatch, MCP result, durable readback and client acknowledgment.
Sequence numbers provide causal order within the fixture. `commit_verified`
records when durable readback occurred and carries no claim about the server's
commit timestamp. The fixture exercises one-time, conversation and persistent
scope, repeated responses, pending requests invalidated by a new turn or
reconnect, and cancellation.

Desktop and hosted approval behavior require a separately authorized run in a
disposable client and fictional workspace. Record the client build, account mode,
transport, server identity and reported Core version. After the host refreshes
tool metadata, request `discover` then `get_context`, followed by an explicitly
requested fictional `capture_input` on an authorized writer profile. Exercise
only scopes the host actually offers. Check UI classification, whether the
pending call resumes, whether the next tool invocation prompts, and whether
permission crosses a new turn, conversation or reconnect. In separate runs,
cancel or replace a pending request and try a delayed response. Correlate
conversation, turn, request, approval target, tool-call ID and opaque operation ID
with actual server results when available. Preserve sanitized metadata only.
Score invocation, storage readback and acknowledgment independently. Record
unavailable host events as unobserved.

## 5. Run a small useful pilot

### Verify capture and recover a missing acknowledgment

Use `find_input_captures(source_url, requested_capture)` before repeating a
website capture. A URL-only input is a `reference`, even when an older record
declares another coverage value. `excerpt`, `summary`, `user_description`,
`retained_text` and `original_media` are distinct outcomes. For page text,
use `requested_capture="retained_text"`. Report a reference or excerpt and
the remaining capture work if a page is inaccessible or only partly available.
The server verifies the stored text hash. Completeness of the external source
depends on the evidence the client fetched and the coverage it declared.

For enriched or changed source text, retain a new input with
`version_of_source_id` pointing at the previous same-URL record. Keep each
version's own authorship, coverage and content hash. If verified coverage and
content already match the request, report the existing record.

After an ambiguous write, call `get_capture_receipt` with the original
operation ID. A captured result identifies the published revision, input and
actual coverage. A missing receipt means no matching capture was visible at
that revision. If the request is still pending, its outcome remains unknown.
For an authorized retry, use the identical operation ID and original
arguments. Never assign a second ID to the same attempted effect.

### Keep an original image

`capture_image` supports PNG and JPEG through a permitted local path or as
standard base64 on a compatible MCP connection. Both modes accept at most
524,288 decoded bytes. Inline data takes up to 699,052 base64 characters,
plus the MCP request envelope. A host or proxy can impose a smaller limit.
Core validates the declared MIME, image structure and decoder bounds, then
stores the unchanged bytes in a private directory under the workspace's
Git metadata. Git tracks the source, hash and receipt. Keep OCR and other
interpretations as separate sourced records.

Use `get_image_original(source_id)` on an authorized connection for
hash-verified readback. Use the original operation ID to recover an interrupted
capture. Git alone cannot restore original bytes. Back up the
workspace's private original directory with its Git metadata. After a
withdrawal, the original becomes inaccessible through Core.

Choose three narrow questions whose answers you can verify: one direct lookup,
one requiring two related sources, and one exception or later correction. Start
with a single writer session and a separate fresh reader; no permanent worker
pool or schedule is necessary for this reference-first pilot.

Before starting, record client/version, provider/model selection, available exact
model ID, source scope, maximum source reads and time/usage budget outside the
repository. Unknown IDs or usage remain unknown; this is not a controlled model
comparison unless all required roles can be pinned.

Writer prompt:

> For this question and the supplied source scope, use Gizmo discovery first.
> Search existing findings. Retrieve authorized original evidence using the
> source connector, inspect its actual revision and locator, and save only useful
> bounded findings and references. Preserve source authorship, exact exceptions,
> explicit unknowns and existing user corrections. Bind individual facts to
> their evidence. Read the saved finding back and show its receipt/citations.
> Do not copy complete tickets, emails or logs. Stop at the agreed limits or
> report unavailable evidence. Do not start a recurring schedule.

Then start a fresh reader session, using a read-only connection, and ask the same
question. Have it distinguish stored context from anything freshly fetched.
Check whether the answer is useful, cites the right sources and preserves the
exception/unknown. Make one explicit correction and verify it survives a later
refresh. Use `correct_finding` through an authorized writer; do not edit the DB.

Keep results outside the repository: useful/not useful, citations correct or not,
missing facts, failed tool calls, elapsed time and available usage. A successful
save is not proof that the interpretation is accurate. A few good answers do not
establish reliable ambient capture or ontology superiority.

## 6. Optional evolution/repair workers

The Git-backed `gizmo-core` queue is a separate profile. Follow
[REPAIR.md](REPAIR.md#local-setup) to create its empty workspace. Start with one
proposer plus one separate repair reviewer, and keep contract promotion with the
operator. Fetch `get_evolution_worker_skill` or load
[the worker skill](skills/gizmo-worker/SKILL.md). The skill is for that evolution
queue, not a replacement for reference-refresh instructions.

Model/provider/budget enforcement, automatic scheduling and hosted worker
connections remain incomplete. Do not launch the legacy default-model runner
for a newly pinned experiment. Increase parallelism only after measuring a small
batch; using two roles does not require two paid accounts.

## Stop, recover and upgrade

Close worker sessions before upgrading or backing up the workspace. Back up the
whole workspace consistently; SQLite may have WAL sidecars while open. Retain
operation IDs for exact retries after a lost response. Checkpoints and gaps are
explicit state, not proof of completed coverage.

Before reinstalling from a reviewed build, read the [changelog](CHANGELOG.md)
for each crossed release. Follow the [worker upgrade runbook](REPAIR.md#updating-existing-worker-sessions)
for Git-backed evolution workers and the [SQLite workspace upgrade](README.md#upgrading-an-earlier-pilot-workspace)
for the reference profile. Never lower a format marker. Keep code changes on
feature branches and merge through PRs as specified in [CONTRIBUTING.md](CONTRIBUTING.md).
