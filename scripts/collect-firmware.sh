#!/usr/bin/env bash
set -euo pipefail

image=${1:?Expected the verified image}
manifest=${2:?Expected the package manifest}
versions=${3:?Expected the source versions}
artifact=${4:?Expected a new artifact directory}
build_date=${5:?Expected the Beijing packaging date}
[[ $build_date =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}$ ]]
[[ -s $image && -s $manifest && -s $versions ]]
[[ ${image##*/} =~ ^immortalwrt-([0-9]+\.[0-9]+\.[0-9]+)-x86-64-generic-ext4-combined-efi\.img\.gz$ ]]
dated_name="terry-immortalwrt-${BASH_REMATCH[1]}-x86_64_ext4_efi-${build_date//-/}.img.gz"

mkdir -m 700 -- "$artifact"
cp -- "$image" "$artifact/$dated_name"
cp -- "$manifest" "$artifact/"
cp -- "$versions" "$artifact/source-versions.txt"
(cd "$artifact" && sha256sum -- "$dated_name" > SHA256SUMS)
printf '%s\n' "${dated_name%.img.gz}"
