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

## Enforcement status

`main` is protected by convention, not by GitHub: branch protection on a private repository
needs a paid plan. When the repository becomes public, protect `main` with required pull
requests, a required **CI** check, no force pushes and no deletion.
