# Releasing Gizmo

A release is a version on `main`, a tag `v<version>` on that commit, and a GitHub release with the wheel and
the sdist attached. Only the owner tags and publishes. Nothing is uploaded to a package index: see
[Package index](#package-index).

## Steps

1. **Prepare**, on a branch from current `main`:

   ```sh
   python tools/gizmo_release.py prepare 0.9.0        # --date YYYY-MM-DD if not today
   ```

   This writes the version to `pyproject.toml`, the runtime `VERSION` and `BUILD.json` and the README status
   line, and moves everything under **Unreleased** in `CHANGELOG.md` into a section headed
   `## 0.9.0 (date)`. It changes files only.

2. **Write the release notes** in `docs/releases/<version>.md`: what it is, how to install that tag, the
   highlights and the upgrade notes that matter across the jump. They become the text of the GitHub release.
   Remove any "draft" marking from the first lines.

3. **Check**:

   ```sh
   python tools/gizmo_release.py check
   python -m pip install build && python tools/install_check.py --pipx
   ```

   The first fails unless the version files agree, the changelog has the dated section and nothing under
   Unreleased, and the release notes exist and are not marked as a draft. The second builds the wheel and
   the sdist, checks what is in them, installs each into a new environment, runs `gizmo-core quickstart`,
   and saves and reads back one invented fact as an MCP client.

4. **Open a pull request and merge it** once CI passes. Merging deploys to the local service as any merge
   does.

5. **Tag the merge commit and push the tag** (the owner):

   ```sh
   git switch main && git pull --ff-only
   git tag -a v0.9.0 -m "Gizmo 0.9.0" && git push origin v0.9.0
   ```

   The **Release** workflow (`.github/workflows/release.yml`) then checks that the tag is on `main` and
   matches the version, repeats step 3, and opens a **draft** GitHub release with the wheel, the sdist and
   `SHA256SUMS` attached and the release notes as its text.

6. **Publish the draft** on the repository's Releases page after reading it (the owner). Until then nothing
   is public, and deleting the draft and the tag undoes steps 5 and 6.

After a release, new changelog entries go under **Unreleased** again. The next `prepare` names the next
version.

## Choosing the version

The owner chooses it. The version follows [PEP 440](https://peps.python.org/pep-0440/): `MAJOR.MINOR.PATCH`,
with `rc1` or `.dev1` suffixes for pre-releases. `0.9.0` is prepared in the changelog and was never published,
so the first release can be `0.9.0` itself: `prepare 0.9.0` dates that section and puts the entries under
Unreleased at the top of it.

## Package index

Gizmo is not on PyPI, and `pyproject.toml` carries the classifier `Private :: Do Not Upload`, which makes
PyPI refuse an upload, so one can't happen by accident. Installing from the repository or from the files on
a GitHub release needs no index. Publishing to an index is the owner's decision. It would mean removing that
classifier, registering the project name there, and adding an upload step to the Release workflow (PyPI's
trusted publishing needs no stored token).
