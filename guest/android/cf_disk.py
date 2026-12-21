#!/usr/bin/env python3
"""Make the disk an AOSP Cuttlefish guest boots from under gen.

One raw disk with a GPT, holding the partitions Cuttlefish's fstab and
first-stage init look for by name (`/dev/block/by-name/...`, slot `_a`):
the boot images, the vbmeta images, `super` (the dynamic partitions:
system, vendor, product, ...), `userdata` (wiped), `metadata` (an empty
ext4) and `misc`. Sparse
images are expanded; the output file is itself sparse on the host.

gen hands this disk to the guest as a virtio-blk device on its PCI bus
(`tools/qemu.py --guest-disk`); the guest's bootconfig names that bus as
its boot device (`cf_bundle.py`).

With --bridge, the disk also starts gen's AppFunctions bridge once Android
has booted: a `gen` partition (ext4) holds the bridge binary, the `odm`
dynamic partition is rebuilt with an init script that mounts it and runs
the bridge on /dev/hvc0 (gen's provider link), and verified boot's
dm-verity is switched off in `vbmeta` (as `adb disable-verity` does; the
guest's bootconfig says the device is unlocked) so the changed `odm` is
accepted. Needs erofs-utils.

Apps given with --apk go on the `gen` partition too and are installed
(`pm install`) before the bridge starts, so their AppFunctions are offered.

Usage: guest/android/cf_disk.py IMG_DIR OUT [--bridge gen-android-bridge [--apk APP.apk ...]]
IMG_DIR is the build's aosp_cf_arm64_only_phone-img-*.zip, unpacked.
"""

import argparse
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import uuid
import zlib

SECTOR = 512
ALIGN = 1 << 20
LINUX_DATA = uuid.UUID("0fc63daf-8483-4772-8e79-3d69d8477de4")
ENTRIES = 128

# (name, image file or None, size if no image)
PARTITIONS = [
    ("misc", None, 1 << 20),
    ("boot_a", "boot.img", None),
    ("init_boot_a", "init_boot.img", None),
    ("vendor_boot_a", "vendor_boot.img", None),
    ("vbmeta_a", "vbmeta.img", None),
    ("vbmeta_system_a", "vbmeta_system.img", None),
    ("vbmeta_vendor_dlkm_a", "vbmeta_vendor_dlkm.img", None),
    ("vbmeta_system_dlkm_a", "vbmeta_system_dlkm.img", None),
    ("super", "super.img", None),
    # Left wiped: on first boot Android formats it and sets up its
    # metadata encryption key, as after `fastboot -w` (the build's
    # userdata.img is an f2fs image without that key).
    ("userdata", None, 8 << 30),
    ("metadata", "metadata", 16 << 20),  # an empty ext4, made below
    # Factory reset protection, which the system server's
    # PersistentDataBlockService opens (it formats a zeroed one); without it
    # the system server aborts on boot.
    ("frp", None, 1 << 20),
]
# With --bridge: an ext4 holding the bridge, made below.
GEN_PARTITION = ("gen", "gen", 16 << 20)

# HALs that talk to Cuttlefish host services over consoles and vsock.
CRASH_LOOPING = ["bt_hci", "vendor.uwb_hal", "vendor.threadnetwork_hal", "vendor.ril-daemon", "nfc_hal_service"]

# Run by init from /odm/etc/init. SELinux is permissive in this guest
# (cf_bundle.py); the bridge runs as root in the su domain, which
# userdebug builds have, so `cmd app_function` may run any app's function.
GEN_RC = """\
# gen's AppFunctions bridge (github.com/chigichan24/gen-appfunctions,
# guest/android/bridge): gen-provider/1 on gen's provider link.
on post-fs
    mkdir /mnt/gen 0755 root root
    mount ext4 /dev/block/by-name/gen /mnt/gen ro
    # Cuttlefish's sensors sub-HAL asks a host service (on hvc18) for its
    # sensors and aborts without one, and the system server waits for the
    # sensors HAL: run the multi-HAL with no sub-HALs instead.
    mount none /odm/etc/gen/sensors-hals.conf /vendor/etc/sensors/hals.conf bind

# Install the apps put on the disk with --apk, compile them ahead of time
# (on the first boot only: a marker in /data says it is done; doing it
# every boot cost a minute on the phone), then serve gen.
# On an emulated CPU an app left to verify and interpret its code at run
# time took minutes for its first AppFunction call; compiling is done
# once and skipped on later boots. ($$ is a $ to init.)
service gen_bridge /system/bin/sh -c "if [ ! -e /data/local/tmp/gen-apps-ready ]; then for a in /mnt/gen/apps/*.apk; do [ -f $$a ] && pm install -r $$a; done; for p in $$(pm list packages -3); do cmd package compile -m speed $${p#package:}; done; touch /data/local/tmp/gen-apps-ready; fi; exec /mnt/gen/gen-android-bridge /dev/hvc0"
    user root
    group root
    seclabel u:r:su:s0
    disabled

on property:sys.boot_completed=1
    start gen_bridge
    # Thread's daemon asks for its HAL every second for ever.
    stop ot-daemon

# The OEM lock HAL asks a Cuttlefish host service on hvc10, and the system
# server waits for that HAL: the bridge binary stands in for the service.
service gen_oemlock /mnt/gen/gen-android-bridge --oemlock /dev/hvc10
    user root
    group root
    seclabel u:r:su:s0
    disabled

on post-fs-data
    start gen_oemlock

# Cuttlefish's logcat on hvc2 stops after a while; gen reads this one
# instead (a shell redirect, so logcat never tries to rotate the console).
service gen_logcat /system/bin/sh -c "exec /system/bin/logcat -b all -v threadtime '*:I' 'SystemServerTiming:D' > /dev/hvc2"
    user root
    group root
    seclabel u:r:su:s0
    disabled

on property:init.svc.seriallogging=running
    stop seriallogging
    start gen_logcat

# HALs that need a Cuttlefish host service gen does not have: they would
# only crash and be restarted, over and over, which costs an emulated guest
# dearly.
""" + "".join(f"""
on property:init.svc.{name}=restarting
    stop {name}
""" for name in CRASH_LOOPING)
# Radios a phone has and gen's guest does not. Declared unavailable, the
# system server does not start their services and apps (com.android.nfc,
# Bluetooth, telephony, UWB, Thread), which otherwise look for their HALs
# every second for as long as Android runs. Disabling the Bluetooth app
# instead makes the system server crash at boot (it checks the feature
# against the app).
UNAVAILABLE_FEATURES = [
    "android.hardware.nfc", "android.hardware.nfc.any", "android.hardware.nfc.hce",
    "android.hardware.nfc.hcef", "android.hardware.nfc.uicc", "android.hardware.nfc.ese",
    "android.hardware.bluetooth", "android.hardware.bluetooth_le",
    "android.hardware.uwb", "android.hardware.thread_network",
    "android.hardware.telephony", "android.hardware.telephony.gsm", "android.hardware.telephony.cdma",
    "android.hardware.telephony.data", "android.hardware.telephony.ims", "android.hardware.telephony.radio.access",
    "android.hardware.telephony.subscription", "android.hardware.telephony.calling",
    "android.hardware.telephony.messaging", "android.hardware.telephony.euicc",
    "android.hardware.telephony.carrierlock", "android.hardware.telephony.ims.singlereg",
    "android.hardware.telephony.satellite", "android.hardware.bluetooth_le.channel_sounding",
]
UNAVAILABLE_XML = "<?xml version=\"1.0\" encoding=\"utf-8\"?>\n<!-- gen: radios this guest does not have -->\n<permissions>\n" + "".join(
    f'    <unavailable-feature name="{f}" />\n' for f in UNAVAILABLE_FEATURES) + "</permissions>\n"
# Labels for the rebuilt odm, as the platform's file_contexts gives them.
ODM_FILE_CONTEXTS = """\
/odm(/.*)?          u:object_r:vendor_file:s0
/odm/etc(/.*)?      u:object_r:vendor_configs_file:s0
"""
# AvbVBMetaImageHeader.flags (big-endian), and its two bits that turn off
# dm-verity and the verification of what vbmeta describes.
VBMETA_FLAGS = 120
VBMETA_DISABLE = 0x1 | 0x2

SPARSE_MAGIC = 0xED26FF3A


def image_size(path):
    with open(path, "rb") as f:
        head = f.read(28)
    if len(head) == 28 and struct.unpack_from("<I", head)[0] == SPARSE_MAGIC:
        block, blocks = struct.unpack_from("<II", head, 12)
        return block * blocks
    return os.path.getsize(path)


def write_image(path, out, at):
    """Copy an image (raw or Android sparse) into `out` at byte `at`."""
    with open(path, "rb") as f:
        head = f.read(28)
        if struct.unpack_from("<I", head)[0] != SPARSE_MAGIC:
            f.seek(0)
            out.seek(at)
            shutil.copyfileobj(f, out, 1 << 20)
            return
        _, _, _, file_hdr, chunk_hdr, block, _, chunks, _ = struct.unpack("<IHHHHIIII", head)
        f.seek(file_hdr)
        pos = at
        for _ in range(chunks):
            kind, _, count, total = struct.unpack("<HHII", f.read(chunk_hdr)[:12])
            data_len = total - chunk_hdr
            if kind == 0xCAC1:  # raw
                out.seek(pos)
                left = data_len
                while left:
                    piece = f.read(min(left, 1 << 20))
                    out.write(piece)
                    left -= len(piece)
            elif kind == 0xCAC2:  # fill
                fill = f.read(4)
                if fill != b"\0\0\0\0":
                    out.seek(pos)
                    out.write(fill * (count * block // 4))
            elif kind in (0xCAC3, 0xCAC4):  # don't care, CRC
                f.seek(data_len, 1)
            else:
                raise ValueError(f"{path}: unknown sparse chunk {kind:#x}")
            pos += count * block


def gpt(parts, disk_sectors, disk_guid):
    """Primary and backup GPT (header + entries) for `parts`: (name, first, last)."""
    entries = b""
    for name, first, last in parts:
        unique = uuid.uuid5(disk_guid, name)
        entries += LINUX_DATA.bytes_le + unique.bytes_le + struct.pack("<QQQ", first, last, 0)
        entries += name.encode("utf-16-le").ljust(72, b"\0")
    entries = entries.ljust(ENTRIES * 128, b"\0")
    entries_crc = zlib.crc32(entries)
    entry_sectors = ENTRIES * 128 // SECTOR

    def header(current, backup, entries_lba):
        h = struct.pack("<8sIII4sQQQQ16sQIII", b"EFI PART", 0x10000, 92, 0, b"\0" * 4,
                        current, backup, 2 + entry_sectors, disk_sectors - 2 - entry_sectors,
                        disk_guid.bytes_le, entries_lba, ENTRIES, 128, entries_crc)
        h = h[:16] + struct.pack("<I", zlib.crc32(h)) + h[20:]
        return h.ljust(SECTOR, b"\0")

    last = disk_sectors - 1
    primary = header(1, last, 2) + entries
    backup = (entries, header(last, 1, last - entry_sectors))
    mbr = bytearray(SECTOR)
    mbr[446:462] = struct.pack("<BBBBBBBBII", 0, 0, 2, 0, 0xEE, 0xFF, 0xFF, 0xFF, 1,
                               min(disk_sectors - 1, 0xFFFFFFFF))
    mbr[510:512] = b"\x55\xaa"
    return bytes(mbr) + primary, backup


def lp_partitions(f, base):
    """The dynamic partitions in the `super` partition at byte `base`:
    name -> [(sectors, first physical sector)] (Android's liblp format,
    primary metadata slot 0)."""
    f.seek(base + 4096)
    geometry = f.read(4096)
    if struct.unpack_from("<I", geometry)[0] != 0x616C4467:
        raise ValueError("super has no LP geometry")
    f.seek(base + 3 * 4096)
    header = f.read(4096)
    magic, _, _, header_size = struct.unpack_from("<IHHI", header)
    if magic != 0x414C5030:
        raise ValueError("super has no LP metadata")
    tables_size = struct.unpack_from("<I", header, 44)[0]
    p_off, p_n, p_size, e_off, e_n, e_size = struct.unpack_from("<IIIIII", header, 80)
    f.seek(base + 3 * 4096 + header_size)
    tables = f.read(tables_size)
    extents = [struct.unpack_from("<QIQI", tables, e_off + i * e_size) for i in range(e_n)]
    out = {}
    for i in range(p_n):
        entry = tables[p_off + i * p_size:p_off + (i + 1) * p_size]
        name = entry[:36].split(b"\0")[0].decode()
        first, count = struct.unpack_from("<II", entry, 40)
        out[name] = [(e[0], e[2]) for e in extents[first:first + count]]
    return out


def add_gen_rc(out, super_at, tmp):
    """Rebuild the odm_a dynamic partition with GEN_RC in etc/init."""
    extents = lp_partitions(out, super_at).get("odm_a")
    if not extents or len(extents) != 1:
        raise ValueError(f"odm_a is not one extent: {extents}")
    sectors, first = extents[0]
    at, size = super_at + first * SECTOR, sectors * SECTOR
    out.seek(at)
    old, new, root = (os.path.join(tmp, n) for n in ("odm.img", "odm-gen.img", "odm"))
    with open(old, "wb") as f:
        f.write(out.read(size))
    subprocess.run(["fsck.erofs", f"--extract={root}", old], check=True, capture_output=True)
    os.makedirs(os.path.join(root, "etc", "init"), exist_ok=True)
    with open(os.path.join(root, "etc", "init", "gen.rc"), "w") as f:
        f.write(GEN_RC)
    os.makedirs(os.path.join(root, "etc", "permissions"), exist_ok=True)
    with open(os.path.join(root, "etc", "permissions", "gen-unavailable-features.xml"), "w") as f:
        f.write(UNAVAILABLE_XML)
    os.makedirs(os.path.join(root, "etc", "gen"), exist_ok=True)
    with open(os.path.join(root, "etc", "gen", "sensors-hals.conf"), "w") as f:
        f.write("# gen: no sensors sub-HALs\n")
    contexts = os.path.join(tmp, "odm_file_contexts")
    with open(contexts, "w") as f:
        f.write(ODM_FILE_CONTEXTS)
    subprocess.run(["mkfs.erofs", "-zlz4hc,12", "-T0", f"--file-contexts={contexts}", "--mount-point=/odm",
                    new, root], check=True, capture_output=True)
    if os.path.getsize(new) > size:
        raise ValueError(f"the rebuilt odm ({os.path.getsize(new)} bytes) does not fit odm_a ({size})")
    with open(new, "rb") as f:
        data = f.read()
    out.seek(at)
    out.write(data + b"\0" * (size - len(data)))


def disable_verity(out, vbmeta_at):
    out.seek(vbmeta_at)
    if out.read(4) != b"AVB0":
        raise ValueError("vbmeta_a is not a vbmeta image")
    out.seek(vbmeta_at + VBMETA_FLAGS)
    flags = struct.unpack(">I", out.read(4))[0]
    out.seek(vbmeta_at + VBMETA_FLAGS)
    out.write(struct.pack(">I", flags | VBMETA_DISABLE))


def make(img_dir, out_path, bridge=None, apks=()):
    with tempfile.TemporaryDirectory() as tmp:
        metadata = os.path.join(tmp, "metadata")
        with open(metadata, "wb") as f:
            f.truncate(16 << 20)
        subprocess.run(["mkfs.ext4", "-q", "-F", "-b", "4096", "-L", "metadata", metadata], check=True)
        partitions = list(PARTITIONS)
        gen = None
        if bridge:
            gen_root = os.path.join(tmp, "gen-root")
            os.mkdir(gen_root)
            shutil.copy(bridge, os.path.join(gen_root, "gen-android-bridge"))
            os.chmod(os.path.join(gen_root, "gen-android-bridge"), 0o755)
            os.mkdir(os.path.join(gen_root, "apps"))
            for apk in apks:
                shutil.copy(apk, os.path.join(gen_root, "apps", os.path.basename(apk)))
            size = GEN_PARTITION[2] + sum(os.path.getsize(a) for a in apks) // ALIGN * ALIGN * 2
            gen = os.path.join(tmp, "gen")
            with open(gen, "wb") as f:
                f.truncate(size)
            subprocess.run(["mkfs.ext4", "-q", "-F", "-b", "4096", "-L", "gen", "-d", gen_root, gen], check=True)
            partitions.append((GEN_PARTITION[0], GEN_PARTITION[1], size))
        layout = []
        at = ALIGN
        for name, image, size in partitions:
            made = {"metadata": metadata, "gen": gen}
            path = made[image] if image in made else os.path.join(img_dir, image) if image else None
            length = image_size(path) if path else size
            length = (length + ALIGN - 1) // ALIGN * ALIGN
            layout.append((name, path, at, length))
            at += length
        disk = at + ALIGN
        disk_guid = uuid.uuid5(uuid.NAMESPACE_URL, "gen-cuttlefish-disk")
        head, (backup_entries, backup_header) = gpt(
            [(n, a // SECTOR, (a + l) // SECTOR - 1) for n, _, a, l in layout], disk // SECTOR, disk_guid)
        with open(out_path, "wb+") as out:
            out.truncate(disk)
            out.write(head)
            for name, path, at, length in layout:
                if path:
                    write_image(path, out, at)
            if bridge:
                where = {name: at for name, _, at, _ in layout}
                add_gen_rc(out, where["super"], tmp)
                disable_verity(out, where["vbmeta_a"])
            out.seek(disk - SECTOR - len(backup_entries))
            out.write(backup_entries + backup_header)
    return layout, disk


def main(argv):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("img_dir")
    p.add_argument("out")
    p.add_argument("--bridge", help="gen-android-bridge, built for aarch64 (guest/android/bridge)")
    p.add_argument("--apk", action="append", default=[], help="an app to install before the bridge starts; repeatable")
    a = p.parse_args(argv)
    if a.apk and not a.bridge:
        p.error("--apk needs --bridge")
    layout, disk = make(a.img_dir, a.out, a.bridge, a.apk)
    for name, _, at, length in layout:
        print(f"  {name:22} {at >> 20:6} MiB  {length >> 20:6} MiB")
    print(f"{a.out}: {disk >> 20} MiB")


if __name__ == "__main__":
    main(sys.argv[1:])
