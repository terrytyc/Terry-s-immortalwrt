#!/usr/bin/env bash
set -euo pipefail
shopt -s nullglob

action=${1:?Expected mark, pack, apply or probe}
stage=${2:?Expected the checkpoint stage}
case "$stage" in source|toolchain|llvm|rust) ;; *) exit 2 ;; esac
archive="${RUNNER_TEMP:?}/state.tar.zst"
marker=".terry-${stage}-origin"
origin() {
    printf '%s\n' "$SOURCE_DIR" "$1" "$2" "$3" "$4"
}
case "$action" in
    mark|pack)
        cd -- "${SOURCE_DIR:?}"
        [[ $CACHE_KEY =~ ^[0-9a-f]{64}$ ]]
        test ! -e files/etc/uci-defaults/99-terry-pppoe-local
        origin "$GITHUB_SHA" "$GITHUB_RUN_ID" "$GITHUB_RUN_ATTEMPT" "$CACHE_KEY" > "$marker"
        if [[ $action == mark ]]; then exit 0; fi
        case "$stage" in
            source)
                # Use stable mtimes so a checkout on a later day cannot invalidate compatible make stamps.
                epoch=$(git log -1 --format=%ct HEAD)
                # OpenWrt hashes recipe mtimes into some prepare stamp names. The producer and
                # downstream checkouts must see the same times before either starts make.
                find . \( -name .git -o -path ./build_dir -o -path ./staging_dir -o -path ./dl \
                    -o -path ./bin -o -path ./logs \) -prune -o -exec touch -h -d "@$epoch" -- {} +
                tar --format=posix --mtime="@$epoch" --exclude=./build_dir --exclude=./staging_dir \
                    --exclude=./bin --exclude=./dl --exclude=./logs -cf - .
                ;;
            toolchain)
                # make prepare fetches just the sources needed by this stage. Kernel
                # prepare depends on its downloaded tarball even with AUTOREMOVE.
                outputs=(build_dir staging_dir dl)
                if [[ -d bin ]]; then outputs+=(bin); fi
                tar --format=posix --sparse -cf - -- "$marker" "${outputs[@]}"
                ;;
            *) exit 2 ;;
        esac | zstd -T2 -3 -o "$archive"
        ;;
    apply|probe)
        # Reserve 65 for explicit incompatibility, never for command or disk failures.
        trap 'exit 1' ERR
        reject() {
            printf 'Invalid %s checkpoint: %s.\n' "$stage" "$1" >&2
            exit 65
        }
        archive=${3:?Expected downloaded archive}
        [[ $PRIOR_SHA =~ ^[0-9a-f]{40}$ && $PRIOR_RUN_ID =~ ^[1-9][0-9]*$ &&
           $PRIOR_ATTEMPT =~ ^[1-9][0-9]*$ && $CACHE_KEY =~ ^[0-9a-f]{64}$ ]]
        mkdir -p -- "$SOURCE_DIR"
        target=$SOURCE_DIR
        if [[ $action == probe ]]; then
            target=$(mktemp -d -- "$RUNNER_TEMP/probe.XXXXXXXX")
            trap 'chmod -R u+w -- "$target" 2>/dev/null || true; rm -rf -- "$target"' EXIT
        fi
        if [[ $stage == source ]]; then
            [[ $PRIOR_SHA == "$GITHUB_SHA" && $PRIOR_RUN_ID == "$GITHUB_RUN_ID" ]]
            [[ -z $(find "$target" -mindepth 1 -maxdepth 1 -print -quit) ]]
        fi
        tar --zstd -xf "$archive" -C "$target"
        cd -- "$target"
        [[ -f "$marker" ]] || reject "missing origin marker"
        if origin "$PRIOR_SHA" "$PRIOR_RUN_ID" "$PRIOR_ATTEMPT" "$CACHE_KEY" | cmp -s - "$marker"; then
            :
        elif [[ ${PIPESTATUS[*]} == "0 1" ]]; then
            reject "origin mismatch"
        else
            echo "Failed to read the checkpoint origin marker." >&2
            exit 1
        fi
        case "$stage" in
            source)
                [[ -s .config && -s .terry-source-versions && -s .terry-package-inputs.json ]] || reject "source inputs"
                ;;
            toolchain)
                compilers=(staging_dir/toolchain-*/bin/x86_64-openwrt-linux-musl-gcc)
                kernels=(build_dir/target-*/linux-x86_64/linux-[0-9]*/.vermagic)
                (( ${#compilers[@]} == 1 && ${#kernels[@]} == 1 )) || reject "compiler or kernel layout"
                [[ -x ${compilers[0]} ]] || reject "missing compiler executable"
                "${compilers[0]}" --version >/dev/null
                kernel_dir=${kernels[0]%/.vermagic}
                for abi in .vermagic .config Module.symvers; do
                    [[ -s "$kernel_dir/$abi" ]] || reject "kernel ABI metadata"
                done
                linux_tar=(dl/"${kernel_dir##*/}".tar.*)
                [[ ${#linux_tar[@]} == 1 && -s ${linux_tar[0]} ]] || reject "Linux source archive"
                prepared=("${kernel_dir%/*}"/.prepared*)
                if (( ${#prepared[@]} == 1 )) && [[ ${linux_tar[0]} -nt ${prepared[0]} ]]; then
                    reject "stale kernel preparation stamp"
                fi
                ;;
            llvm)
                paths=(build_dir/target-*/host/rustc-*-src/build/x86_64-unknown-linux-gnu/llvm)
                [[ ${#paths[@]} == 1 && -s ${paths[0]}/.llvm-stamp && -x ${paths[0]}/bin/llvm-config &&
                   -f ${paths[0]}/lib/cmake/llvm/LLVMConfig.cmake ]] || reject "LLVM installation"
                ;;
            rust)
                paths=(staging_dir/target-*/host/bin/rustc)
                stamps=(build_dir/target-*/host/rustc-*-src/.built)
                (( ${#paths[@]} == 1 && ${#stamps[@]} == 1 )) || reject "Rust layout"
                prefix=${paths[0]%/bin/rustc}
                [[ -x "$prefix/bin/rustc" && -x "$prefix/bin/cargo" &&
                   -f staging_dir/hostpkg/stamp/.rust_installed ]] || reject "Rust installation"
                for triple in x86_64-unknown-linux-gnu x86_64-unknown-linux-musl; do
                    libs=("$prefix/lib/rustlib/$triple/lib"/libstd-*.rlib)
                    (( ${#libs[@]} > 0 )) || reject "Rust standard library"
                done
                ;;
        esac
        printf '%s 已校验，来源运行 %s，第 %s 次尝试。\n\n' "$stage" "$PRIOR_RUN_ID" "$PRIOR_ATTEMPT" >> "$GITHUB_STEP_SUMMARY"
        ;;
    *) exit 2 ;;
esac
