import json
import os
import sys
import time
import unittest
from contextlib import redirect_stdout
from io import StringIO
from types import SimpleNamespace
from unittest.mock import patch
import subprocess

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
import omadrives


class OmaDrivesHelperTests(unittest.TestCase):
    def test_eject_refuses_protected_partition_before_unmounting(self):
        data = {"blockdevices": [{"path": "/dev/test", "children": [
            {"path": "/dev/test1", "fstype": "ext4", "mountpoints": ["/media/test"]},
            {"path": "/dev/test2", "fstype": "ext4", "mountpoints": ["/home"]},
        ]}]}
        with patch.object(omadrives, "load_lsblk", return_value=data), \
             patch.object(omadrives, "load_mount_fstypes", return_value={}), \
             patch.object(omadrives, "run", return_value=subprocess.CompletedProcess([], 0, "", "")) as runner, redirect_stdout(StringIO()) as output:
            with self.assertRaises(SystemExit):
                omadrives.cmd_poweroff(SimpleNamespace(dev="/dev/test1"))
        self.assertFalse(json.loads(output.getvalue())["ok"])
        runner.assert_not_called()

    def test_eject_stops_after_unmount_failure(self):
        data = {"blockdevices": [{"path": "/dev/test", "children": [
            {"path": "/dev/test1", "mountpoints": ["/media/test"]},
        ]}]}
        failure = subprocess.CompletedProcess([], 1, "", "device busy")
        with patch.object(omadrives, "load_lsblk", return_value=data), \
             patch.object(omadrives, "run", return_value=failure) as runner, redirect_stdout(StringIO()) as output:
            with self.assertRaises(SystemExit):
                omadrives.cmd_poweroff(SimpleNamespace(dev="/dev/test1"))
        self.assertEqual(json.loads(output.getvalue())["error"], "device busy")
        runner.assert_called_once_with(["udisksctl", "unmount", "-b", "/dev/test1"])

    def test_human_size_uses_compact_units(self):
        self.assertEqual(omadrives.human_size(1024), "1K")
        self.assertEqual(omadrives.human_size(1024**2), "1M")

    def test_run_caps_output_bytes(self):
        result = omadrives.run([sys.executable, "-c", "print('x' * 1_000_000)"])
        self.assertLessEqual(len(result.stdout.encode()), omadrives.MAX_CAPTURE_BYTES)

    def test_rescan_timeout_is_inside_authorization(self):
        with patch.object(omadrives.os.path, "isdir", return_value=True), \
             patch.object(omadrives.os, "listdir", return_value=["host0"]), \
             patch.object(omadrives, "run", return_value=subprocess.CompletedProcess([], 0, "", "")) as runner, redirect_stdout(StringIO()):
            with self.assertRaises(SystemExit):
                omadrives.cmd_rescan(None)
        self.assertEqual(runner.call_args.args[0][:4], ["pkexec", "timeout", "--kill-after=5", "30"])

    def test_repair_waits_for_privileged_command(self):
        drive = {"fstype": "ext4", "mounted": False, "uuid": "original"}
        result = subprocess.CompletedProcess([], 0, "clean", "")
        with patch.object(omadrives, "find_drive", return_value=drive), \
             patch.object(omadrives.shutil, "which", return_value="/usr/bin/pkexec"), \
             patch.object(omadrives, "run", return_value=result) as runner, redirect_stdout(StringIO()):
            with self.assertRaises(SystemExit):
                omadrives.cmd_repair(SimpleNamespace(dev="/dev/test1", uuid="original"))
        runner.assert_called_once_with(["pkexec", "timeout", "--kill-after=5", "180", "fsck.ext4", "-y", "/dev/disk/by-uuid/original"], timeout=None)

    def test_repair_refuses_when_confirmed_filesystem_changed(self):
        drive = {"fstype": "ext4", "mounted": False, "uuid": "replacement"}
        with patch.object(omadrives, "find_drive", return_value=drive), \
             patch.object(omadrives.shutil, "which", return_value="/usr/bin/pkexec"), \
             patch.object(omadrives, "run") as runner, redirect_stdout(StringIO()):
            for uuid in ("original", "", "../sda1"):
                with self.assertRaises(SystemExit):
                    omadrives.cmd_repair(SimpleNamespace(dev="/dev/test1", uuid=uuid))
        runner.assert_not_called()

    def test_run_without_deadline_waits_for_completion(self):
        result = omadrives.run([sys.executable, "-c", "print('done')"], timeout=None)
        self.assertEqual((result.returncode, result.stdout.strip()), (0, "done"))

    def test_run_kills_on_timeout(self):
        result = omadrives.run(["sleep", "5"], timeout=1)
        self.assertNotEqual(result.returncode, 0)

    def test_run_times_out_when_descendant_holds_stdout(self):
        start = time.monotonic()
        result = omadrives.run(["sh", "-c", "sleep 2 & echo $!; sleep 2"], timeout=0.2)
        self.assertLess(time.monotonic() - start, 1.5)
        self.assertNotEqual(result.returncode, 0)
        pid = int(result.stdout.strip())
        stat_path = f"/proc/{pid}/stat"
        if os.path.exists(stat_path):
            with open(stat_path) as stat:
                self.assertEqual(stat.read().split()[2], "Z")

    def test_run_drains_both_streams(self):
        result = omadrives.run([sys.executable, "-c",
                               "import os; os.write(2, b'e' * 1000000); os.write(1, b'ok')"], timeout=3)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "ok")
        self.assertEqual(len(result.stderr), omadrives.MAX_CAPTURE_BYTES)

    def test_run_captures_stderr_and_returncode(self):
        result = omadrives.run(["ls", "/definitely/not/here"])
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(result.stderr.strip())

    def test_partition_walk_skips_swap_and_keeps_mounted_unknown_fs(self):
        node = {
            "name": "disk",
            "children": [
                {"name": "swap", "fstype": "swap"},
                {"name": "mounted", "mountpoints": ["/media/usb"]},
            ],
        }
        found = list(omadrives.iter_partitions(node))
        self.assertEqual([item["name"] for item in found], ["mounted"])

    def test_removable_detection_includes_unformatted_media(self):
        self.assertTrue(omadrives.has_removable_devices({
            "blockdevices": [{"name": "sdb", "rm": True, "type": "disk"}],
        }))
        self.assertFalse(omadrives.has_removable_devices({
            "blockdevices": [{"name": "zram0", "rm": True, "type": "disk"}],
        }))


    def test_btrfs_root_reports_slash_and_is_system(self):
        data = {"blockdevices": [{
            "name": "nvme0n1", "path": "/dev/nvme0n1", "type": "disk",
            "children": [{
                "name": "root", "path": "/dev/mapper/root", "type": "crypt", "fstype": "btrfs",
                "mountpoints": ["/var/cache/pacman/pkg", "/home", "/"],
            }],
        }]}
        drive = omadrives.collect_drives(data)[0]
        self.assertEqual(drive["mountpoint"], "/")
        self.assertTrue(drive["system"])

if __name__ == "__main__":
    unittest.main()
