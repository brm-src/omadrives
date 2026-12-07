#!/usr/bin/env python3
"""OmaDrives helper: enumerate and manage block devices through udisks2.

Every subcommand prints one JSON object on stdout. The QML layer owns all
user-facing strings that need translation; this helper returns neutral,
already-localized messages via _t().
"""

import argparse
import json
import re
import os
import selectors
import shutil
import signal
import subprocess
import sys
import time

LANG = "en"


SYSTEM_MOUNTS = {"/", "/boot", "/efi", "/boot/efi", "/home", "/usr", "/var"}

def _t(es, en):
    return es if LANG == "es" else en


def _trunc(s, n):
    t = str(s or "")
    return t[:n] if len(t) > n else t


MAX_CAPTURE_BYTES = 256 * 1024  # per stream; QML only shows short messages


def run(cmd, timeout=30):
    """Capture both streams with byte caps and a deadline for process and pipes."""
    proc = subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL,
        start_new_session=True,
    )
    output = {proc.stdout: bytearray(), proc.stderr: bytearray()}
    deadline = time.monotonic() + timeout if timeout is not None else None
    timed_out = False
    try:
        with selectors.DefaultSelector() as selector:
            for stream in output:
                selector.register(stream, selectors.EVENT_READ)
            while selector.get_map():
                remaining = deadline - time.monotonic() if deadline is not None else None
                if remaining is not None and remaining <= 0:
                    raise subprocess.TimeoutExpired(cmd, timeout)
                for key, _ in selector.select(remaining):
                    chunk = os.read(key.fd, 65536)
                    if chunk:
                        data = output[key.fileobj]
                        data.extend(chunk[:max(0, MAX_CAPTURE_BYTES - len(data))])
                    else:
                        selector.unregister(key.fileobj)
            proc.wait(timeout=max(0, deadline - time.monotonic()) if deadline is not None else None)
    except subprocess.TimeoutExpired:
        timed_out = True
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        try:
            proc.wait(timeout=1)
        except subprocess.TimeoutExpired:
            pass
    finally:
        for stream in output:
            stream.close()
    out_text, err_text = (data.decode(errors="replace") for data in output.values())
    return subprocess.CompletedProcess(cmd, -signal.SIGKILL if timed_out else proc.returncode, out_text, err_text)


def ok(message="", **extra):
    payload = {"ok": True, "message": message}
    payload.update(extra)
    print(json.dumps(payload))
    sys.exit(0)


def fail(error, **extra):
    payload = {"ok": False, "error": error}
    payload.update(extra)
    print(json.dumps(payload))
    sys.exit(0)


def human_size(num_bytes):
    value = float(num_bytes)
    for unit in ("B", "K", "M", "G", "T"):
        if value < 1024 or unit == "T":
            return ("%.1f%s" % (value, unit)).replace(".0", "")
        value /= 1024.0
    return str(num_bytes)


def load_lsblk():
    result = run(["lsblk", "-J", "-b", "-o",
                  "NAME,PATH,SIZE,FSTYPE,UUID,LABEL,MOUNTPOINTS,MOUNTPOINT,RM,RO,TYPE,MODEL,VENDOR"])
    if result.returncode != 0:
        raise RuntimeError(_trunc(result.stderr.strip() or "lsblk failed", 512))
    # run() already caps to 256 KiB per stream, but guard JSON size anyway
    text = result.stdout or "{}"
    if len(text) > 256 * 1024:
        text = text[:256 * 1024]
    return json.loads(text)


def load_mount_fstypes():
    result = run(["findmnt", "-rn", "-o", "SOURCE,FSTYPE,TARGET"], timeout=10)
    mounts = {}
    for line in result.stdout.splitlines()[:256]:
        fields = line.split(None, 2)
        if len(fields) == 3:
            source, fstype, target = fields
            mounts[_trunc(target, 256)] = (_trunc(source.split("[", 1)[0], 128), _trunc(fstype.lower(), 32))
    return mounts


def iter_partitions(node):
    """Yield leaf partitions/filesystems (skip containers, swaps, roms)."""
    children = node.get("children") or []
    fstype = (node.get("fstype") or "").lower()
    mounts = [m for m in (node.get("mountpoints") or []) if m]
    if fstype == "swap":
        return
    if not children and (fstype or mounts):
        yield node
        return
    if not children:
        return
    for child in children:
        yield from iter_partitions(child)


def is_virtual_device(node):
    name = node.get("name") or ""
    return name.startswith(("zram", "loop", "md", "ram"))


def has_removable_devices(data):
    for device in (data.get("blockdevices", []) or [])[:64]:
        if not is_virtual_device(device) and bool(device.get("rm")):
            return True
    return False


def drive_kind(node):
    if node.get("rm"):
        return "usb"
    return "internal"


def collect_drives(data=None):
    data = data if data is not None else load_lsblk()
    mount_fstypes = load_mount_fstypes()
    drives = []
    for device in (data.get("blockdevices", []) or [])[:64]:
        # Skip virtual block devices: zram, loops, md raids.
        if is_virtual_device(device):
            continue
        parent_model = _trunc(device.get("model") or "", 64)
        parent_vendor = _trunc(device.get("vendor") or "", 64)
        parent_rm = bool(device.get("rm"))
        parent_path = _trunc(device.get("path") or "", 128)
        for part in iter_partitions(device):
            if len(drives) >= 64:
                break
            mounts = [m for m in (part.get("mountpoints") or []) if m] or [part.get("mountpoint") or ""]
            # btrfs subvolumes list several mountpoints; the shortest one ("/") names the volume.
            mountpoint = min(mounts, key=len)
            mountpoint = _trunc(mountpoint, 256)
            fstype = _trunc((part.get("fstype") or "").lower(), 32)
            if not fstype:
                source_fs = mount_fstypes.get(mountpoint)
                if source_fs and source_fs[0] == part.get("path"):
                    fstype = _trunc(source_fs[1], 32)
            drives.append({
                "name": _trunc(os.path.basename(part.get("path") or ""), 64),
                "dev": _trunc(part.get("path") or "", 128),
                "parent": parent_path,
                "size": human_size(part.get("size") or 0),
                "uuid": _trunc(part.get("uuid") or "", 64),
                "label": _trunc(part.get("label") or "", 64),
                "partLabel": _trunc(part.get("partlabel") or "", 64),
                "fstype": fstype or "unknown",
                "mountpoint": mountpoint,
                "mounted": bool(mountpoint),
                "system": any(m in SYSTEM_MOUNTS for m in mounts),
                "removable": parent_rm,
                "readonly": bool(part.get("ro")),
                "mountable": bool(fstype) and not mountpoint,
                "repairable": fstype in {"ntfs", "vfat", "fat32", "exfat", "ext2", "ext3", "ext4"},
                "kind": drive_kind({"rm": parent_rm}),
                "model": (parent_model or parent_vendor).strip()[:64],
            })
            if len(drives) >= 64:
                break
    drives.sort(key=lambda d: (not d["removable"], d["name"]))
    return drives


def find_drive(dev):
    for drive in collect_drives():
        if drive["dev"] == dev:
            return drive
    return None


def cmd_list(_args):
    try:
        data = load_lsblk()
        drives = collect_drives(data)
    except Exception as error:  # noqa: BLE001 - surfaced to the UI
        fail(str(error))
    ok("", drives=drives, removableAvailable=has_removable_devices(data))


def cmd_mount(args):
    drive = find_drive(args.dev)
    if not drive:
        fail(_t("No encontré esa unidad.", "Could not find that drive."))
    if drive["mounted"]:
        ok(_t("Ya está montada.", "Already mounted."), mountpoint=drive["mountpoint"])
    result = run(["udisksctl", "mount", "-b", args.dev])
    if result.returncode != 0:
        stderr = result.stderr.strip() or "mount failed"
        if "dirty" in stderr.lower() or "superblock" in stderr.lower():
            stderr += " · " + _t(
                "Usa Reparar en la tarjeta de la unidad.",
                "Use Repair on the drive card.")
        fail(stderr)
    mountpoint = ""
    for line in result.stdout.splitlines():
        if " at " in line:
            mountpoint = line.split(" at ", 1)[1].strip().rstrip(".")
    refreshed = find_drive(args.dev)
    ok(_t("Montada.", "Mounted."), mountpoint=mountpoint or (refreshed or {}).get("mountpoint", ""))


def cmd_unmount(args):
    if (find_drive(args.dev) or {}).get("system"):
        fail(_t("Es una partición del sistema; no se desmonta desde aquí.", "This is a system partition; it is not unmounted from here."))
    result = run(["udisksctl", "unmount", "-b", args.dev])
    if result.returncode != 0:
        fail(result.stderr.strip() or _t("No se pudo desmontar.", "Could not unmount."))
    ok(_t("Desmontada.", "Unmounted."))


def cmd_poweroff(args):
    def descendants(node):
        yield node
        for child in node.get("children") or []:
            yield from descendants(child)

    devices = load_lsblk().get("blockdevices", []) or []
    device = next((disk for disk in devices
                   if any(node.get("path") == args.dev for node in descendants(disk))), None)
    if not device:
        fail(_t("No encontré esa unidad.", "Could not find that drive."))
    nodes = list(descendants(device))
    if any(any(m in SYSTEM_MOUNTS for m in (node.get("mountpoints") or []) + [node.get("mountpoint")]) for node in nodes):
        fail(_t("Es una partición del sistema; no se desmonta desde aquí.", "This is a system partition; it is not unmounted from here."))
    target = device["path"]
    # Unmount children before their parents.
    for candidate in reversed(nodes):
        if any(candidate.get("mountpoints") or []) or candidate.get("mountpoint"):
            result = run(["udisksctl", "unmount", "-b", candidate["path"]])
            if result.returncode != 0:
                fail(result.stderr.strip() or _t("No se pudo desmontar.", "Could not unmount."))
    result = run(["udisksctl", "power-off", "-b", target], timeout=45)
    if result.returncode != 0:
        fail(result.stderr.strip() or _t("No se pudo apagar la unidad.", "Could not power off the drive."))
    ok(_t("Unidad extraída con seguridad. Ya puedes desconectarla.",
          "Drive safely ejected. You can unplug it now."))


def cmd_repair(args):
    drive = find_drive(args.dev)
    if not drive:
        fail(_t("No encontré esa unidad.", "Could not find that drive."))
    fstype = (drive.get("fstype") or "").lower()
    commands = {
        "ntfs": ["ntfsfix", "-d"],
        "vfat": ["fsck.fat", "-a"],
        "fat32": ["fsck.fat", "-a"],
        "exfat": ["fsck.exfat"],
        "ext4": ["fsck.ext4", "-y"],
        "ext3": ["fsck.ext3", "-y"],
        "ext2": ["fsck.ext2", "-y"],
    }
    tool = commands.get(fstype)
    if not tool:
        fail(_t("No tengo reparación automática para %s." % fstype,
                "No automatic repair available for %s." % fstype))
    if drive["mounted"] and not fstype.startswith("ntfs"):
        fail(_t("Desmonta la unidad antes de repararla.", "Unmount the drive before repairing it."))
    # The confirmed filesystem is named by UUID, not by its kernel name: if the
    # drive is swapped while authorization is pending, the by-uuid path no longer
    # leads to a filesystem, so the tool fails instead of repairing another drive.
    uuid = getattr(args, "uuid", "") or ""
    if not uuid or uuid != drive.get("uuid") or not re.fullmatch(r"[0-9A-Za-z-]{1,64}", uuid):
        fail(_t("La unidad cambió. Actualiza la lista e inténtalo de nuevo.",
                "The drive changed. Refresh the list and try again."))
    if not shutil.which("pkexec"):
        fail(_t("Necesito polkit (pkexec) para reparar.", "polkit (pkexec) is required to repair."))
    target = "/dev/disk/by-uuid/" + uuid
    result = run(["pkexec", "timeout", "--kill-after=5", "180"] + tool + [target], timeout=None)
    output = (result.stdout or "") + (result.stderr or "")
    if result.returncode != 0:
        detail = output.strip().splitlines()
        fail(detail[-1] if detail else _t("La reparación falló.", "Repair failed."))
    if "processed successfully" in output or "clean" in output.lower() or result.returncode == 0:
        ok(_t("Reparada. Intenta montarla de nuevo.", "Repaired. Try mounting it again."))
    ok(output.strip()[:200])


def cmd_open(args):
    path = args.path
    if not path or not os.path.isdir(path):
        fail(_t("La unidad no está montada.", "The drive is not mounted."))
    result = run(["xdg-open", path], timeout=10)
    if result.returncode != 0:
        fail(_t("No se pudo abrir el gestor de archivos.", "Could not open the file manager."))
    ok(_t("Abierta.", "Opened."))


def cmd_rescan(_args):
    # Re-trigger the kernel's SCSI/NVMe discovery so freshly plugged drives show up.
    hosts = []
    for base in ("/sys/class/scsi_host",):
        if os.path.isdir(base):
            hosts = sorted(os.listdir(base))
    if hosts:
        script = "; ".join("echo '- - -' > /sys/class/scsi_host/%s/scan" % h for h in hosts)
        result = run(["pkexec", "timeout", "--kill-after=5", "30", "sh", "-c", script], timeout=None)
        if result.returncode != 0:
            fail(result.stderr.strip() or _t("El reescaneo falló.", "Rescan failed."))
    ok(_t("Buscando unidades nuevas…", "Looking for new drives…"))


def main():
    parser = argparse.ArgumentParser(description="OmaDrives helper")
    parser.add_argument("--lang", default="en", choices=["es", "en"])
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("list")
    mount = sub.add_parser("mount")
    mount.add_argument("--dev", required=True)
    unmount = sub.add_parser("unmount")
    unmount.add_argument("--dev", required=True)
    poweroff = sub.add_parser("poweroff")
    poweroff.add_argument("--dev", required=True)
    repair = sub.add_parser("repair")
    repair.add_argument("--dev", required=True)
    repair.add_argument("--uuid", default="")
    opener = sub.add_parser("open")
    opener.add_argument("--path", required=True)
    sub.add_parser("rescan")

    args = parser.parse_args()
    global LANG
    LANG = args.lang

    handlers = {
        "list": cmd_list, "mount": cmd_mount, "unmount": cmd_unmount,
        "poweroff": cmd_poweroff, "repair": cmd_repair, "open": cmd_open,
        "rescan": cmd_rescan,
    }
    handler = handlers.get(args.command)
    if not handler:
        parser.print_help(sys.stderr)
        sys.exit(2)
    try:
        handler(args)
    except subprocess.TimeoutExpired:
        fail(_t("La operación tardó demasiado.", "The operation timed out."))
    except Exception as error:  # noqa: BLE001 - last-resort guard for the UI
        fail(str(error))


if __name__ == "__main__":
    main()
