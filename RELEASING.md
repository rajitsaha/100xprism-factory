# Releasing 100xPrism Factory

A release publishes one version to PyPI, GHCR, and npm under the name `100xprism-factory` and creates a GitHub release. Pushing a tag `vX.Y.Z` that points at a commit on `main` runs [`.github/workflows/release.yml`](.github/workflows/release.yml).

## One-time setup

1. **PyPI trusted publishing.** On pypi.org, add a publisher for project `100xprism-factory`: owner `rajitsaha`, repository `100xprism-factory`, workflow `release.yml`, environment `pypi`. No API token is stored.
2. **npm token.** Create an npm granular access token with publish rights for `100xprism-factory` and save it as the repository secret `NPM_TOKEN`.
3. **Environment.** In the repo settings, create the environment `pypi`. Add required reviewers if a human must approve each publish.

The image is pushed to `ghcr.io/rajitsaha/100xprism-factory` with the workflow's own token, so GHCR needs no setup.

## Cut a release

1. Set the same version in `pyproject.toml`, `src/prism_factory/__init__.py`, and `package.json`. `tests/test_packaging.py` fails if they differ.
2. Move the `## [Unreleased]` notes in `CHANGELOG.md` under `## [X.Y.Z] - YYYY-MM-DD`.
3. Run the full test suite, then merge to `main`.
4. Tag the merged commit and push the tag:

   ```bash
   git tag -a vX.Y.Z -m "vX.Y.Z" <merged sha>
   git push origin vX.Y.Z
   ```

The workflow then:

- checks that the tagged commit is on `main` and that the tag matches the version in `pyproject.toml`, and runs the packaging tests;
- builds the wheel and sdist, checks them, and installs the wheel and runs it outside the checkout;
- publishes to PyPI;
- builds and pushes the image to GHCR and runs it, and runs the npm launcher against the new PyPI release before publishing to npm with provenance (it waits up to five minutes for PyPI to serve the new version, asking PyPI again on each try);
- creates the GitHub release with generated notes and the wheel and sdist attached.

Nothing is published unless PyPI succeeds first. The npm package holds only a launcher: it runs the same version from PyPI through `uvx`, or `pipx run` when uv is absent.

## If a publish fails

PyPI and npm never accept the same version twice. If PyPI published and a later job failed, fix the cause and re-run only the failed job from the workflow run. If the code itself must change, bump to the next patch version and tag again.
