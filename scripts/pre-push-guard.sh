#!/usr/bin/env bash
# Free-tier push guard: block direct pushes to the default branch.
# Private repos on GitHub's free plan cannot use branch protection/rulesets
# (403: Pro or public required), so this hook is the client-side enforcement.
# Server-side backstop: .github/workflows/ci-enforcement.yml audits weekly
# and flags direct pushes in the [ci-health] issue.
#
# Install (once per clone):  cp scripts/pre-push-guard.sh .git/hooks/pre-push && chmod +x .git/hooks/pre-push
# Bypass a deliberate direct push:  ALLOW_DIRECT_PUSH=1 git push
set -u

branch="$(git rev-parse --abbrev-ref HEAD)"
default_branch="${DEFAULT_BRANCH:-main}"
# hermes-modulator's default branch is master; this repo sets it below via env fallback.
if git remote show origin 2>/dev/null | grep -q 'HEAD branch: master'; then
  default_branch="master"
fi

if [ "$branch" = "$default_branch" ] && [ "${ALLOW_DIRECT_PUSH:-}" != "1" ]; then
  cat >&2 <<EOF
ERROR: direct pushes to $default_branch are blocked (free-tier enforcement).

This repo is private on GitHub's free plan, so server-side branch
protection is unavailable. Use a branch + PR instead:

  git checkout -b <branch>
  # ... work, commit ...
  git push -u origin <branch>
  gh pr create

Deliberate bypass (e.g. pushing the CI setup itself):
  ALLOW_DIRECT_PUSH=1 git push
EOF
  exit 1
fi
exit 0
