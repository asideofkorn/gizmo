# Contributing during the private pilot

Reusable Core development and validation currently happen in the maintained
`openclaw-gizmo/services/gizmo-core` source. Standalone `gizmo` is the reviewed
distribution target. Use the source repository's explicit promotion map to export
into an empty disposable directory, validate the installed package, then review
the allowed delta here. Do not merge private history or copy workspace records,
settings, credentials, traces or private evaluation data. Preserve any local
experiment as a checkpoint and reconcile it into the development source rather
than maintaining two implementations.

Use a feature branch and a pull request for every authorized promotion:

```sh
git switch main
git pull --ff-only
git switch -c feat/short-description
# Make changes, reinstall the package if needed, and test.
git add <specific-files>
git commit -m "Describe the change"
git push -u origin feat/short-description
```

Open a PR targeting `main`. Explain behavior, validation and remaining limitations.
Wait for **Synthetic acceptance / synthetic-acceptance** to pass, then merge the
PR. Keep commits focused and do not commit workspaces, secrets, source documents,
private questions/answer keys, client configuration or model traces.

## Enforcement status

The owner requires feature branches and PR merges to `main`. On 2026-12-04,
GitHub returned HTTP 403 when checking protected-branch support for this private
repository, with a message requiring GitHub Pro or a public repository.
Accordingly, this is currently a contributor/agent rule, not a server-enforced
branch restriction. The repository remains private; no plan purchase is made.

When the hosting plan supports it, protect `main` with required pull requests,
required `synthetic-acceptance` status, resolved conversations, no force pushes
and no deletion. Add reviewer approval requirements when an independent reviewer
is available; an owner cannot approve their own PR.

## Validation and release scope

Install with `python3.12 -m venv .venv` and `.venv/bin/python -m pip install .`.
Run `.venv/bin/python run_tests.py`. Reinstall after changing runtime source.
Tests use fictional data and do not call model providers. Model experiments have
a separate model/role/budget registration requirement in AGENTS.md.

The initial export manifest in `provenance/` describes the import snapshot. It
is historical provenance, not an integrity manifest for future repository edits.
The repository is private and has no selected public license. An open-source
release will require a separate licensing and publication decision.
