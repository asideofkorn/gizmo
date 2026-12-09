# Contributing

Gizmo is developed here. Every change goes through a pull request:

```sh
git switch main && git pull --ff-only
git switch -c short-description
# change, reinstall if src/ changed, test
git add <specific-files>
git commit -m "Describe the change"
git push -u origin short-description
```

Open the pull request against `main`. Describe the behavior change, how you tested it, and
what remains open. Merge once the **CI** workflow passes. It installs the package, runs the
full fictional suite and runs `tools/privacy_check.py`.

## Privacy check

CI checks every tracked file for non-example email addresses, credential shapes, IP
addresses, home-directory paths and unreviewed binary files. Personal names can't be
listed in a shared repository, so that part runs locally: keep a terms file outside the
repository (one private name or phrase per line) and run

```sh
GIZMO_PRIVATE_TERMS=/path/outside/repo/private-terms.txt python tools/privacy_check.py
```

before pushing. Findings show only file, line and rule. A reviewed exception (a fixture
binary, the scrubber's fake credentials) goes in `tools/privacy-allow.json`.

## Enforcement

`main` is protected on GitHub. Every change needs a pull request, the **test** check
must pass on a branch that is up to date with `main`, and conversations must be resolved.
Force pushes and deletion are blocked. The rules apply to the owner too, so no person or
agent can push straight to `main`. Workflow runs from forks wait for the owner's approval.
