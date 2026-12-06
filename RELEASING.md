# Releasing 100xPrism Factory

A release publishes one version to PyPI and npm under the name `100xprism-factory` and creates a GitHub release. Pushing a tag `vX.Y.Z` on `main` runs [`.github/workflows/release.yml`](.github/workflows/release.yml).

## One-time setup

1. **PyPI trusted publishing.** On pypi.org, add a pending publisher for project `100xprism-factory`: owner `rajitsaha`, repository `100xprism-factory`, workflow `release.yml`, environment `pypi`. No API token is stored.
2. **npm token.** Create an npm granular access token with publish rights for `100xprism-factory` and save it as the repository secret `NPM_TOKEN`. (npm trusted publishing can replace the token later: configure it on npmjs.com for this repo and `release.yml`, then remove the secret.)
3. **Environments.** In the repo settings, create the environments `pypi` and `npm`. Add required reviewers if a human must approve each publish.

## Cut a release

1. Set the version in **both** `src/prism_factory/__init__.py` and `package.json`.
2. Move the `## [Unreleased]` notes in `CHANGELOG.md` under `## [X.Y.Z] - YYYY-MM-DD`.
3. Run `python3 scripts/check_version.py` and the full test suite, then merge to `main`.
4. Tag the merged commit and push the tag:

   ```bash
   git tag -a vX.Y.Z -m "vX.Y.Z" <merged sha>
   git push origin vX.Y.Z
   ```

The workflow then:

- checks that the tag, Python version, npm version, and newest CHANGELOG section agree;
- runs the unit tests, builds the wheel, sdist, and npm tarball, and runs `twine check`;
- installs each artifact into a throwaway home and runs `version` and `install` outside the checkout (`scripts/smoke_install.sh`);
- publishes to PyPI and npm, then creates the GitHub release with the CHANGELOG notes and the artifacts attached.

Only final `X.Y.Z` versions are supported. PyPI and npm spell pre-releases differently, so there is no `-rc` path yet.

## If a publish fails

PyPI and npm never accept the same version twice. If one registry published and the other failed, fix the cause and re-run only the failed job from the workflow run. If the code itself must change, bump to the next patch version and tag again.

## Not in this release

There is no Docker image. Factory drives Claude Code, the GitHub CLI, an OS sandbox, and the host Docker Engine, and installs its skill into `~/.claude`, so it runs on the host. A container image would need the host's Docker socket and Claude configuration mounted and cannot use Seatbelt; revisit it as a Linux runner image if a CI use case appears.
