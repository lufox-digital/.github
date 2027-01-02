# Reusable Container Workflows

Org-wide reusable workflows for container repos (Dockerfile-based deliverables
published to ghcr.io). All workflows are versioned by their location in
`lufox-digital/.github` and referenced by callers with `@main`.

Consumer repos: [snipe-it-docker-compose-stack](https://github.com/lufox-digital/snipe-it-docker-compose-stack),
[phpbu-docker](https://github.com/lufox-digital/phpbu-docker), more to follow.

## Workflows

| Workflow | Purpose | Status |
| -------- | ------- | ------ |
| [`build-container.yml`](../.github/workflows/build-container.yml) | Multi-arch buildx + ghcr push + Trivy + cosign + SLSA provenance | Pre-existing |
| [`lint-container.yml`](../.github/workflows/lint-container.yml) | Dockerfile lint (hadolint) + optional shellcheck on shipped scripts | New |
| [`security-container.yml`](../.github/workflows/security-container.yml) | Post-build Trivy scan against a published image tag, SARIF upload | New |
| [`smoke-test-container.yml`](../.github/workflows/smoke-test-container.yml) | Build locally + run container-structure-test | New |
| [`scorecard.yml`](../.github/workflows/scorecard.yml) | OpenSSF Scorecard | Pre-existing |
| [`ghcr-retention.yml`](../.github/workflows/ghcr-retention.yml) | GHCR tag retention / cleanup | Pre-existing |
| [`betterleaks.yml`](../.github/workflows/betterleaks.yml) | Secret scanning | Pre-existing (was `gitleaks.yml`) |
| [`lint-workflows.yml`](../.github/workflows/lint-workflows.yml) | actionlint | Pre-existing |
| [`lint-yaml.yml`](../.github/workflows/lint-yaml.yml) | yamllint | Pre-existing |
| [`auto-merge-deps.yml`](../.github/workflows/auto-merge-deps.yml) | Auto-merge Renovate / Dependabot | Pre-existing |

## Caller patterns

Each reusable workflow's header block documents its inputs and a copy-pasteable
caller snippet. The short version:

### Minimal container repo

```yaml
# .github/workflows/lint.yml
name: lint
on:
  push: { branches: [main] }
  pull_request: { branches: [main] }
permissions: { contents: read }
jobs:
  container:
    uses: lufox-digital/.github/.github/workflows/lint-container.yml@main
    with:
      shell-scandirs: ./bin ./rootfs/usr/local/bin
  workflows:
    uses: lufox-digital/.github/.github/workflows/lint-workflows.yml@main
  yaml:
    uses: lufox-digital/.github/.github/workflows/lint-yaml.yml@main
```

```yaml
# .github/workflows/smoke-test.yml
name: smoke-test
on:
  pull_request: { branches: [main] }
  push: { branches: [main] }
permissions: { contents: read }
jobs:
  smoke:
    uses: lufox-digital/.github/.github/workflows/smoke-test-container.yml@main
    with:
      image-tag: my-app:test
      target: runtime
      cst-config-path: tests/container-structure-test.yaml
```

### Post-build security scan with matrix fan-out

`security-container.yml` declares its own job-level `permissions:`
(`security-events: write` for SARIF upload, `packages: read` for GHCR
pulls, `contents: read` for checkout). The caller's top-level
`permissions:` block applies only to OTHER jobs in the same workflow —
keep it `contents: read` and let the reusable handle its needs.

```yaml
# .github/workflows/security.yml
name: security
on:
  workflow_run:
    workflows: [build]
    types: [completed]
    branches: [main]
  schedule:
    - cron: '0 6 * * *'
permissions: { contents: read }
jobs:
  trivy:
    if: ${{ github.event_name != 'workflow_run' || github.event.workflow_run.conclusion == 'success' }}
    strategy:
      fail-fast: false
      matrix:
        tag: [latest, rolling]
    uses: lufox-digital/.github/.github/workflows/security-container.yml@main
    with:
      image-ref: ghcr.io/${{ github.repository_owner }}/my-app:${{ matrix.tag }}
      sarif-category: trivy-${{ matrix.tag }}
```

## What an image scan reports

Every image scan (`build-container.yml`, `build-container-bake.yml`, `release-go-app.yml` and, by
default, `security-container.yml`) reports only findings that an update can repair, and only the
severities of its severity input. A finding without a repair from the vendor gives the repository
nothing to do; the first scan after the vendor publishes one reports it.

Each scan also writes a report with every vulnerability, in every severity and also without a repair.
It is the artifact `trivy-all-findings-…` of the workflow run and stays for 30 days. Findings about
secrets and about the configuration are not in it, they stand in code scanning only. The configuration
of the image is not in it either, because build arguments can stand there.

`build-container-bake.yml` scans each image that it builds. The first image, in the order of the
image names, has the empty code scanning category, the further ones have `container-scan-2`,
`container-scan-3` and so on.

## What stays in the caller

The reusable workflows deliberately do NOT cover these pieces — they need
caller-specific bootstrap and don't generalise cleanly:

- `docker compose config` validation with placeholder `.env` substitution
  (needs app-specific `.env.example` shape).
- `docker compose up -d --wait` + HTTP probe (needs known route + healthcheck
  semantics).
- Initialisation-script idempotency tests (needs caller's `init.sh` contract).
- `osv-scanner` against language lockfiles inside the image (needs lockfile
  path + language; varies per stack).
- Multi-track / multi-composer-mode build matrices (caller defines the matrix
  axes and tag schemes; `build-container.yml` handles a single `ref` per call).

## Conventions

- SPDX `MIT` header + `Copyright (c) 2026 Lufox Digital GmbH` on every
  workflow file.
- All third-party actions SHA-pinned with a trailing `# vX.Y.Z` comment;
  Renovate updates them.
- `harden-runner` (egress audit) as the first step in every job.
- `permissions:` enumerated per job — never `read-all` (SonarCloud S8234).
- `${{ ... }}` interpolation passes through `env:` to `run:` blocks
  (SonarCloud S7630, shell-injection hardening).
- `persist-credentials: false` on every `actions/checkout`.
- Caller passes secrets by name (`secrets: { GHCR_TOKEN: ${{ secrets.GITHUB_TOKEN }} }`),
  never `secrets: inherit`.
