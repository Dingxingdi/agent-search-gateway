# Repository settings for maintainers

Several open-source safeguards live in GitHub settings rather than the Git tree. Apply and periodically review this checklist with repository administrator access.

## Open-source security and public-surface audit record

The open-source readiness audit performed and refreshed on 2026-09-02 used a snapshot taken immediately after pull request #68 merged (`main` at `a10228e`) and covered:

- the complete remote Git history with TruffleHog 3.97.1, plus a redacting structural scan of all 74 commit snapshots reachable in the local audit clone;
- all 68 available issue and pull-request records, 119 issue comments, 132 review comments, and 123 review summaries, with every paginated API page included;
- all 82 available GitHub Actions run logs, comprising 1,250 extracted log files;
- both unexpired Actions artifacts, comprising four top-level files and 314 recursively extracted package files; and
- the `v0.1.0` GitHub Release, its release text, and both attached assets, comprising 157 extracted package files.

No credential requiring remediation was found. The complete-remote-history scan produced 12 unverified URI-detector findings and zero verified findings; the redacting 74-snapshot scan found no credential-bearing HTTP URL outside reserved example domains. Across 46,511,907 bytes of refreshed public-surface material, TruffleHog examined 5,021 chunks and reported four unverified URI findings, zero verified findings, and zero non-URI findings. A separate structural scan examined 15,237 URL occurrences across 1,883 text files, including 387 URLs with user information, and confirmed that every one used a reserved example domain, an explicit scanner test sentinel, or a redacted CI placeholder.

The repository setting allowed a Wiki, but the corresponding Wiki Git repository did not exist, so there were no Wiki pages or revisions to inspect. The unused Wiki and Projects entry points were disabled on 2026-09-03.

A technical scan cannot prove that the project never handled customer-confidential material or real credentials. The repository owner must make that determination. If real secrets or confidential data ever entered a commit, issue, pull request, log, artifact, release, or Wiki revision, rotate credentials and prefer a new clean repository while archiving the old one privately.

## Provenance and licensing audit

Git history contains two author identities, `Dingxingdi-coder` and `Dingxingdi`, and no co-author or sign-off trailers. The repository owner must confirm that both identities are controlled by the owner and that the owner has the right to publish every historical contribution.

No Git submodules, Git LFS pointer files, or reachable Git blobs larger than 1 MiB were found. The Contributor Covenant attribution remains in `CODE_OF_CONDUCT.md`.

The runtime dependency chain uses BSD-3-Clause, MIT, and MPL-2.0 licenses. Those licenses are compatible with distributing this project under its existing MIT license; dependency notices and source obligations remain governed by each dependency's own distribution.

## Repository metadata

Configuration in this section was verified through the GitHub API on 2026-09-03.

- [x] Set the description to: `Local daemon and CLI for aggregated web and academic search plus admitted-URL fetching.`
- [x] Add the `agent-search`, `academic-search`, `cli`, `llm`, `python`, `search`, `unix-socket`, and `web-search` topics.
- [x] Set the website field to `https://dingxingdi.github.io/agent-search-gateway/`.
- [x] Keep Issues enabled.
- [x] Disable unused Projects and Wiki entry points.
- [x] Enable automatic deletion of head branches after merge.
- [x] Disable merge commits while retaining squash and rebase merges.

## Security and dependency settings

- [x] Enable private vulnerability reporting.
- [x] Enable the dependency graph, Dependabot alerts, and Dependabot security updates.
- [x] Enable GitHub secret scanning and push protection.
- [x] Enable CodeQL default setup for GitHub Actions workflows and Python, and verify its initial analysis succeeds.
- [x] Confirm that repository, Dependabot, Codespaces, and `github-pages` environment secret stores contain no secrets, and that the repository has no deploy keys or webhooks.
- [ ] Review installed GitHub Apps and personal fine-grained tokens in the GitHub account settings; the authenticated OAuth CLI token cannot enumerate those account-level grants.
- [x] Set the default `GITHUB_TOKEN` permission to read-only and prevent GitHub Actions from approving pull requests.
- [x] Restrict Actions to GitHub-owned actions plus `astral-sh/setup-uv` and `trufflesecurity/trufflehog`, and require every action reference to use a full commit SHA. The release publisher needs the additional approval below.

The checked-in Dependabot configuration handles routine uv and GitHub Actions version updates. Repository-level alerts and automated security updates are enabled. The CI workflow also audits the locked dependency graph.

The CI workflow runs TruffleHog for verified and unknown non-URI detections. Because the repository deliberately contains credential-shaped URLs on reserved example domains, a separate redacting scanner checks URI userinfo across affected commit snapshots and rejects every non-example hostname.

## Documentation publishing

- [x] Enable GitHub Pages and select **GitHub Actions** as the build and deployment source.
- [x] Run the `documentation` workflow and verify the landing page and generated Python reference.
- [x] Set `[project.urls].Documentation` and the README documentation link to the Pages URL.
- [x] Restrict the `github-pages` environment deployment branch policy to `main`.

The workflow probes whether Pages is enabled before attempting deployment. Documentation has a mandatory build check in CI, and successful default-branch runs deploy the generated site through the branch-restricted `github-pages` environment.

## Default-branch rules

The active `Protect main` ruleset has these controls:

- [x] Require changes through pull requests.
- [x] Require the `verify` status check.
- [x] Require the branch to be up to date before merge.
- [x] Block force pushes and branch deletion.
- [x] Require conversation resolution.
- [x] Require linear history and allow only squash or rebase merges.
- [x] Apply the ruleset to administrators with no permanent bypass actors. In an emergency, an administrator must explicitly disable or edit the ruleset, leaving an auditable settings change.

For a single-maintainer repository, the ruleset requires zero mandatory approving reviews so the maintainer is not deadlocked. Raise the requirement when another active maintainer can provide independent review. Keep the `verify` check name stable because the workflow deliberately exposes it as the branch-protection aggregation check.

## Releases

- [x] Merge the open-source readiness pull request and verify `main` CI.
- [x] Review `CHANGELOG.md` and create the first annotated `v0.1.0` tag.
- [x] Confirm that the release workflow attaches the wheel, source distribution, and build-provenance attestations.

### Historical release controls

Before authorizing the [migration](20261227-release-and-instance-rollout.md), verify protection of `main`, release tags and the `pypi` environment. Inspect the workflow on every new historical tag before pushing it. Keep automatic publication disabled in each rebuilt tree. Leave the six existing tags untouched. Check that tag deletion cannot launch a build.

Only dispatch `prepare-history` and `publish-history` from protected `main`. Restrict management of the repository Actions variable `ASG_RELEASE_TRANSITION` to authorized maintainers. Leave it unset outside the approved windows. Use `history:<CONTROL_SHA>` for migration with the full reviewed merge SHA. Confirm the setting and current workflow commit before each dispatch. Clear the setting, read it back and check for queued, running and pending approval jobs before cleanup. This variable grants no permissions and replaces no deployment approvals.

After step F has sealed the historical results, follow step G to authorize only the protected annotated tag `v0.29.0` with `release:<CONTROL_SHA>`. Use the same full 40-character merge SHA as in step B. Never use an organization or environment override for this repository variable. Delete the variable after delivery, confirm its absence and rule out queued runs, pending approvals and active jobs. Keep the historical window closed.

Both stages permit only the first attempt of each run, including attestation and publication after approval. The read-only route needs `actions: read` to verify original candidate build records. Preserve the first attempt's job and step records during recovery. Confirm that the `pypi` reviewers check the stage and commit again before approval. Reject stale approvals and recover by fresh dispatch from protected `main` as described in [RELEASING.md](../../RELEASING.md#recover-a-partial-release).

For retained historical releases, confirm the fixed `Inspect retained release catalog` job can see drafts. This job uses `contents: write` only for draft visibility. It must perform only authenticated GET requests with the embedded verifier, without checkout or other actions. Confirm no new same-tag draft exists at approval time. The separate `pypi` job still has only `id-token: write` and rechecks the public tag and asset identities after approval.

### Temporary tag deletion during historical cleanup

Follow [rollout step E](20261227-release-and-instance-rollout.md) only after the old Release IDs are verified absent. Before pinning protection, check that the live policy can express the exception. The supported change adds the independently verified repository administrator role only to active, repository-owned, deletion-only rulesets with no other bypass actors. Their literal `refs/tags/...` includes must partition the remaining old tags exactly, with no excludes. One rule per tag permits any partial restart. A rule that also covers completed tags blocks that restart. Keep separate creation and update controls, parent rules and branch protection unchanged. An overlapping deletion restriction or an unsupported scope stops cleanup. Never disable a ruleset or grant a broad bypass to make the check pass.

Use `cleanup.tag_window` only with an authorized operator and an independently authorized, tested recovery service. Both adapters must read complete, current rules including inherited rules in the same projection as `ledger.rules_fingerprint`, supply the live revision and verify the administrator role ID on site. Require bounded, conditional writes that reject stale revisions and fence late grants after disconnection or expiry. Pass a spawnable recovery adapter that can reconnect independently without storing credentials in the migration directory. Without those capabilities, keep the tags protected and report the blocker.

Before the grant, rehearse recovery in isolation. Confirm the separate observer reads the sealed intent and inverse in `rules/<run>/` and can revoke the exception while the writer is unavailable. Verify the actual effective read-back and restoration receipt against the original protection. Any discrepancy requires immediate administrator review before further writes.

### Activate PyPI Trusted Publishing

Complete these steps **before the first release tag push or manual publishing run** with this workflow. The repository changes alone do not configure the accounts.

- [ ] Confirm availability and authorized ownership of `agent-search-gateway` on PyPI. On 2026-12-14 the public project and version `7.1.0` JSON endpoints returned 404. Those responses establish neither name availability nor ownership.
- [ ] Protect release tags against unauthorized creation, updates and deletion. Restrict changes to release workflows through protected `main` and review the workflow in the exact tagged commit.
- [ ] Create and protect the [GitHub environment](https://docs.github.com/en/actions/how-tos/deploy/configure-and-manage-deployments/manage-environments) named `pypi` in advance. GitHub can automatically create a missing environment without protection rules. Permit only release tags (`v*.*.*`) and the protected branch `main` for authorized manual retries. Configure deployment approvals appropriate to the maintainer team.
- [ ] Add the reviewed `pypa/gh-action-pypi-publish@7245906fb61fa33a13554f9d5fb856fe61758086` (v1.14.3) to the Actions allowlist while retaining full-SHA enforcement. The [publisher](https://github.com/pypa/gh-action-pypi-publish/tree/7245906fb61fa33a13554f9d5fb856fe61758086) generates a Docker action using a commit-tagged GHCR image. The workflow pin covers the action source, and the image is referenced by tag.
- [ ] Configure a [Trusted Publisher](https://docs.pypi.org/trusted-publishers/adding-a-publisher/) for the existing project. If it does not exist, configure a [Pending Publisher](https://docs.pypi.org/trusted-publishers/creating-a-project-through-oidc/) for the first upload. Use these exact values.

| PyPI setting | Value |
| --- | --- |
| Project | `agent-search-gateway` |
| GitHub owner | `Dingxingdi` |
| Repository | `agent-search-gateway` |
| Workflow filename | `release.yml` |
| Environment | `pypi` |

Keep the publisher job limited to `id-token: write`. Never store a PyPI API token or password. An approval hold blocks publishing and a rejected OIDC exchange fails upload. Correct configuration through authorized controls and follow the [partial release procedure](../../RELEASING.md#recover-a-partial-release). Confirm both published files, attestations and clean installs after the first authorized release. Follow the [post-publication checks](../../RELEASING.md#after-publishing) for each release before recommending PyPI installation, including the exact-tag configuration check.

## Periodic review

Repeat the secret and public-surface audit before major publicity, ownership transfer, or a security-sensitive release. Review branch rules, collaborators, bots, tokens, environments, and release permissions at least twice a year.
