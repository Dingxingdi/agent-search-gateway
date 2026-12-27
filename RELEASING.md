# Release process

The project uses Semantic Versioning. The release workflow targets GitHub Releases and PyPI with the same wheel and source distribution. Before pushing a release tag or starting a manual run, complete the [publisher setup checklist](docs/maintainers/repository-settings.md#releases). PyPI Trusted Publishing requires a protected `pypi` environment and a matching publisher on PyPI. There is no API-token fallback. Treat the first live upload and installation as pending until independently verified.

## Prepare a release

1. Choose the version and update it in both `pyproject.toml` and `src/agent_search_gateway/__init__.py`. Set `providers.dblp.search_publ[0].extra_body.app` in `config.example.toml` to `agent-search-gateway_` followed by that exact Python version, including any `rcN` or `aN` suffix. Copy the same identifier into the [academic example in README.md](README.md#academic-configuration).
2. Move the relevant `CHANGELOG.md` entries from `Unreleased` into a dated release section.
3. Refresh the lockfile if dependencies or dependency metadata changed:

   ```bash
   uv lock
   ```

4. Run the complete local gate:

   ```bash
   uv sync --locked --all-groups --extra mcp
   uv audit --locked --preview-features audit-command
   uv run --extra mcp ruff format --check src tests scripts
   uv run --extra mcp ruff check .
   uv run --extra mcp mypy src tests scripts
   uv run --extra mcp pytest -v
   uv run --group docs --extra mcp python scripts/build_docs.py
   uv build
   ```

   For the first release with named provider instances, use a major version. Verify the [manual migration](README.md#provider-configuration-migration) against a private copy, including both processing pool examples. Confirm the release template, CLI, daemon and optional MCP server agree on the instances shown by `asg status`. Keep the previous package and its matching configuration together for rollback.

5. Merge the release preparation pull request and verify that the required `verify` check passes on `main`.

## Publish

For the 31 historical targets, follow the [migration runbook](docs/maintainers/20261227-release-and-instance-rollout.md) before any push or dispatch. The six retained tags must never be pushed again. Only the 25 reviewed migration trees may supply new historical tags, with automatic publication disabled in each tree. Neither a tag push nor a normal retry may publish a migration source or target.

Use `release.yml` on protected `main` with the exact target `tag_name`. First select `operation=prepare-history`. After verifying and archiving that run, select `operation=publish-history` with its `prepare_run_id` and `manifest_sha256`. Each request checks both tag objects and peeled commits against the [reviewed mapping](scripts/release_migration/targets.json). A missing or mismatched reference blocks the run. Historical requests and `v0.29.0` are closed by default. Follow the runbook for separate authorization and recovery.

### Prepare and archive a historical release

Preparation has no GitHub Release or PyPI upload step. For retained tags the verifier downloads the original GitHub assets and checks their signed provenance against the release workflow at the original tag and commit. For rebuilt tags a read-only runner checks the frozen source diff, runs that version's tests and builds once. A fresh runner checks the pair against the reviewed target. Only a rebuilt pair goes to the separate attestation job. The manifest identifies both the historical build commit and the workflow commit on `main`.

From the approved control checkout, use the registered private migration directory and the exact successful preparation run ID from [step C](docs/maintainers/20261227-release-and-instance-rollout.md#c--每个目标只投递已封存的字节).

```bash
python -m scripts.release_migration archive-run --root "$M" --tag "$TAG" --run "$RUN_ID"
sha256sum "$M/target/$TAG/manifest.json"
```

This command only reads remote services. It checks the workflow, run, job receipt, immutable artifact IDs, signed provenance and both distributions. It saves the original manifest bytes, proofs and `dist/` under `$M/target/$TAG/` and reads them back before reporting the digest. Match it to the receipt and the local SHA-256 before requesting a separate publication approval. Keep the private copy after Actions artifacts expire. Repeating the command verifies the existing archive without replacing it. If verified bytes are unavailable, stop and follow the recovery procedure in step C.

### Publish a regular release

For a regular release, set `TAG` to the approved version tag, then create and push only that annotated tag.

```bash
git switch main
git pull --ff-only
git tag -a "$TAG" -m "agent-search-gateway $TAG"
git push upstream "refs/tags/$TAG"
```

Use `vX.Y.Z` for a stable release. Release candidates may use `vX.Y.Z-rc.N` with a Python version of `X.Y.ZrcN`. Early prereleases may use `vX.Y.Z-pre.N` with a Python version of `X.Y.ZaN`. The release workflow rejects unsupported tags and tags that do not match both version declarations.

The read-only build checks out the exact tag, verifies its commit, runs the locked checks above and builds one wheel and one sdist. It validates their metadata, records the version, tag commit and filename-to-SHA-256 manifest, and compares the files with PyPI's version-specific JSON and the public GitHub release for the exact tag before uploading the `distributions` artifact. A conflicting hash, unexpected file, malformed response or failed lookup blocks both destinations.

After provenance attestation, two jobs independently download the same artifact and recheck the files against the build manifest and both public destinations.

The GitHub check uses unauthenticated API metadata. It confirms the repository is public before accepting a release lookup that returns `404 Not Found`. Every existing asset must be an expected, uploaded distribution with a matching SHA-256 digest. Missing digests, pagination and rate limits block the run. This check cannot see drafts or private assets. Inspect any unpublished draft left by an interrupted release before retrying. Concurrent changes can still race these checks.

- **GitHub Release** uses `contents: write` to create a release with `--verify-tag` or replace compatible assets with `--clobber`. Prerelease tags are marked automatically.
- **PyPI** uses only `id-token: write` for OIDC. It stages just the missing distributions for the official publisher, leaving matching files in place. If both files match, it skips upload. Either successful path ends with another check that both filenames and SHA-256 digests match on PyPI.

## Recover a partial release

Publication is not atomic. A failure at either destination fails the run. Check both destinations and record what is visible before retrying. A duplicate upload race, failed upload or stale index after upload can leave one or both files public even when verification failed.

| Observed state | Recovery |
| --- | --- |
| GitHub only, or PyPI missing one file | Preserve GitHub assets. Resolve the PyPI error and retry the failed job. It checks the current index and uploads only missing compatible files. |
| PyPI only | Preserve the immutable PyPI files. Repair the GitHub failure and retry with the same verified artifact. |
| Both appear complete but verification failed | Confirm the index has settled, compare both hashes and retry verification through the failed job. Investigate any discrepancy before proceeding. |

For environment approval, OIDC or action policy failures, resolve the [configuration issue](docs/maintainers/repository-settings.md#releases) with an authorized maintainer. Never bypass protection, supply a password or enable `skip-existing`.

For ordinary versions outside the transition, prefer **Re-run failed jobs** on the original Actions run while its verified artifact is retained for **one day**. A manual `workflow_dispatch` from protected `main` with the exact existing `tag_name` rebuilds the distributions. The same version can produce different bytes. Compare against the original manifest and published assets before authorizing a rebuild. A mismatch with either public destination blocks publication, including GitHub asset replacement. If the original compatible bytes cannot be recovered or reproduced, prepare a new version. Never delete remote files, move a release tag or reuse it for another commit.

## After publishing

- Verify GitHub assets and provenance. Compare the wheel and sdist SHA-256 values with the build manifest and the `urls` entries at `https://pypi.org/pypi/agent-search-gateway/<PEP-440-version>/json`.
- Use the [installation matrix](README.md#choose-a-source) to install the exact published PEP 440 version from PyPI both with and without the `[mcp]` extra. For each variant use a temporary home, fresh `UV_TOOL_DIR` and `UV_TOOL_BIN_DIR`, and put the isolated bin directory first on PATH.
- Check `agent-search-gateway --version`, `asg --version` and `asg --help`. Both names should report the published version. Check that `agent-search-gateway-mcp --help` works in the base install and exercise MCP server startup with the extra.
- Run the [version-matched configuration example](README.md#version-matched-configuration) there. Compare the resulting file with the tagged source and confirm a second run preserves local changes. Advertise PyPI availability only after these checks and the distribution verification succeed.
- Confirm the release notes accurately call out breaking changes and security fixes.
- Open a follow-up pull request that restores a fresh `Unreleased` section when necessary.

Do not force-move or reuse a published release tag. Publish a new patch version instead.
