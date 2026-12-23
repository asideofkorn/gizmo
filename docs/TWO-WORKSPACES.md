# Two workspaces from one device

This guide is for using Gizmo on a second computer, such as a work laptop, with two workspaces connected to
the same app at once. For example:

- a **work** workspace stored on the laptop, installed with `gizmo-core quickstart`, and
- a **personal** workspace stored on your own computer, reached over the internet through `serve-http`.

Each server serves exactly one workspace. Nothing copies or moves records between them. Read
[What a remote token reaches](#what-a-remote-token-reaches) before you connect a personal workspace to a
computer someone else manages.

## Name each workspace

Give each server a **label** (`--label`), and in apps that show it, an **MCP server name** (`--server-name`).
Both are set by whoever starts the server. A caller or a token can't set or change them. A label is one word of
at most 32 letters, digits, hyphens or underscores, such as `Work` or `personal`. The server refuses to start
with anything else. A label can't contain spaces or line breaks, so it can't add a sentence to what the agent
reads. A server name has the same rule, up to 64 characters, and defaults to `gizmo-core`.

With a label, the server:

- starts its instructions with "This Gizmo server is the Work workspace (workspace ID …). Every tool on this
  server reads and saves only the Work workspace. If another Gizmo workspace is also connected and it is
  unclear which one something belongs in, ask the user instead of saving it to both." The rest of the
  instructions are unchanged;
- adds `workspace: {label, id, backend, scope}` to `discover`;
- adds `"workspace": "<label>"` to every Core write answer (captures, corrections, task changes, withdrawals).
  The label goes in the answer only, never in the stored receipt, so `get_capture_receipt` doesn't show it.
  Evolution writes (`update_claim`, `correct_claim`) don't add it yet;
- ends every refusal with `(workspace: <label>)`.

Without a label, the instructions, `discover` and every answer are exactly as before.

## Make the local workspace the device's default

On the device, everything from work sources belongs in the work workspace, and the personal workspace gets only
what you explicitly say to save there. To tell the agent so, start the workspace the device serves locally with
**`--default-workspace`** (off unless set). Its instructions then say, after the sentences naming it: "It is the
default workspace on this device: save here by default. If another Gizmo workspace is also connected, save to
that one only when the user explicitly names it. Never copy content from this workspace into another one unless
the user asks for that specific content." These sentences replace the "ask the user" sentence above. `discover`
adds `default_for_device: true` to its `workspace` entry. Without a label, the sentences say "this workspace"
instead of a name.

The remote personal server needs no setting for this: the rule lives on the device's local server.
`serve-http` refuses `--default-workspace`, as do worker profiles.

**This is guidance to the agent, not enforcement.** Nothing stops an agent from saving to the personal workspace
or copying content there. Like the residual below (a write retried on the wrong server is saved there), it
depends on the agent following its instructions, and on you.

## Set up the work laptop

1. Install Gizmo and create the work workspace with a label:

   ```sh
   pipx install git+https://github.com/asideofkorn/gizmo
   gizmo-core quickstart --label Work --default-workspace
   ```

   The configuration it prints starts the server with `--label Work --server-name gizmo-work
   --default-workspace` under an entry named `gizmo-work` (for Claude Code: `claude mcp add --scope user gizmo-work -- …`).
   The work workspace stays on the laptop and is served over stdio. Nothing about it is published, and it opens
   no network port.

2. On your own computer, start the personal workspace's remote server with a label of its own, as in the
   README's [Remote access](../README.md#remote-access):

   ```sh
   gizmo-core --workspace /absolute/path/to/personal --label personal --server-name gizmo-personal \
     serve-http --resource-url https://gizmo.example/mcp --issuer https://auth.example \
     --owner-subject <your subject> --allowed-client <the laptop app's client ID>
   ```

3. On the laptop, add the personal server to the app under a different name, such as `gizmo-personal`, and sign
   in. Ask the agent to call `discover` on each one, and check that each names its own workspace.

The computer serving the personal workspace has to be awake and reachable at the `--resource-url` whenever the
laptop uses it. When it isn't, the personal server's tools fail; the work workspace keeps working.

### One OAuth client per device

Give each device or assistant its own OAuth client at the authorization server, and list each with its own
`--allowed-client` (the option repeats). Then:

- one device can be cut off alone: remove its `--allowed-client` and restart `serve-http`, and its tokens are
  refused (`wrong_client`) while the others keep working. Revoking it at the authorization server works too, but
  with signature checks (the default) a token already issued works until it expires;
- the audit log shows which device made each call: every `remote_request` line carries the token's
  `client_id`.

The server takes the scopes the token carries, and the authorization server grants them. So a device's client
can be limited to `gizmo.read` there today, with no change to Gizmo: its tokens then get only the read tools.
How to restrict a client's scopes depends on the provider; that has not been tried against a live provider.
Read still means the whole workspace (see below).

In Claude Code the two entries' tools appear as `mcp__gizmo-work__…` and `mcp__gizmo-personal__…`. The tool
names and descriptions are the same on both servers. Only the entry name, the server name and the label tell
them apart.

## What each server refuses, and what it doesn't

Tested with two servers connected to one client at once: a Git workspace over stdio and a PostgreSQL workspace
over `serve-http` (`tests/test_two_workspaces.py`).

- **IDs from the other workspace are refused.** A source, record, task or entity ID that isn't in a workspace
  gets a refusal such as "Unknown source in this workspace." Nothing is changed.
- **A revision from the other workspace is refused, plainly where the server can tell.** A change to an
  existing record whose `expected_revision` the server can show isn't in its history is refused with
  "expected_revision is not a revision of this workspace … Do not retry this write here with it". A Git server
  can tell a PostgreSQL revision (`pg:…`) and a commit ID it doesn't have. A PostgreSQL server can tell a Git
  commit ID and a `pg:` revision it never published. When it can't tell, the refusal stays "Workspace revision
  changed."
- **A write retried on the wrong server is saved there.** This is not prevented, and neither is saving to the
  personal workspace against the default-workspace guidance above. Captures don't check
  `expected_revision`. The same operation ID and arguments sent to both servers are accepted by both, and they
  produce the same source ID in each workspace. An observation's record ID is its operation ID. With labels,
  the answer names the workspace that took the write, so the agent or you can notice afterwards and withdraw
  it there (`withdraw_input`, `withdraw_record`). Nothing stops it beforehand.

## What a remote token reaches

Be clear about this before you connect a personal workspace to a computer you don't fully control.

- **A token reaches the whole workspace.** There is no way today to limit a token to some domains, some
  records, or records not marked sensitive.
- **Read-only limits changes, not reading.** A `gizmo.read` token can read every record: all domains, records
  marked `sensitive` (their full text), and original images. "Sensitive" only guides what an agent mentions
  unprompted. A `gizmo.write` token can also save, correct, retire and withdraw records, and apply confirmed
  operations (`execute_operation`).
- **A managed laptop can see what the app sees.** The app keeps the access token (and any refresh token) on the
  laptop. Whoever manages the laptop (device management, security software, backups, support staff) may be able
  to read that token and use it until it expires, or read what the app shows. A network with TLS inspection (a
  proxy that decrypts HTTPS with a certificate the company installs) can read every request and answer,
  including the records. Either way, assume the company can read everything in the personal workspace that the
  token reaches, which is all of it.
- **The agent session holds both.** A work session with company material in its context can also save to the
  personal workspace. Nothing technical keeps company material out of the personal workspace. Only the agent
  following the instructions, and you, do.

A `gizmo.read` token is the most limited option that exists today. It is not safe on a managed laptop: it still
reads everything. If what the personal workspace holds must not be readable by your employer, don't connect it
from a computer your employer manages.

## Not covered

- One server serving two workspaces to one connection, shared workspaces, several people, and per-record
  access.
- Limiting a remote token to some domains or to records not marked sensitive.
- Enforcing which facts go to which workspace. `--default-workspace` is guidance only.
- Preventing a write retried on the wrong server. Labels make it visible afterwards; see above.
