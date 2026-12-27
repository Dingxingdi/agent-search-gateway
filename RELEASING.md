# Release process

During [0.x development](docs/public-interface.md#versioning), features and breaking changes increment the minor version. Reset the patch number to zero. Backward-compatible fixes increment the patch version. Document any incompatible changes and the steps to migrate.

The release workflow targets GitHub Releases and PyPI with the same wheel and source distribution. Before pushing a release tag or starting a manual run, complete the [publisher setup checklist](docs/maintainers/repository-settings.md#releases). PyPI Trusted Publishing requires a protected `pypi` environment and a matching publisher on PyPI. There is no API-token fallback. Merging a change does not publish it. Verify each upload and installation independently.

## Prepare a release

1. Choose the version and update it in both `pyproject.toml` and `src/agent_search_gateway/__init__.py`. In `config.example.toml`, find the `[[providers.dblp.instances]]` row with `endpoint = "search_publ"` and `interface = "academic"`. Set its `extra_body.app` to `agent-search-gateway_` followed by that exact Python version, including any `rcN` or `aN` suffix. Copy the same identifier into the [academic example in README.md](README.md#academic-configuration). Keep the [anonymous example](README.md#migrating-dblp-to-v1) free of `app` and verify its separate interval and rate windows.
2. Keep `Unreleased` in `CHANGELOG.md` and give the release its own section. For v0.29.0, keep the notes undated and use GitHub Releases for the actual publication date. The reviewed merge commit must stay unchanged through the transition.
3. Synchronize the project entry in `uv.lock` even when only the version changes. For a version-only update, verify that dependency versions and hashes stay unchanged.

   ```bash
   uv lock
   uv lock --check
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

   Verify the [manual migration](README.md#provider-configuration-migration) against a private copy, including both processing pool examples. Compare enabled and disabled rows with the previous version, including Agent rows with no switch and internal `processing` and `resolve` rows. Run the candidate's doctor on the copy. Confirm the matching CLI and MCP server report the daemon's enabled public rows, including LLM protocol, endpoint and model. Keep the previous package and its matching configuration together for rollback.

5. Merge the release preparation pull request and verify that the required `verify` check passes on `main`.

## Publish

For the 31 historical targets, follow the [migration runbook](docs/maintainers/20261227-release-and-instance-rollout.md) before any push or dispatch. The six retained tags must never be pushed again. Only the 25 reviewed migration trees may supply new historical tags, with automatic publication disabled in each tree. Neither a tag push nor a normal retry may publish a migration source or target.

Use `release.yml` on protected `main` with the exact target `tag_name`. First select `operation=prepare-history`. After verifying and archiving that run, select `operation=publish-history` with its `prepare_run_id` and `manifest_sha256`. Each request checks both tag objects and peeled commits against the [reviewed mapping](scripts/release_migration/targets.json). A missing or mismatched reference blocks the run. Historical requests and `v0.29.0` are closed by default. For steps B–D the maintainer must set the repository variable `ASG_RELEASE_TRANSITION` to `history:<CONTROL_SHA>` with the full 40-character reviewed merge SHA. Stop dispatches, delete the variable and verify its absence. Confirm no runs remain queued, awaiting approval or active before evaluating cleanup. Both this window and step G permit only the first attempt of a run. Reject pending approvals if authorization changes.

### Prepare and archive a historical release

Preparation has no GitHub Release or PyPI upload step. For retained tags the verifier downloads the original GitHub assets and verifies the signed provenance of both files. Five releases were signed at their original tag and commit. For `v0.1.0`, the [original repair run](https://github.com/Dingxingdi/agent-search-gateway/actions/runs/33609939987/attempts/1) signed the tagged source on its first attempt using `release.yml` on `main` at `f650a4599568f274b081a3f298df79d097e05b7e`. Only publication needed a retry. The verifier pins that run, attempt, workflow commit, tag object, source commit, Release, assets and provenance. A mismatch stops preparation.

For rebuilt tags a read-only runner checks the frozen source diff, runs that version's tests and builds once. A fresh runner checks the pair against the reviewed target. Only a rebuilt pair goes to the separate attestation job. The manifest identifies both the historical build commit and the workflow commit on `main`.

From the approved control checkout, use the registered private migration directory and the exact successful preparation run ID from [step C](docs/maintainers/20261227-release-and-instance-rollout.md#c--每个目标只投递已封存的字节).

```bash
python -m scripts.release_migration archive-run --root "$M" --tag "$TAG" --run "$RUN_ID"
sha256sum "$M/target/$TAG/manifest.json"
```

This command only reads remote services. It checks the workflow, run, job receipt, immutable artifact IDs, signed provenance and both distributions. It saves the original manifest bytes, proofs and `dist/` under `$M/target/$TAG/` and reads them back before reporting the digest. Match it to the receipt and the local SHA-256 before requesting a separate publication approval. Keep the private copy after Actions artifacts expire. Repeating the command verifies the existing archive without replacing it. If verified bytes are unavailable, stop and follow the recovery procedure in step C.

Before requesting `publish-history`, exclude other in-flight runs for this target and inspect both destinations, including drafts. Record the approved run ID and the original manifest digest. The read-only publication check repeats the protected-branch and tag checks on current `main`, checks the release queue, and verifies the successful preparation, receipt, artifact IDs, signatures and both file hashes. It transfers just the two distributions. For a retained release it also downloads the current GitHub files and checks the original Release ID and asset identities. The GitHub write job is skipped for all six retained releases. A separate inventory job uses only authenticated GET requests to check for same-tag drafts and compare the original Release ID, both asset IDs and digests. GitHub draft visibility requires `contents: write`. This job has no checkout, downloads no artifacts, and never publishes. A failed or missing inventory check blocks the PyPI job.

### Publish a regular release

**Transition to v0.29.0.** Follow [step G of the migration runbook](docs/maintainers/20261227-release-and-instance-rollout.md#g--正式发布并独立验收-0290). First verify the sealed `final.json` for all 31 historical releases, default installation of `0.28.0`, restored tag protection, closed historical dispatch and the live configuration regression. The `0.28.0` tag belongs to the old configuration. It must never point at the merged candidate. Confirm `verify` succeeded at the reviewed merge commit and `main` still points to it. Only after authorized read-back of `ASG_RELEASE_TRANSITION` as `release:<CONTROL_SHA>` may the maintainer create the annotated tag at that exact commit using `git tag -a v0.29.0 "$CONTROL_SHA" -m 'agent-search-gateway v0.29.0'` and push just `refs/tags/v0.29.0`. If the tag already exists, stop and follow G for recovery. Close the authorization and verify the 32nd release separately.

For later regular releases, set `TAG` to the approved version tag, then create and push only that annotated tag.

```bash
git switch main
git pull --ff-only
git tag -a "$TAG" -m "agent-search-gateway $TAG"
git push upstream "refs/tags/$TAG"
```

Use `vX.Y.Z` for a stable release. Release candidates may use `vX.Y.Z-rc.N` with a Python version of `X.Y.ZrcN`. Early prereleases may use `vX.Y.Z-pre.N` with a Python version of `X.Y.ZaN`. The release workflow rejects unsupported tags and tags that do not match both version declarations.

The read-only build checks out the exact tag, verifies its commit, runs the locked checks above and builds one wheel and one sdist. It validates their metadata, records the version, tag commit and filename-to-SHA-256 manifest, and compares the files with PyPI's version-specific JSON and the public GitHub release for the exact tag before uploading the `distributions` artifact. A conflicting hash, unexpected file, malformed response or failed lookup blocks both destinations.

### Deliver the verified files

For regular releases, the attestation job checks the build manifest before signing. Both publishing jobs download the same artifact by ID and use the verifier embedded in the workflow. They never check out the selected tag or run its scripts.

1. **GitHub Release** uses only `contents: write`. The `stage-github` check compares both destinations and reads the authenticated release catalog, including drafts and subsequent pages. It checks the live tag object and peeled commit against the route outputs before staging. It permits creation with `--verify-tag` only after confirming absence. Creation triggers a fresh staging check before uploading any assets. Prerelease tags are marked automatically. Only missing assets are uploaded, and `verify-github` checks the complete public pair. A draft collision, unknown state, or conflicting file stops publication.
2. **PyPI** requires a verified GitHub pair and approval through the protected `pypi` environment. This job has only `id-token: write` for OIDC. After approval it repeats the live tag, commit and public GitHub file checks. For retained releases it requires both original asset IDs and the original Release ID even when the bytes match. The approver must also recheck for new drafts during an approval hold, since the PyPI job cannot see them. It compares PyPI's exact version and hands only missing files to the pinned official publisher. It skips upload if both files match and verifies the full PyPI release in either case.

## Recover a partial release

Record the outcome at each destination separately. A timeout can occur after a successful upload. Before any retry, check for in-flight runs, drafts, the exact tag, asset IDs, and both sets of downloaded bytes. Wait for pending writes or index updates to settle. Preserve all matching files. Stop on any discrepancy or unresolved request.

For `v0.29.0`, check step G again and restore only `release:<CONTROL_SHA>` for the same approved commit. Start a fresh `workflow_dispatch` on protected `main` with `operation=normal` and `tag_name=v0.29.0`. Never rerun the old jobs or push the tag again. The route reads the first attempt of each candidate run at that commit. The attestation step name records the candidate receipt with the tag object ID and SHA-256 of the sorted, compact JSON filename-to-digest manifest. For a retry, the workflow checks all receipts for agreement, then looks for an unexpired `distributions` artifact among those builds, newest first. It skips missing or expired copies and downloads the selected archive by run and artifact ID. It checks both files against the original manifest digest before attestation, even if only one file reached a public index. Each verified v0.29.0 pair is retained for 30 days, subject to repository limits. Stop if no copy remains available, the inventory is incomplete, receipts conflict or bytes have changed. A fresh build is allowed only if no build succeeded and neither destination has candidate files. Close and verify the authorization again after recovery.

For historical targets, use a fresh approved `publish-history` dispatch from protected `main` with the original preparation run ID and manifest digest. Never rerun an old write job. If both preparation artifacts have expired, the read-only check can recover a complete pair from the original GitHub release or, for rebuilt versions, from PyPI or GitHub. The pair ID and digest from the preparation receipt, signatures and reconstructed manifest digest must all match. If neither endpoint has a complete rebuilt pair, follow [step C](docs/maintainers/20261227-release-and-instance-rollout.md#c--每个目标只投递已封存的字节) to revalidate the saved originals. Only after both files are approved for public release and made available by the authorized maintainer at the Git blob IDs recorded in the original receipt, set `recover_archive=true`. This optional read-only recovery accepts no download URL or caller-supplied object ID. It repeats the signature and exact manifest checks before handoff. Stop if any evidence is missing or inconsistent.

| Observed state | Recovery |
| --- | --- |
| GitHub only, or PyPI missing one file | Preserve GitHub assets. Resolve the PyPI error and use the applicable recovery path to stage only the missing files. |
| PyPI only | Preserve the immutable PyPI files. Repair the GitHub failure and retry with the same verified artifact. |
| Both appear complete but verification failed | Confirm the index has settled, compare both hashes and verify both destinations independently. Investigate any discrepancy before proceeding. |

For environment approval, OIDC or action policy failures, resolve the [configuration issue](docs/maintainers/repository-settings.md#releases) with an authorized maintainer. Never bypass protection, supply a password or enable `skip-existing`.

For ordinary versions outside the transition, prefer **Re-run failed jobs** on the original Actions run while its verified artifact is retained for **one day**. A manual `workflow_dispatch` from protected `main` with the exact existing `tag_name` rebuilds the distributions. The same version can produce different bytes. Compare against the original manifest and published assets before authorizing a rebuild. A mismatch with either public destination blocks publication. If the original compatible bytes cannot be recovered or reproduced, prepare a new version. Never delete remote files, move a release tag or reuse it for another commit.

## After publishing

- Verify GitHub assets and provenance. Compare the wheel and sdist SHA-256 values with the build manifest and the `urls` entries at `https://pypi.org/pypi/agent-search-gateway/<PEP-440-version>/json`.
- Use the [installation matrix](README.md#choose-a-source) to install the exact published PEP 440 version from PyPI both with and without the `[mcp]` extra. For each variant use a temporary home, fresh `UV_TOOL_DIR` and `UV_TOOL_BIN_DIR`, and put the isolated bin directory first on PATH.
- Check `agent-search-gateway --version`, `asg --version` and `asg --help`. Both names should report the published version. Check that `agent-search-gateway-mcp --help` works in the base install and exercise MCP server startup with the extra.
- Run the [version-matched configuration example](README.md#version-matched-configuration) there. Compare the resulting file with the tagged source and confirm a second run preserves local changes. Advertise PyPI availability only after these checks and the distribution verification succeed.
- Confirm the release notes accurately call out breaking changes and security fixes.
- Open a follow-up pull request that restores a fresh `Unreleased` section when necessary.

Do not force-move or reuse a published release tag. Publish a new patch version instead.
