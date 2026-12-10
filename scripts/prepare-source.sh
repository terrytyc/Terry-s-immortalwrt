#!/usr/bin/env bash
set -euo pipefail

if [[ $# != 1 || $1 != /* ]]; then
    printf 'Usage: %s /absolute/path/to/empty-source-directory\n' "$0" >&2
    exit 2
fi

downloads=https://downloads.immortalwrt.org
release=$(curl --fail --silent --show-error --location --retry 3 "$downloads/.versions.json" \
    | jq -er '.stable_version | strings | select(test("^[0-9]+\\.[0-9]+\\.[0-9]+$"))')
release_tag="v$release"
core_url=https://github.com/immortalwrt/immortalwrt.git

mkdir -p "$1"
cd "$1"
if [[ -n $(find . -maxdepth 1 -mindepth 1 -print -quit) ]]; then
    printf 'Source directory must be empty: %s\n' "$PWD" >&2
    exit 2
fi

curl --fail --silent --show-error --location --retry 3 \
    "$downloads/releases/$release/packages/x86_64/feeds.conf" \
    --output stable-apk-feeds.conf

declare -A feed_urls=(
    [base]="$core_url"
    [packages]=https://github.com/immortalwrt/packages.git
    [luci]=https://github.com/immortalwrt/luci.git
    [routing]=https://github.com/openwrt/routing.git
    [telephony]=https://github.com/openwrt/telephony.git
)
declare -A commits
while read -r kind feed spec extra || [[ -n $kind ]]; do
    [[ -n $kind ]] || continue
    case "$feed" in
        base|packages|luci|routing|telephony) ;;
        *) printf 'Unexpected official feed: %s\n' "$feed" >&2; exit 1 ;;
    esac
    commit=${spec##*^}
    if [[ ( $kind != src-git && $kind != src-git-full ) || -n $extra ||
        $spec != "${feed_urls[$feed]}^$commit" || ! $commit =~ ^[0-9a-f]{40}$ ||
        -n ${commits[$feed]-} ]]; then
        printf 'Invalid or duplicate official feed entry: %s\n' "$feed" >&2
        exit 1
    fi
    commits[$feed]=$commit
done < stable-apk-feeds.conf

for feed in base packages luci routing telephony; do
    if [[ -z ${commits[$feed]-} ]]; then
        printf 'Missing official feed: %s\n' "$feed" >&2
        exit 1
    fi
done

git init -q
git remote add origin "$core_url"
git fetch --depth=1 origin \
    "refs/tags/$release_tag:refs/tags/$release_tag" \
    "${commits[base]}:refs/heads/stable-apk-base"
git checkout --detach "$release_tag"
{
    printf 'ImmortalWrt %s %s %s\n' "$release_tag" "$core_url" "$(git rev-parse HEAD)"
    cat stable-apk-feeds.conf
} > .terry-source-versions

# Pull in the stable APK recipes while keeping the release target, kernel and version files.
git restore --source stable-apk-base --staged --worktree -- \
    package/firmware package/libs package/network package/system package/utils \
    toolchain/musl tools/expat

for feed in packages luci routing telephony; do
    printf 'src-git %s %s^%s\n' "$feed" "${feed_urls[$feed]}" "${commits[$feed]}"
done > feeds.conf

./scripts/feeds update -a
for feed in packages luci routing telephony; do
    if [[ $(git -C "feeds/$feed" rev-parse HEAD) != "${commits[$feed]}" || ! -s "feeds/$feed.index" ]]; then
        printf 'Failed to load the exact stable source for %s\n' "$feed" >&2
        exit 1
    fi
done
./scripts/feeds install -a
