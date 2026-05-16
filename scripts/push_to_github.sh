#!/usr/bin/env bash
# Non-interactive GitHub upload when credentials exist:
#
#   gh auth login          # preferred (once), then run this script
#
# or PAT (classic/fine-grained with repo scope):
#
#   export GITHUB_OWNER=your-github-username
#   export GH_TOKEN=ghp_xxxxxxxx    # or fine-grained token
#   export GITHUB_REPO=btc-predictor # optional; default btc-predictor
#   ./scripts/push_to_github.sh
#
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

REPO="${GITHUB_REPO:-btc-predictor}"
BRANCH="$(git branch --show-current)"
[[ -n "$BRANCH" ]] || { echo "Not on a git branch." >&2; exit 1; }

if command -v gh >/dev/null && gh auth status &>/dev/null; then
  echo "Using authenticated GitHub CLI."
  if git remote get-url origin &>/dev/null 2>&1; then
    git push -u origin "$BRANCH"
  else
    gh repo create "$REPO" --private --source=. --remote=origin --push
  fi
  exit 0
fi

TOKEN="${GH_TOKEN:-${GITHUB_TOKEN:-}}"
OWNER="${GITHUB_OWNER:-}"

if [[ -z "$TOKEN" || -z "$OWNER" ]]; then
  cat >&2 <<'EOF'
No GitHub credentials found.

Do ONE of:
  1) gh auth login
     ./scripts/push_to_github.sh

  2) export GITHUB_OWNER=your-github-username GH_TOKEN=your_pat
     ./scripts/push_to_github.sh
EOF
  exit 1
fi

echo "Ensuring repo exists: ${OWNER}/${REPO}"
HTTP_CODE="$(curl -sS -o /tmp/gh-repo-create.json -w "%{http_code}" -X POST \
  "https://api.github.com/user/repos" \
  -H "Accept: application/vnd.github+json" \
  -H "Authorization: Bearer ${TOKEN}" \
  -d "{\"name\":\"${REPO}\",\"private\":true,\"auto_init\":false}")"

if [[ "$HTTP_CODE" != "201" && "$HTTP_CODE" != "422" ]]; then
  echo "GitHub API error HTTP ${HTTP_CODE}" >&2
  cat /tmp/gh-repo-create.json >&2 || true
  exit 1
fi

GIT_REMOTE_PUBLIC="https://github.com/${OWNER}/${REPO}.git"
GIT_REMOTE_AUTH="https://x-access-token:${TOKEN}@github.com/${OWNER}/${REPO}.git"

git remote remove origin 2>/dev/null || true
git remote add origin "$GIT_REMOTE_AUTH"
git push -u origin "$BRANCH"

git remote set-url origin "$GIT_REMOTE_PUBLIC"
echo "Pushed. Remote reset to token-free URL: ${GIT_REMOTE_PUBLIC}"
