# Release protocol

Release orchestration, surface-walk gating, daily delivery
reporting, and scheduler-liveness checks run centrally in wangzitian0/infra2
(#1588). This repository publishes its container images on `main` pushes and declares its
runtime verification hooks in `runtime-hooks.manifest.json`.

## Image publication

`.github/workflows/ci-required.yml` publishes only images that it has walked (#2171), on a
push to `main` and on a `workflow_dispatch` on `main` with `force_images`:

1. `images_verify` (`app-images-verify.yml` of `infra2-sdk`) builds the three images from
   `docker-compose.app-images.yml`, starts them and walks the route tree against the containers,
   populated and empty. The data-engine check proves only that the image imports its Dagster
   definitions. It also writes `:buildcache`.
2. `required` counts that job with the other jobs. `images_build`
   (`.github/workflows/release-images.yml`) builds and boot-smokes the images there too; it
   pushes nothing.
3. `images_publish` (`app-images-publish.yml`) pushes `:<sha7>` of the walked images when
   `required` succeeded. A tag that exists is not written over.
4. `images_attest` reads each digest from the registry and attests its SBOM, and the build
   provenance when the digest is the image that this run walked. The attestations are in the
   attestation store of GitHub, not in the registry:
   `gh attestation verify oci://ghcr.io/wangzitian0/<image>:<sha7> --repo wangzitian0/truealpha`
   (`--predicate-type https://spdx.dev/Document/v2.3` reads the SBOM).

`:<sha7>` is the only tag of a commit; `:vX.Y.Z` is added by the release tag below. CI writes no
`:sha-<sha7>`, `:ci-sha-<sha7>` or `:latest`; a `:latest` from before #2171 no longer moves.

A commit of `main` can lack `:<sha7>` although `ci-required` passed: the publication itself
failed, or the run was cancelled before it. Re-run the failed jobs: the walked images are kept
for 3 days. A commit that arrived together with a newer one in one push has no run of its own.

## Release tag

The release tag `vX.Y.Z` is cut by `.github/workflows/release-tag.yml`, which calls the shared
workflow `app-release-tag.yml` of `infra2-sdk` (`wangzitian0/infra2-sdk#423`, issue #2140). The
shared workflow picks the newest commit of `main` that has no release tag and whose own newest Preview record passed
(the `delivery-ledger` branch of `infra2`; a record of a later commit never covers an earlier one), points the three `:<sha7>` images at the tag, and then
creates the tag through the API. A tag that a workflow creates with its own token starts no
workflow that runs on a tag push, so the retag is part of the shared workflow. The caller runs every
15 minutes (`schedule`) and on `workflow_dispatch` (`dry_run` is the default there). A tag that a
person pushes gets no images: `ci-required.yml` has no tag trigger and no retag job, so release
through the workflow. Its recovery table is in `docs/app-release-tag.md` of `infra2-sdk`.

## Central release train and `runtime-hooks.manifest.json`

`runtime-hooks.manifest.json` (`schema_version: 3`, `service: "truealpha/app"`)
is the single contract between `truealpha` and the `infra2` release train.
`.github/workflows/ci-python.yml` validates it alongside
`apps/app-web/required-env.manifest.json`, `apps/data-engine/required-env.generated.json`,
and `apps/llm-service/required-env.generated.json` on every CI run via
`python -m infra2_sdk.config check ...`, `EnvironmentManifest.validate_offline()`, and
`python -m infra2_sdk.delivery check-hooks runtime-hooks.manifest.json`.

It lists each check once, with its `needs`, `writes`, `accepts_scale` and `timeout_seconds`. The SDK
maps each check to the cells of the stage grid (`infra2_sdk/data/stages.yaml`), and `infra2` runs
each cell within the `budget_seconds` of that cell in `stages.yaml`. Run
`python -m infra2_sdk.delivery check-hooks runtime-hooks.manifest.json` to print the check-to-cell result.
A check leaves a default cell through `cells.remove` with a reason and an issue.
The hook environment carries `APP_URL`, `APP_VERSION_REF` and `ENVIRONMENT`.
A check `bootstrap` runs under a separate cap (`bootstrap_cap_seconds` in `stages.yaml`) outside the cell budget. It installs no OS package: the `ubuntu-24.04`
runner image holds every library of the Playwright headless shell (#1843).

## Production needs the owner

Owner instruction, 2026-10-06:

> 只有 prod 环境部署需要我批准和在场。其他的事情 agent 都可以自己干，但是需要满足每个 stage 的 checklist（部分是文字描述、部分是 skill、部分是门禁）。

Production promotion needs two things from the owner: approval of the exact
release SHA, and the owner's presence while the promotion runs in `infra2`.
Every other action is the agent's task when the checklist of its stage passes.
This covers merging any PR, including a CI or governance change, and staging
verification. `.github/CODEOWNERS` asks the owner for a review of CI and
governance paths. It is not a merge condition.
