#!/usr/bin/env bash
# Configure baseline GitHub branch protection on `main` for smart-traffic-management.
#
# Prerequisites:
#   1. Merge PR #31 so `.github/CODEOWNERS` exists on `main`.
#   2. Authenticate GitHub CLI with repository admin permissions (`gh auth status`).
#
# Usage:
#   scripts/enable_branch_protection.sh [--dry-run] [owner/repo] [branch]

set -euo pipefail

DRY_RUN=false
if [[ "${1:-}" == "--dry-run" ]]; then
  DRY_RUN=true
  shift
fi

REPO="${1:-mendumohanpramodh-debug/smart-traffic-management}"
BRANCH="${2:-main}"

PAYLOAD="$(cat <<'EOF'
{
  "required_status_checks": {
    "strict": true,
    "contexts": [
      "test (3.11)",
      "test (3.12)",
      "docker"
    ]
  },
  "enforce_admins": false,
  "required_pull_request_reviews": {
    "dismiss_stale_reviews": true,
    "require_code_owner_reviews": true,
    "required_approving_review_count": 1
  },
  "restrictions": null
}
EOF
)"

if [[ "${DRY_RUN}" == "true" ]]; then
  printf '%s\n' "${PAYLOAD}"
  exit 0
fi

if ! command -v gh >/dev/null 2>&1; then
  echo "error: GitHub CLI (gh) is required to apply branch protection" >&2
  exit 1
fi

echo "Applying branch protection to ${REPO}@${BRANCH}..."
printf '%s\n' "${PAYLOAD}" | gh api \
  --method PUT \
  -H "Accept: application/vnd.github+json" \
  "repos/${REPO}/branches/${BRANCH}/protection" \
  --input -
echo "Branch protection enabled on ${REPO}@${BRANCH}."
