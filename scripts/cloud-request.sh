#!/usr/bin/env bash
# These short-lived branches carry no inputs. Only dispatch trusted main.
set -euo pipefail

[[ "$GITHUB_REPOSITORY" == terrytyc/Terry-s-immortalwrt && "$GITHUB_REPOSITORY_ID" == 1489333502 ]]
[[ "$GITHUB_EVENT_NAME" == create && "$GITHUB_RUN_ATTEMPT" == 1 && "$GITHUB_ACTOR_ID" == 62924565 ]]
case "$GITHUB_REF" in
  refs/heads/codex-cloud/check-firmware) workflow=check-fixes.yml ;;
  refs/heads/codex-cloud/request-firmware) workflow=build.yml ;;
  *) exit 1 ;;
esac

repo="repos/$GITHUB_REPOSITORY"
report() {
  echo "$1" | tee -a "$GITHUB_STEP_SUMMARY"
}

args=(-f ref=main)
if [[ "$workflow" == build.yml ]]; then
  args+=(-f "inputs[expected_sha]=$GITHUB_SHA")
  # Re-running an old dispatch does not move it onto the first page.
  # Query active states directly, checking running jobs after queued jobs.
  for build in build.yml build-router.yml; do
    runs="$repo/actions/workflows/$build/runs?branch=main&event=workflow_dispatch"
    for state in requested waiting pending queued in_progress; do
      active=$(gh api "$runs&status=$state&per_page=1" \
        --jq 'if .total_count == 0 and .workflow_runs == [] then "idle" else .workflow_runs[0].id end')
      [[ "$active" == idle ]] && continue
      [[ "$active" =~ ^[1-9][0-9]*$ ]] || { echo '::error::Cannot verify active builds'; exit 1; }
      report "已有正式编译运行或排队，本次没有重复提交。https://github.com/$GITHUB_REPOSITORY/actions/runs/$active"
      exit 0
    done
  done
fi

for ref in "${GITHUB_REF#refs/}" heads/main; do
  sha=$(gh api "$repo/git/ref/$ref" --jq .object.sha)
  [[ "$sha" == "$GITHUB_SHA" ]] || { echo '::error::Request or main changed, nothing dispatched'; exit 1; }
done

# A missing response does not mean the request failed. Never retry a POST.
id=$(gh api --method POST "$repo/actions/workflows/$workflow/dispatches" \
  -H 'X-GitHub-Api-Version: 2026-03-10' "${args[@]}" --jq .workflow_run_id)
[[ "$id" =~ ^[1-9][0-9]*$ ]] || { echo '::error::Check Actions before retrying the request'; exit 1; }
report "$workflow · https://github.com/$GITHUB_REPOSITORY/actions/runs/$id"
