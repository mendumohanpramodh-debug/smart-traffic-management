# PR Triage & Four-Wave Backlog Drain Runbook

This document describes how repository governance, automated PR triage labels, and the four-wave backlog drain work together on `mendumohanpramodh-debug/smart-traffic-management`.

## Governance Baseline

- **Code ownership**: `.github/CODEOWNERS` assigns `@mendumohanpramodh-debug` as default reviewer.
- **Templates**: `.github/PULL_REQUEST_TEMPLATE.md` and `.github/ISSUE_TEMPLATE/` standardize PR review checklists and bug/feature intake.
- **Branch protection**: `scripts/enable_branch_protection.sh` configures `main` to require:
  - Required status checks: `test (3.11)`, `test (3.12)`, `docker` (matching `.github/workflows/ci.yml`)
  - Up-to-date branches before merge (`strict: true`)
  - Dismissed stale reviews on new commits (`dismiss_stale_reviews: true`)
  - At least 1 approving `CODEOWNERS` review (`require_code_owner_reviews: true`, `required_approving_review_count: 1`)
- **Automated PR triage**: `.github/workflows/pr-triage.yml` labels PRs using read-only `contents` and `pull-requests: write` permissions only, without executing untrusted fork code and without auto-merging or auto-closing any PR.

## Automated Triage Label Taxonomy

| Category | Labels | Meaning |
| --- | --- | --- |
| Drain wave | `wave-1-standalone`, `wave-2-retest`, `wave-3-serialized`, `status-draft` | Recommended maintainer review order |
| CI state | `ci-clean`, `ci-unstable`, `ci-pending` | Required CI check status |
| Mergeability | `mergeable-clean`, `conflict-dirty`, `mergeable-unknown` | Merge conflict state against `main` |
| Diff size | `size/xs`, `size/s`, `size/m`, `size/l`, `size/xl` | Total lines added + deleted |
| Hot-file overlap | `hot-file-overlap`, `hot-file/test-api`, `hot-file/test-dashboard-a11y`, `hot-file/dashboard-app`, `hot-file/dashboard-css` | High-contention files requiring serialized merges |
| Subsystem | `area/core`, `area/detection`, `area/signal-control`, `area/dashboard`, `area/tests`, `area/ci-github`, `area/scripts`, `area/docs`, `area/config-deploy` | Affected repository areas |

## Four-Wave Drain Procedure

### Wave 0: Stabilize `main` & Backfill Labels
1. Pause automated PR creation until open non-draft PRs drop below 15.
2. Verify `main` contains `.github/CODEOWNERS`, `.github/PULL_REQUEST_TEMPLATE.md`, `.github/workflows/pr-triage.yml`, `scripts/enable_branch_protection.sh`, and the `signal_control/smart_signal.py` concurrency fix.
3. Activate branch protection on `main`:
   ```bash
   ./scripts/enable_branch_protection.sh --dry-run
   ./scripts/enable_branch_protection.sh
   ```
4. Backfill triage labels across all open pull requests in one pass via **Actions → PR Triage → Run workflow** (or CLI):
   ```bash
   gh workflow run pr-triage.yml -f dry_run=false -f max_prs=0 -f include_drafts=true
   ```

### Wave 1: Drain `CLEAN` Standalone PRs
- Filter: `is:pr is:open label:wave-1-standalone label:ci-clean`
- Review each PR using the `.github/PULL_REQUEST_TEMPLATE.md` checklist and merge cleanly. These PRs do not touch any of the four hot files and pass CI.

### Wave 2: Retest or Close `UNSTABLE` Standalone PRs
- Filter: `is:pr is:open label:wave-2-retest`
- Update branches against stabilized `main` (which includes the `tests/test_concurrency.py` fix), re-run CI, and merge passing PRs or close superseded/invalid ones.

### Wave 3: Serialize Hot-File Overlap Clusters & Conflicting PRs
- Filter: `is:pr is:open label:wave-3-serialized`
- Drain one hot-file cluster at a time to avoid repeated rebase churn:
  1. `label:hot-file/dashboard-css` (`dashboard/static/css/style.css`)
  2. `label:hot-file/dashboard-app` (`dashboard/app.py`)
  3. `label:hot-file/test-dashboard-a11y` (`tests/test_dashboard_accessibility.py`)
  4. `label:hot-file/test-api` (`tests/test_api.py`)
  5. `label:conflict-dirty` (conflicting branches such as PR `#3`)
- Close superseded PRs within each cluster first, then rebase and merge only kept branches sequentially.
