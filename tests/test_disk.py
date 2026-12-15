"""The Freebox disk missing when a recording starts, or lost while it runs."""
import os
import time
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest import mock

from tests.test_recover import Base
from fbxrec import app, recorder
from fbxrec.schedule import TZ, Occurrence


def wait(cond, timeout=15):
    end = time.monotonic() + timeout
    while not cond():
        if time.monotonic() > end:
            raise AssertionError("timeout")
        time.sleep(0.02)


class DiskBase(Base):
    def setUp(self):
        super().setUp()
        os.environ["FAKE_GROW"] = "1"
        self.d.now = lambda: datetime.now(TZ)
        self.d.store.delete(self.sched["id"])
        self.away = self.out + ".away"
        for p in (mock.patch.object(recorder, "RETRY_DELAY", 0.1),
                  mock.patch.object(recorder, "DISK_ALERT_S", 0.3, create=True)):
            p.start()
            self.addCleanup(p.stop)

    def unmount(self):
        os.rename(self.out, self.away)
        with open(self.out, "w"):   # nothing can be created there, even by root
            pass

    def mount(self):
        os.remove(self.out)
        os.rename(self.away, self.out)

    def rec(self, seconds):
        now = datetime.now(TZ)
        o = Occurrence("a" * 12, "NOPLP", 201, "sd", now, now + timedelta(seconds=seconds), now, "France 2")
        kw = {"on_disk_wait": self.d.on_disk_wait} if hasattr(self.d, "on_disk_wait") else {}
        r = recorder.Recording(o, self.out, self.d.results, on_done=self.d.on_result, journal=self.d.active, **kw)
        r.start()
        return r


class Missing(DiskBase):
    def test_recording_starts_when_the_disk_comes_back(self):
        self.unmount()
        r = self.rec(6)
        time.sleep(1)
        self.assertTrue(r.is_alive())
        self.assertIn("disque de la Freebox est inaccessible, « NOPLP »", self.sms[0])
        self.mount()
        r.join(20)
        res, = self.results()
        self.assertEqual((res["state"], res["segments"]), ("done", 1))
        self.assertGreater(res["size"], 188)
        self.assertNotIn("disk_error", res)
        self.assertIn("late_s", res)
        self.assertEqual(len([m for m in self.sms if "inaccessible, «" in m]), 1)

    def test_disk_never_back(self):
        self.unmount()
        self.rec(1.5).join(20)
        res, = self.results()
        self.assertEqual((res["state"], res["file"]), ("failed", None))
        self.assertIn("échec, le disque de la Freebox est resté inaccessible", self.sms[-1])

    def test_stop_while_waiting(self):
        self.unmount()
        r = self.rec(60)
        time.sleep(0.3)
        r.stop()
        r.join(5)
        self.assertFalse(r.is_alive())

    def test_late_start_is_told(self):
        info = {"name": "NOPLP", "channel": "France 2", "show_start": "2026-12-08T18:40:00+01:00",
                "state": "done", "gaps": 0}
        self.assertIn("commencé avec 12 min de retard", app.alert_text(dict(info, late_s=750)))
        self.assertIsNone(app.alert_text(dict(info, late_s=20)))

    def test_long_cut_is_told_short_reconnect_is_not(self):
        info = {"name": "NOPLP", "channel": "France 2", "show_start": "2026-12-08T18:40:00+01:00",
                "state": "done", "gaps": 0, "reconnects": 1}
        self.assertIn("47 s manquantes", app.alert_text(dict(info, cut_s=47)))
        self.assertIsNone(app.alert_text(dict(info, cut_s=6)))


class LostWhileRecording(DiskBase):
    def test_what_was_recorded_is_not_overwritten(self):
        r = self.rec(8)
        part0 = os.path.join(self.dir, os.path.basename(r.base) + ".part0.ts")
        wait(lambda: os.path.exists(part0) and os.path.getsize(part0) > 188)
        self.unmount()
        # the disk must come back between two attempts: that is when the old code lost the first part
        with mock.patch.object(recorder, "RETRY_DELAY", 1.5):
            first = r.proc
            first.kill()
            wait(lambda: r.proc is not first and r.proc.poll() is not None)   # an attempt failed
            time.sleep(0.5)
            with open(os.path.join(self.away, "NOPLP", os.path.basename(part0)), "r+b") as f:
                f.write(b"FIRST")
            self.mount()
        r.join(20)
        res, = self.results()
        with open(res["file"], "rb") as f:
            self.assertEqual(f.read(5), b"FIRST")
        self.assertEqual(res["segments"], 2)
        self.assertGreaterEqual(res["cut_s"], 2)   # lost between the parts, invisible to pts_gaps
        self.assertEqual(self.files(), [os.path.basename(res["file"])])

    def test_lost_twice_counts_only_the_time_without_capture(self):
        with mock.patch.object(recorder, "STALL_TIMEOUT", 0.8):   # = the size is polled every 0.4 s
            r = self.rec(12)
            for i in range(2):
                wait(lambda: r.proc and r.proc.poll() is None and getattr(r, "wrote", False))
                time.sleep(2.5)
                self.unmount()
                first = r.proc
                first.kill()
                wait(lambda: r.proc is not first and r.proc.poll() is not None)
                self.mount()
            r.join(30)
        res, = self.results()
        self.assertEqual(res["segments"], 3)
        self.assertLessEqual(res["cut_s"], 3)   # 5 s or more if the second part were counted as lost

    def test_still_missing_at_the_end_is_left_to_recovery(self):
        r = self.rec(3)
        part0 = os.path.join(self.dir, os.path.basename(r.base) + ".part0.ts")
        wait(lambda: os.path.exists(part0) and os.path.getsize(part0) > 188)
        self.unmount()
        r.proc.kill()
        r.join(20)
        self.assertEqual((self.results(), len(self.d.active.all())), ([], 1))   # not "nothing recorded"
        self.mount()
        os.utime(part0, (time.time() - 300,) * 2)
        self.d.recover_step()
        res, = self.results()
        self.assertEqual((res["state"], res["segments"]), ("interrupted", 1))


class Mount(DiskBase):
    def setUp(self):
        super().setUp()
        from fbxrec import disk
        self.disk, self.calls, self.rc = disk, [], 0
        self.fstab, self.mounts = (os.path.join(self.tmp.name, n) for n in ("fstab", "mounts"))
        self.point = os.path.join(self.tmp.name, "my disk")
        self.line = "//mafreebox.freebox.fr/x\t" + self.point.replace(" ", "\\040") + "\tcifs\tguest,nofail\t0\t0\n"
        self.write(self.fstab, "# comment\n\nUUID=1 / ext4 defaults 0 1\n" + self.line)
        self.write(self.mounts, "/dev/vda1 / ext4 rw 0 0\n")

        def run(cmd, **kw):
            self.calls.append(cmd)
            return SimpleNamespace(returncode=self.rc, stdout="", stderr="mount error(113)")
        for k, v in (("FSTAB", self.fstab), ("MOUNTS", self.mounts), ("run", run)):
            p = mock.patch.object(disk, k, v)
            p.start()
            self.addCleanup(p.stop)

    def write(self, path, text):
        with open(path, "w") as f:
            f.write(text)

    def test_mounted_again_only_when_missing(self):
        out = self.point + "/Enregistrements TV"
        self.assertTrue(self.disk.remount(out))
        self.assertEqual(self.calls, [["sudo", "-n", "timeout", "60", "mount", self.point]])
        self.rc = 32
        self.assertFalse(self.disk.remount(out))
        self.write(self.mounts, self.line)
        self.assertFalse(self.disk.remount(out))
        self.assertEqual(len(self.calls), 2)

    def test_folder_outside_the_share(self):
        for out in (self.out, self.point + "2/x"):
            self.assertIsNone(self.disk.missing(out))
        self.write(self.fstab, "#" + self.line)
        self.assertIsNone(self.disk.missing(self.point + "/x"))

    def test_never_writes_under_an_empty_mount_point(self):
        # the mount point may be writable: the recording would fill the VM's own disk
        os.makedirs(self.point)
        self.out = self.point + "/TV"
        r = self.rec(4)
        time.sleep(0.5)
        self.assertEqual(os.listdir(self.point), [])
        self.write(self.mounts, self.line)
        r.join(20)
        self.assertEqual(self.results()[0]["state"], "done")


if __name__ == "__main__":
    unittest.main()
