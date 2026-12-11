#!/usr/bin/env bash
set -euo pipefail

cd -- "${1:?Usage: prepare-image-space.sh SOURCE-DIR}"

# Package compilation has finished. The remaining targets consume built APKs,
# the kernel and installed host tools rather than language build caches.
for cache in dl/go-mod-cache tmp/go-build dl/cargo dl/rustc; do
    if [[ -d "$cache" ]]; then
        du -sh -- "$cache"
        chmod -R u+w -- "$cache"
        rm -rf -- "$cache"
    fi
done
[[ ${2:-} != --prune-only ]] || exit 0

# Keep the source archives and build tree intact for make and any cold retry.
available=$(df -B1 --output=avail . | tail -1)
if (( available < 2 * 1024 * 1024 * 1024 )) && [[ ${RUNNER_ENVIRONMENT:-} == github-hosted ]]; then
    echo '::notice::Low image space. Removing unused Java and PowerShell tools.'
    sudo apt-get clean
    sudo rm -rf -- /usr/lib/jvm /usr/share/gradle /usr/share/kotlinc /opt/microsoft/powershell
    available=$(df -B1 --output=avail . | tail -1)
    printf 'Free after extra cleanup: %s MiB.\n' "$((available / 1024 / 1024))"
    if (( available < 2 * 1024 * 1024 * 1024 )); then
        echo '::error::Less than 2 GiB remains for sparse image assembly after cleanup.'
        exit 1
    fi
fi

# Keep zero-filled regions sparse until compression. The boot and root copies
# only write inside their partitions. Padding leaves the existing GPT intact.
git apply <<'PATCH'
diff --git a/scripts/gen_image_generic.sh b/scripts/gen_image_generic.sh
--- a/scripts/gen_image_generic.sh
+++ b/scripts/gen_image_generic.sh
@@ -47,14 +47,17 @@ dos_dircopy() {
 }

-[ -n "$PADDING" ] && dd if=/dev/zero of="$OUTPUT" bs=512 seek="$ROOTFSOFFSET" conv=notrunc count="$ROOTFSSIZE"
-dd if="$ROOTFSIMAGE" of="$OUTPUT" bs=512 seek="$ROOTFSOFFSET" conv=notrunc
+[ -n "$PADDING" ] && truncate --size="$(((ROOTFSOFFSET + ROOTFSSIZE) * 512))" "$OUTPUT"
+# make_ext4fs leaves inode bitmap padding clear. Fix it before image metadata is signed.
+# e2fsck returns 1 after a successful repair; other nonzero statuses fail assembly.
+e2fsck -fp "$ROOTFSIMAGE" || [ "$?" = 1 ]
+dd if="$ROOTFSIMAGE" of="$OUTPUT" bs=64K oflag=seek_bytes seek="$((ROOTFSOFFSET * 512))" conv=notrunc,sparse

 if [ -n "$GUID" ]; then
     [ -n "$PADDING" ] && dd if=/dev/zero of="$OUTPUT" bs=512 seek="$((ROOTFSOFFSET + ROOTFSSIZE))" conv=notrunc count="$sect"
     mkfs.fat --invariant -n kernel -C "$OUTPUT.kernel" -S 512 "$((KERNELSIZE / 1024))"
     LC_ALL=C dos_dircopy "$KERNELDIR" /
 else
     make_ext4fs -J -L kernel -l "$KERNELSIZE" ${SOURCE_DATE_EPOCH:+-T ${SOURCE_DATE_EPOCH}} "$OUTPUT.kernel" "$KERNELDIR"
 fi
-dd if="$OUTPUT.kernel" of="$OUTPUT" bs=512 seek="$KERNELOFFSET" conv=notrunc
+dd if="$OUTPUT.kernel" of="$OUTPUT" bs=64K oflag=seek_bytes seek="$((KERNELOFFSET * 512))" conv=notrunc,sparse
 rm -f "$OUTPUT.kernel"
diff --git a/target/linux/x86/image/Makefile b/target/linux/x86/image/Makefile
--- a/target/linux/x86/image/Makefile
+++ b/target/linux/x86/image/Makefile
@@ -147,7 +147,7 @@ define Device/Default
   IMAGE/combined-efi.vmdk := grub-config efi | combined efi | grub-install efi | qemu-image vmdk
   IMAGE/combined-efi.vhdx := grub-config efi | combined efi | grub-install efi | qemu-image vhdx -o subformat=dynamic
   ifeq ($(CONFIG_TARGET_IMAGES_GZIP),y)
-    IMAGES-y := rootfs.img.gz
+    IMAGES-y :=
     IMAGES-$$(CONFIG_GRUB_IMAGES) += combined.img.gz
     IMAGES-$$(CONFIG_GRUB_EFI_IMAGES) += combined-efi.img.gz
   else
diff --git a/target/linux/x86/image/grub-efi.cfg b/target/linux/x86/image/grub-efi.cfg
--- a/target/linux/x86/image/grub-efi.cfg
+++ b/target/linux/x86/image/grub-efi.cfg
@@ -8,4 +8,5 @@ search -l kernel -s root
 menuentry "@TITLE@" {
-	linux /boot/vmlinuz @GPT_ROOTPART@ @CMDLINE@ noinitrd
+	linux /boot/vmlinuz @GPT_ROOTPART@ @CMDLINE@
+	initrd /boot/intel-ucode.img
 }
 menuentry "@TITLE@ (failsafe)" {
PATCH
