#!/usr/bin/env bash
# Recovery only. The create workflow normally removes its own request immediately.
set -euo pipefail
[[ "$GITHUB_REPOSITORY" == terrytyc/Terry-s-immortalwrt && "$GITHUB_REPOSITORY_ID" == 1489333502 ]]
[[ "$GITHUB_EVENT_NAME" == workflow_run && "$GITHUB_REF" == refs/heads/main && "$GITHUB_RUN_ATTEMPT" == 1 ]]

request=$(jq -r '
  .workflow_run |
  select(.path == ".github/workflows/cloud-request.yml" and .event == "create" and
         .head_repository.id == 1489333502 and .actor.id == 62924565 and .run_attempt == 1 and
         .status == "completed" and (.conclusion == "failure" or .conclusion == "cancelled" or .conclusion == "timed_out") and
         (.head_branch == "codex-cloud/check-firmware" or .head_branch == "codex-cloud/request-firmware") and
         .display_title == ("Codex Cloud · refs/heads/" + .head_branch)) |
  [.id, .head_branch, .head_sha] | @tsv
' "$GITHUB_EVENT_PATH")
[[ -n "$request" ]] || exit 0
read -r id branch sha <<<"$request"
[[ "$id" =~ ^[1-9][0-9]*$ && "$sha" =~ ^[0-9a-f]{40}$ ]]
ref="refs/heads/$branch"
current=$(git ls-remote --heads origin "$ref")
[[ "$current" == "$sha"$'\t'"$ref" ]] || exit 0
git merge-base --is-ancestor "$sha" HEAD || exit 0

# A new request may reuse even the same SHA. A delayed completion must not remove it.
latest=$(gh api "repos/$GITHUB_REPOSITORY/actions/workflows/cloud-request.yml/runs?event=create&branch=$branch&per_page=1" \
  --jq '.workflow_runs[0] | [.id, .run_attempt, .head_sha] | @tsv')
[[ "$latest" == "$id"$'\t1\t'"$sha" ]] || exit 0
git -c credential.helper= -c 'credential.helper=!gh auth git-credential' \
  push --force-with-lease="$ref:$sha" origin ":$ref"
