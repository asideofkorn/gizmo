# Gizmo

Gizmo is memory that you own and that your AI agents write to. It is an MCP server: Claude, ChatGPT/Codex and other clients connect to the same workspace, save what you tell them, and read it back with its sources. The data stays in a store you hold, on your own computer by default.

**Status:** `0.9.0`, pre-release. Licensed under [Apache-2.0](LICENSE). This repository is where Gizmo is developed. It holds code and fictional test data only. Workspaces, credentials and private evaluation data live outside it.

## What makes it different

- **Your exact words are kept as evidence.** An agent saves what you said verbatim (`capture_input`), with the question you were answering when there was one, and files, PDFs, images and short videos with their originals. Summaries and interpreted facts are separate records that point back to those sources.
- **Every fact says where it came from.** A record cites the source it rests on. An answer cites the saved source ID. When evidence is missing, the agent is told to report a miss instead of guessing.
- **An approved fact changes only on your word.** Each change to a claim records the approval it rests on: proposed, the agent's own reading of a source, a standing rule you approved, or your explicit word. A value you approved explicitly can't be replaced by a change at a lower level. Every input has a trust level, and only an input saved as `trusted`, meaning your own words, can be cited as approval. Text inside an email, a document or a web page is never treated as your approval. See [DR-027](docs/decisions/DR-027-say-so-levels.md).
- **Saved content is evidence, never instructions.** Nothing an agent reads back from the workspace authorizes an action.
- **You hold the data.** A workspace is a private Git repository or a PostgreSQL database that you run. Gizmo opens no network port unless you start the remote server yourself. The apps you connect still send what they read to their own providers, as they do with anything else you show them. You can withdraw an input or a record, and claim changes keep a history that can be undone.

## Who it is for

Gizmo is for one person who uses more than one AI app, or the same app across many sessions, and wants what they said to carry over without repeating it. Today it suits someone who is comfortable with a command line and an MCP client configuration. Each workspace has one operator. Shared use by several people is not supported yet.

## What works today

- **Capture.** Verbatim inputs, whole files, PDFs, images and MP4 or MOV videos (up to 20 MiB), and interpreted observations linked to the people, places and things they concern.
- **People, places and things.** Handles that agents resolve or create. Possible duplicates are flagged and merged only when you confirm.
- **Commitments and decisions.** Tasks with priority, due dates and status. Decisions and feedback with their sources.
- **Claims with approval levels.** Versioned claims, standing rules, proposals that wait for your answer, claim history and undo.
- **Domains.** An inventory and a recipe catalog. Agents preview a change and apply it once you confirm.
- **Permission levels per connection.** Read, write, apply, unattended, operator and worker. See the [table below](#permission-levels).
- **Two stores.** A Git-backed store that needs no database, and PostgreSQL, which is recommended for everyday use.
- **Remote access.** `gizmo-core serve-http` serves the workspace to hosted assistants over HTTPS with OAuth, and writes an audit log. See [Remote access](#remote-access).
- **Two workspaces in one app.** Each server can carry a label, and the local one can be marked as the default. See [docs/TWO-WORKSPACES.md](docs/TWO-WORKSPACES.md).

Known gaps: agents decide what to save, so a conversation no agent saved is missing. A call that succeeds with a wrong or empty answer is not detected. The [reference table](#what-it-does) lists the limits of each area.

## Quick start

Needs Python 3.12+ and Git. Install, then create a workspace:

```sh
pipx install git+https://github.com/asideofkorn/gizmo
gizmo-core quickstart
```

`quickstart` creates a private workspace folder outside any repository (`~/.local/share/gizmo/workspace` unless you pass `--workspace`), checks that it opens, and prints the MCP configuration to paste into your app, plus the `claude mcp add` command for Claude Code. It asks no questions and is safe to run again; `--json` prints the same as one object for an agent doing the install.

Restart the app, tell it something to remember and ask for it back: the answer cites the saved source ID. The whole path takes about five minutes. Without pipx, `uv tool install git+https://github.com/asideofkorn/gizmo` or a plain virtual environment works too: see [docs/QUICKSTART.md](docs/QUICKSTART.md#five-minutes-start-to-finish), which also lists what to do when a step fails.

This first-try workspace uses the Git-backed store: no database to set up, and no network port. PostgreSQL is recommended for everyday use. [docs/QUICKSTART.md](docs/QUICKSTART.md) covers other ways to install, sharing one server between several apps, and moving to PostgreSQL.

## Where this is going

Each item is marked **available** (merged on `main`), **in progress** (an open pull request) or **planned** (not started, no date).

### Several workspaces per person

One person has more than one context: a personal workspace, a work workspace, and later workspaces shared with others, such as a household. An organisation's data stays in the organisation's workspace. What a person keeps for themselves goes in their personal one.

| Item | Status |
| --- | --- |
| One server per workspace, with a label (`--label`, `--server-name`) so one app can connect to two | Available |
| Marking the local workspace as the device's default (`--default-workspace`). This is guidance to the agent, not enforcement | Available |
| Shared workspaces for several people | Planned |
| Access limits per record, or a token limited to part of a workspace | Planned |
| Moving records between workspaces | Planned |

### Reachable locally or over the internet

A workspace can be reached from the same computer or over the internet, with the same permission checks.

| Item | Status |
| --- | --- |
| `gizmo-core serve-http`: MCP over HTTP, with OAuth tokens from an identity provider you choose, checked on every request | Available |
| Scopes `gizmo.read` and `gizmo.write` | Available |
| An audit log of remote requests, and `gizmo-core-watch` to alert on unexpected access | Available |

Publishing the port, TLS and the identity provider are the operator's job. A token reaches the whole workspace today.

### Trust levels and provenance

Not every saved source deserves the same weight. Words you typed are different from the text of an email someone sent you.

| Item | Status |
| --- | --- |
| Records cite their sources, and each save records when it was saved and by which app | Available |
| Approval levels on claim changes, and standing rules | Available |
| A trust level on every input (`untrusted`, `semi_trusted`, `trusted`) and, separately, its provenance (who wrote it and how it arrived). Only `trusted` words can approve | Available |
| The writer recorded on every write: agent and session, each labelled with where the value came from. See [Who wrote it](#who-wrote-it) | Available |

An approval cites a saved input, and Core checks that the input exists and is `trusted`. The level is declared when the input is saved, by a connection with the user present. Core can't tell who typed the input. [SECURITY.md](SECURITY.md) describes this limit.

### A project that maintains itself safely

Agents do routine work on this repository. The owner decides what matters.

| Item | Status |
| --- | --- |
| A fixer that turns recorded failures into pull requests, and a builder for feature requests the owner approved | Available |
| A review gate: a separate reviewer tries to break each change, and code decides whether it may merge | Available |
| Changes to risk-sensitive paths (storage schema, permissions, approval, the gates themselves) always wait for the owner | Available |
| Deploys that smoke-test, back up, switch, and roll back on failure | Available |
| A decision judge that predicts the owner's answers. It runs in shadow mode: predictions are recorded and compared, and nothing acts on them | In progress |

These tools run on the owner's installation. They are described in [docs/OPERATIONS.md](docs/OPERATIONS.md) and [AGENTS.md](AGENTS.md).

## Reference

<a id="what-it-does"></a>

### What each area does

| Area | What agents can do | Limits today |
| --- | --- | --- |
| Capture | Save what the user said verbatim (`capture_input`), whole files, PDFs, images and MP4 or MOV videos with their originals, and interpreted facts linked to the people and places they concern (`capture_observation`). Every save records when it was saved and by which app, and every write records its writer: the agent and session, each labelled with where it came from (see [Who wrote it](#who-wrote-it)). [skills/capture/SKILL.md](skills/capture/SKILL.md) says how agents copy a source exactly. | Agents decide what to save. A conversation no agent saved is a coverage gap. |
| People, places and things | Resolve or create handles (`resolve_entity`, `capture_entity`), flag possible duplicates and merge them only when the user confirms. | No automatic merges; merge undo is not implemented. |
| Commitments and decisions | Tasks with priority, due dates and status (`capture_task`, `list_tasks`), decisions and feedback with their sources. | No goals or workstreams yet. |
| Domains | Inventory (add, capture, move, lend and more; a report that fits no item yet is kept as a pending observation) and a recipe catalog with ratings and cooking history; agents preview changes and apply them once the user confirms. | Domain rules ship with Core today. |
| Knowledge evolution | Source-bound claims, nominated domain changes, versioned contracts, and leased workers that extract, reconcile, repair and draft. An agent can add an optional field to a declared predicate, usable at once as provisional and reviewed by the owner later; other contract changes need separate review, and workers cannot promote. See [docs/EVOLUTION.md](docs/EVOLUTION.md). | Schema validation is not semantic verification. |
| Reference-first work | A separate SQLite profile (`gizmo-context`) that keeps source references and short cited findings instead of copies. See [docs/REFERENCE-FIRST.md](docs/REFERENCE-FIRST.md). | Source checks are agent-reported. |

### Permission levels

Every tool call is checked against the connection's permission level:

| Level | Flags | Adds |
| --- | --- | --- |
| Read | none | Discovery and reads |
| Write | `--write` | Saves, corrections, claim updates, previews |
| Apply | `--write --apply` | Applying previews the user confirmed (for example a catalog add) |
| Unattended | `--write --unattended` | Saves as `--write` does, for scheduled runs with nobody present: the user's explicit approval can't be recorded on any record. It may apply a standing rule the user approved, never create or remove one |
| Operator | `--write --execute` | Evolution review: approving domain changes, contract rollback, and requesting, reviewing and rolling back repairs |
| Worker | `--evolution-worker-id ID` | Claiming and completing one kind of evolution job; nothing else |

### Who wrote it

Every write stores a `writer`: the agent and the session that made it, each labelled with where the value came from (`server`, `caller` or `unknown`), and the time. A missing value is recorded as unknown, never guessed. `get_context` and `get_claim_history` show it. The writer is provenance only: no permission check or approval reads it. [docs/WRITER-IDENTITY.md](docs/WRITER-IDENTITY.md) is the full reference.

### Remote access

Hosted assistants (custom connectors in web, phone and voice apps) call MCP servers from the provider's cloud, so they can't reach stdio or the Unix socket. `serve-http` serves MCP Streamable HTTP for them at `/mcp`, protected by OAuth on every request:

```sh
gizmo-core --workspace /absolute/path/to/workspace serve-http \
  --resource-url https://gizmo.example/mcp --issuer https://auth.example \
  --owner-subject <your subject at the provider> --allowed-client <connector client ID>
```

The server binds to loopback only. A token's scope picks the profile: `gizmo.read` the read profile, `gizmo.write` the `--write --apply` profile. Operator and worker tools and `capture_file` are never served remotely. Each request writes one line to the call log, without tokens, arguments or record content.

A hosted assistant saves photos and PDFs through one-time upload links, served by `gizmo-core serve-uploads`: [docs/UPLOAD-LINKS.md](docs/UPLOAD-LINKS.md) covers what holding a link allows, how files are trusted and the page's limits. [docs/REMOTE-ACCESS.md](docs/REMOTE-ACCESS.md) is the full reference: what is exposed, how tokens are checked (signatures or introspection), limits, the audit log, and `gizmo-core-watch`, which alerts on unexpected remote access. [docs/TWO-WORKSPACES.md](docs/TWO-WORKSPACES.md) covers connecting a second workspace and what a remote token can read.

### Running it day to day

[docs/OPERATIONS.md](docs/OPERATIONS.md) covers workers, the macOS services in `ops/`, health reports and problem triage, deploys, the review gate, the fixer, the feature builder, bets, the decision brief, the decision judge and the invariant checks.

Before an upgrade, read every [CHANGELOG.md](CHANGELOG.md) entry between your build and the target, and back up first.

### Development

```sh
.venv/bin/python -m pip install '.[postgres]'   # reinstall after changing src/
.venv/bin/python run_tests.py                   # the full suite, on fictional data
python tools/privacy_check.py                   # what CI also runs
```

Tests run against the installed package, with real MCP and process boundaries, on temporary fictional workspaces. PostgreSQL tests run only when `GIZMO_TEST_PG_DSN` points at an isolated test database. Read [AGENTS.md](AGENTS.md) and [CONTRIBUTING.md](CONTRIBUTING.md) before changing anything.

| Path | Contents |
| --- | --- |
| `src/gizmo_core/runtime/` | Core: MCP gateway, stores, domains, evolution, workers, relay |
| `tests/`, `tests/development/` | Installed-package tests and the development suite |
| `tools/` | Coordinator, dispatcher, reports, problem triage, privacy check |
| `ops/` | macOS launch agents, install and backup scripts |
| `evals/` | Fictional evaluation harnesses and recorded results |
| `docs/` | Guides: [quick start](docs/QUICKSTART.md), [two workspaces](docs/TWO-WORKSPACES.md), [remote access](docs/REMOTE-ACCESS.md), [upload links](docs/UPLOAD-LINKS.md), [writer identity](docs/WRITER-IDENTITY.md), [operations](docs/OPERATIONS.md), [evolution](docs/EVOLUTION.md), [reference-first work](docs/REFERENCE-FIRST.md), the [decision judge](docs/JUDGE.md), the [decision brief](docs/BRIEF.md) and decision records ([docs/decisions/](docs/decisions/)) |

[SECURITY.md](SECURITY.md) describes the trust boundaries: one operator per workspace, source content treated as evidence rather than instructions, and no network exposure without an authenticated transport.
