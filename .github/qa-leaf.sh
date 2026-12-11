#!/usr/bin/env bash
set -euo pipefail
qa="$RUNNER_TEMP/leaf-qa"
[[ "$SOURCE_DIR" == "$GITHUB_WORKSPACE/.build/immortalwrt" ]]
target=package/terry/luci-app-oaf
page=htdocs/luci-static/resources/oaf/common.js

if [[ $1 == verify ]]; then
    chmod -R u+w -- "$SOURCE_DIR"
    rm -rf -- "$SOURCE_DIR"
fi
mkdir -p "$SOURCE_DIR"
for stage in base rust; do
    tar --zstd -xf "$qa/$stage.tar.zst" -C "$SOURCE_DIR"
    printf '%s\n' "$SOURCE_DIR" "$SOURCE_SHA" "$SOURCE_RUN" | cmp -s - "$SOURCE_DIR/.terry-build-origin"
done
test ! -e "$SOURCE_DIR/files/etc/uci-defaults/99-terry-pppoe-local"

if [[ $1 == seal ]]; then
    python3 scripts/checkpoint-inputs.py "$SOURCE_DIR" > "$qa/pre.keys"
    export PACKAGES_KEY
    PACKAGES_KEY=$(sed -n 's/^packages-key=//p' "$qa/pre.keys")
    jq -e --arg target "$target" '.leaves[$target].packages | index("luci-app-oaf") != null' "$SOURCE_DIR/.terry-package-inputs.json"
    python3 scripts/package-checkpoint.py baseline
    git show "$SOURCE_SHA:scripts/package-checkpoint.py" > "$qa/legacy-package-checkpoint.py"
    PRIOR_SHA="$SOURCE_SHA" PRIOR_RUN_ID="$SOURCE_RUN" PRIOR_ATTEMPT=1 PACKAGES_KEY="$PREVIOUS_PACKAGES_KEY" \
        python3 "$qa/legacy-package-checkpoint.py" restore "$qa/packages.tar.zst"
    python3 scripts/package-checkpoint.py save "$qa/signed.tar.zst"
    python3 - "$qa/signed.tar.zst" <<'PY'
import json, subprocess, sys, tarfile
with subprocess.Popen(["zstd","-qdc",sys.argv[1]], stdout=subprocess.PIPE) as p:
    with tarfile.open(fileobj=p.stdout, mode="r|") as t:
        m=t.next()
        header=json.load(t.extractfile(m))
    p.stdout.close()
    if not header.get("signature") or not header.get("apks"):
        raise SystemExit("The producer did not emit a signed APK inventory.")
    print(f"Verified signed producer header for {len(header['apks'])} APKs.")
PY
    exit
fi
marker="terry-leaf-qa-$GITHUB_RUN_ID-$GITHUB_RUN_ATTEMPT"
test -s "$SOURCE_DIR/$target/$page"
printf '\nglobalThis.__terryLeafQa = "%s";\n' "$marker" >> "$SOURCE_DIR/$target/$page"
python3 scripts/checkpoint-inputs.py "$SOURCE_DIR" > "$qa/post.keys"
for k in base-key llvm-key rust-key partial-key; do
    diff <(grep "^$k=" "$qa/pre.keys") <(grep "^$k=" "$qa/post.keys")
done
export PACKAGES_KEY PRIOR_PACKAGES_KEY PARTIAL_KEY
PACKAGES_KEY=$(sed -n 's/^packages-key=//p' "$qa/post.keys")
PRIOR_PACKAGES_KEY=$(sed -n 's/^packages-key=//p' "$qa/pre.keys")
PARTIAL_KEY=$(sed -n 's/^partial-key=//p' "$qa/post.keys")
[[ "$PACKAGES_KEY" != "$PRIOR_PACKAGES_KEY" ]]
PRIOR_SHA="$GITHUB_SHA" PRIOR_RUN_ID="$GITHUB_RUN_ID" PRIOR_ATTEMPT="$GITHUB_RUN_ATTEMPT" \
    python3 scripts/package-checkpoint.py restore-partial "$qa/signed.tar.zst"
mapfile -t rebuilt < <(find "$SOURCE_DIR/bin" -type f -name 'luci-app-oaf-*.apk')
[[ ${#rebuilt[@]} == 1 ]]
mkdir "$qa/extracted"
"$SOURCE_DIR/staging_dir/host/bin/apk" extract --allow-untrusted --destination "$qa/extracted" "${rebuilt[0]}"
grep -Fq -- "$marker" "$qa/extracted/www/${page#htdocs/}"
test ! -e "$SOURCE_DIR/files/etc/uci-defaults/99-terry-pppoe-local"
echo "PASS verified a unique OAF JavaScript change inside the freshly compiled APK." | tee -a "$GITHUB_STEP_SUMMARY"
