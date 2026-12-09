#!/usr/bin/env bash
set -euo pipefail

reject() {
  printf '::error::%s\n' "$1"
  exit 1
}

[[ "$GITHUB_REF" == refs/heads/main && "$PRIOR_RUN_ID" =~ ^[1-9][0-9]*$ && "$PRIOR_RUN_ID" != "$GITHUB_RUN_ID" ]] \
  || reject 'Supply a previous numeric run ID when dispatching this workflow on main.'
endpoint="repos/$GITHUB_REPOSITORY/actions/runs/$PRIOR_RUN_ID"
run=$(gh api "$endpoint")
prior_sha=$(jq -er --arg repo "$GITHUB_REPOSITORY_ID" --arg id "$PRIOR_RUN_ID" '
  select((.id | tostring) == $id and (.repository.id | tostring) == $repo
    and (.head_repository.id | tostring) == $repo and .event == "workflow_dispatch"
    and .head_branch == "main" and .status == "completed"
    and (.path | split("@")[0]) == ".github/workflows/build.yml")
  | .head_sha | select(test("^[a-f0-9]{40}$"))' <<< "$run") \
  || reject 'The prior run must be a completed manual build from main in this repository.'
git merge-base --is-ancestor "$prior_sha" "$GITHUB_SHA" \
  || reject 'The prior run commit must be an ancestor of the current main commit.'

allowed_changes=(
  ':(exclude,literal).github/workflows/rust.yml'
  ':(exclude,literal).github/workflows/firmware.yml'
  ':(exclude,literal)scripts/build-rust-stage.sh'
  ':(exclude,literal)README.md'
)

# Permit the exact migration from the original checkpoint producer to this import workflow.
# Later workflow changes require a fresh toolchain checkpoint before reuse.
build=.github/workflows/build.yml
toolchain=.github/workflows/toolchain.yml
if [[ "$(git rev-parse "$prior_sha:$build")" == 56e16c966c7ea83389c76d93434794b886364442
   && "$(git rev-parse "$prior_sha:$toolchain")" == 88df22d4b09ce55d55b618560390f74fb71006ac
   && "$(git rev-parse "$GITHUB_SHA:$build")" == 02ff1c0a5faec3a9a36e83134510dfb2f7407b91
   && "$(git rev-parse "$GITHUB_SHA:$toolchain")" == 0b832e57898a2d130cb76afdb268bf7b64eedfa9 ]]; then
  allowed_changes+=(
    ":(exclude,literal)$build"
    ":(exclude,literal)$toolchain"
    ':(exclude,literal)scripts/resolve-toolchain-checkpoint.sh'
  )
fi
git diff --quiet "$prior_sha" "$GITHUB_SHA" -- . "${allowed_changes[@]}" \
  || reject 'Toolchain inputs changed since the requested run. Dispatch without a prior run ID.'

max_attempt=$(jq -er '.run_attempt | select(type == "number" and . >= 1)' <<< "$run")
artifact=$(gh api --paginate --slurp "$endpoint/artifacts?per_page=100" \
  | jq -er --arg id "$PRIOR_RUN_ID" --arg repo "$GITHUB_REPOSITORY_ID" \
      --arg sha "$prior_sha" --argjson max_attempt "$max_attempt" '
      ("^checkpoint-toolchain-" + $id + "-(?<number>[1-9][0-9]*)$") as $name
      | [.[].artifacts[] | select((.name | test($name)) and .expired == false and .size_in_bytes > 0
          and (.id | tostring | test("^[1-9][0-9]*$"))
          and (.workflow_run.id | tostring) == $id
          and (.workflow_run.repository_id | tostring) == $repo
          and (.workflow_run.head_repository_id | tostring) == $repo
          and .workflow_run.head_branch == "main" and .workflow_run.head_sha == $sha
          and ((.digest // "") | test("^sha256:[a-f0-9]{64}$")))
        | .attempt = (.name | capture($name).number | tonumber)
        | select(.attempt <= $max_attempt)] | max_by(.attempt) // empty') \
  || reject 'The prior run has no unexpired toolchain checkpoint with a verified digest.'
attempt=$(jq -r '.attempt' <<< "$artifact")
artifact_id=$(jq -r '.id' <<< "$artifact")
gh api "$endpoint/attempts/$attempt/jobs?per_page=100" \
  | jq -e --arg sha "$prior_sha" '
      any(.jobs[]; .name == "toolchain / toolchain" and .head_sha == $sha
        and .conclusion == "success"
        and any(.steps[]?; .name == "Run ./.github/actions/save-state" and .conclusion == "success"))' >/dev/null \
  || reject 'The checkpoint must come from a successful toolchain job and upload step.'
printf 'run-id=%s\nsha=%s\nartifact-id=%s\n' "$PRIOR_RUN_ID" "$prior_sha" "$artifact_id" >> "$GITHUB_OUTPUT"
printf 'Selected toolchain checkpoint: run %s, attempt %s, commit %s, artifact %s.\n\n' \
  "$PRIOR_RUN_ID" "$attempt" "$prior_sha" "$artifact_id" >> "$GITHUB_STEP_SUMMARY"
