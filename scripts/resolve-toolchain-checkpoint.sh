#!/usr/bin/env bash
set -euo pipefail

reject() {
  printf '::error::%s\n' "$1"
  exit 1
}

stage=${1:-toolchain}
required_attempt=''
case "$stage" in
  toolchain) producer='toolchain / toolchain' ;;
  rust)
    producer='rust / rust'
    required_attempt=${PRIOR_TOOLCHAIN_ATTEMPT:-}
    [[ "$required_attempt" =~ ^[1-9][0-9]*$ ]] \
      || reject 'Rust reuse requires an imported base toolchain from the same run.'
    ;;
  *) reject 'Unsupported checkpoint stage.' ;;
esac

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
  ':(exclude,literal).github/workflows/firmware.yml'
  ':(exclude,literal)scripts/prepare-image-space.sh'
  ':(exclude,literal)README.md'
)
if [[ "$stage" == toolchain ]]; then
  allowed_changes+=(
    ':(exclude,literal).github/workflows/rust.yml'
    ':(exclude,literal)scripts/build-rust-stage.sh'
  )
fi

# Bridge the two known pre-Rust-reuse revisions to this exact set of workflow files.
# All other build inputs must match, including the Rust recipe when reusing Rust.
build=.github/workflows/build.yml
toolchain=.github/workflows/toolchain.yml
rust=.github/workflows/rust.yml
if [[ ( "$prior_sha" == 51d2130f5c75f14b169fa5baa173194d17c9540b
        || ( "$stage" == toolchain && "$prior_sha" == cdea96b0073d8ead2fe537a319702b9d3ac8e575 ) )
   && "$(git rev-parse "$GITHUB_SHA:$build")" == 9a68afb044975a6bba34b23a854349fd372c2d9d
   && "$(git rev-parse "$GITHUB_SHA:$toolchain")" == e973fd9bab806d1f803620343d96a9cd645378c7
   && "$(git rev-parse "$GITHUB_SHA:$rust")" == 2045260a8cd00e976e6c7fa19649dbc95d294c2a ]]; then
  allowed_changes+=(
    ":(exclude,literal)$build"
    ":(exclude,literal)$toolchain"
    ":(exclude,literal)$rust"
    ':(exclude,literal)scripts/resolve-toolchain-checkpoint.sh'
  )
fi
git diff --quiet "$prior_sha" "$GITHUB_SHA" -- . "${allowed_changes[@]}" \
  || reject "$stage checkpoint inputs changed since the requested run. Dispatch without reusing that checkpoint."

max_attempt=$(jq -er '.run_attempt | select(type == "number" and . >= 1)' <<< "$run")
artifact=$(gh api --paginate --slurp "$endpoint/artifacts?per_page=100" \
  | jq -er --arg id "$PRIOR_RUN_ID" --arg repo "$GITHUB_REPOSITORY_ID" \
      --arg sha "$prior_sha" --arg stage "$stage" --arg required_attempt "$required_attempt" \
      --argjson max_attempt "$max_attempt" '
      ("^checkpoint-" + $stage + "-" + $id + "-(?<number>[1-9][0-9]*)$") as $name
      | [.[].artifacts[] | select((.name | test($name)) and .expired == false and .size_in_bytes > 0
          and (.id | tostring | test("^[1-9][0-9]*$"))
          and (.workflow_run.id | tostring) == $id
          and (.workflow_run.repository_id | tostring) == $repo
          and (.workflow_run.head_repository_id | tostring) == $repo
          and .workflow_run.head_branch == "main" and .workflow_run.head_sha == $sha
          and ((.digest // "") | test("^sha256:[a-f0-9]{64}$")))
        | .attempt = (.name | capture($name).number | tonumber)
        | select(.attempt <= $max_attempt and ($required_attempt == "" or (.attempt | tostring) == $required_attempt))]
      | max_by(.attempt) // empty') \
  || reject "The prior run has no unexpired matching $stage checkpoint with a verified digest."
attempt=$(jq -r '.attempt' <<< "$artifact")
artifact_id=$(jq -r '.id' <<< "$artifact")
gh api "$endpoint/attempts/$attempt/jobs?per_page=100" \
  | jq -e --arg sha "$prior_sha" --arg producer "$producer" --arg stage "$stage" '
      any(.jobs[]; .name == $producer and .head_sha == $sha
        and .conclusion == "success"
        and any(.steps[]?; .name == "Run ./.github/actions/save-state" and .conclusion == "success")
        and ($stage != "rust" or any(.steps[]?; .conclusion == "success"
          and (.name == "Compile and install the Rust toolchain" or .name == "Restore and rebind the verified prior Rust checkpoint"))))' >/dev/null \
  || reject "The checkpoint must come from a successful $stage job and upload step."
printf 'run-id=%s\nsha=%s\nartifact-id=%s\nattempt=%s\n' \
  "$PRIOR_RUN_ID" "$prior_sha" "$artifact_id" "$attempt" >> "$GITHUB_OUTPUT"
printf 'Selected %s checkpoint: run %s, attempt %s, commit %s, artifact %s.\n\n' \
  "$stage" "$PRIOR_RUN_ID" "$attempt" "$prior_sha" "$artifact_id" >> "$GITHUB_STEP_SUMMARY"
