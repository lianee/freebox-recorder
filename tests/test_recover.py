import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
os.environ["FBXREC_FFMPEG"] = os.path.join(HERE, "fake_ffmpeg.py")
os.environ["FBXREC_FFPROBE"] = os.path.join(HERE, "fake_ffprobe.py")

from fbxrec import app, recorder  # noqa: E402
from fbxrec.schedule import TZ, Occurrence, validate  # noqa: E402
from tests.test_app import NOPLP, PLAYLIST  # noqa: E402

LABEL = "2026-12-08 18h40 - France 2"   # a Tuesday
CUT = datetime(2026, 12, 8, 20, 4, 13, tzinfo=TZ)
BACK = datetime(2026, 12, 8, 21, 26, tzinfo=TZ)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.out = os.path.join(self.tmp.name, "out")
        self.dir = os.path.join(self.out, "NOPLP")
        os.makedirs(self.dir)
        for k in ("FAKE_RUN", "FAKE_NOFRA", "FAKE_STALL_ONCE", "FAKE_GROW", "FAKE_CONVERT", "FAKE_LOG",
                  "FAKE_MKV_DURATION", "FBXREC_CONVERT"):
            os.environ.pop(k, None)
        self.restart()
        self.sched = validate(NOPLP)
        self.d.store.put(self.sched)

    def tearDown(self):
        self.tmp.cleanup()

    def restart(self, now=BACK):
        """A new process on the same data and disk."""
        self.d = app.Daemon(self.tmp.name, self.out, now=lambda: now)
        self.sms = []
        self.d.sms.alert = self.sms.append

    def put(self, name, data=b"G" * 188, when=CUT, folder=None):
        p = os.path.join(folder or self.dir, name)
        with open(p, "wb") as f:
            f.write(data)
        os.utime(p, (when.timestamp(), when.timestamp()))
        return p

    def journal(self, label=LABEL, **kw):
        show = datetime(2026, 12, 8, 18, 40, tzinfo=TZ)
        info = {"key": f"{self.sched['id']}@{show.isoformat()}", "name": "NOPLP", "channel": "France 2",
                "service": 201, "show_start": show.isoformat(), "end": "2026-12-08T19:05:00+00:00",
                "stalls": 0, "missed": 0, "state": "recording", "instant": False, **kw}
        self.d.active.put({"id": os.path.join(self.dir, label), "info": info})

    def results(self):
        if not os.path.exists(self.d.results):
            return []
        with open(self.d.results) as f:
            return [json.loads(l) for l in f]

    def files(self):
        return sorted(os.listdir(self.dir))


class Recover(Base):
    def test_2026_12_08_slot_over_at_restart(self):
        # Freebox restarted during NOPLP, VM back at 21:26: the .part0.ts stayed there for ever,
        # written by a version without a journal. idle_step replaced convert_step in the loops.
        self.put(LABEL + ".part0.ts")
        getattr(self.d, "idle_step", self.d.convert_step)()
        self.assertEqual(self.files(), [LABEL + ".mkv"])
        r, = self.results()
        self.assertEqual((r["state"], r["name"], r["channel"], r["service"], r["segments"], r["gaps"], r["size"]),
                         ("interrupted", "NOPLP", "France 2", 201, 1, 1, 188))
        self.assertEqual(r["key"], f"{self.sched['id']}@2026-12-08T18:40:00+01:00")
        self.assertEqual(r["end"], "2026-12-08T19:02:00+00:00")
        self.assertEqual(len(self.sms), 1)
        self.assertIn("« NOPLP » du 08/12 18h40 (France 2) : interrompu vers 20h04", self.sms[0])
        self.assertTrue(self.d.recent_results()[0]["file"].endswith(".mkv"))
        self.d.idle_step()                       # reported once
        self.assertEqual((len(self.results()), len(self.sms)), (1, 1))

    def test_journal_entry_used_then_removed(self):
        self.journal(name="NOPLP", end="2026-12-08T19:30:00+00:00")   # end moved by hand
        self.d.store.delete(self.sched["id"])                          # schedule gone since
        self.put(LABEL + ".part0.ts")
        self.d.recover_step()
        r, = self.results()
        self.assertEqual((r["state"], r["service"], r["end"]), ("interrupted", 201, "2026-12-08T19:30:00+00:00"))
        self.assertEqual(self.d.active.all(), [])

    def test_unknown_schedule_described_by_the_file(self):
        self.d.store.delete(self.sched["id"])
        self.put(LABEL + ".part0.ts")
        self.d.recover_step()
        r, = self.results()
        self.assertEqual((r["name"], r["channel"], r["show_start"]),
                         ("NOPLP", "France 2", "2026-12-08T18:40:00+01:00"))
        self.assertNotIn("key", r)

    def test_parts_joined_in_numeric_order_empty_one_dropped(self):
        for i in range(11):
            self.put(f"{LABEL}.part{i}.ts", b"" if i == 3 else bytes([65 + i]))
        self.d.recover_step()
        self.assertEqual(self.files(), [LABEL + ".ts"])
        with open(os.path.join(self.dir, LABEL + ".ts"), "rb") as f:
            self.assertEqual(f.read(), b"ABCEFGHIJK")
        r, = self.results()
        self.assertEqual((r["segments"], r["reconnects"]), (10, 9))

    def test_only_an_empty_part(self):
        self.journal()
        self.put(LABEL + ".part0.ts", b"")
        self.d.recover_step()
        self.assertEqual(self.files(), [])
        self.assertEqual([r["state"] for r in self.results()], ["failed"])
        self.assertIn("rien n'a été enregistré", self.sms[0])
        self.assertEqual(self.d.active.all(), [])

    def test_finished_file_with_the_same_name_is_kept(self):
        for ext in (".ts", ".mkv"):   # beside a .mkv, convert.py would delete the .ts as already converted
            with self.subTest(ext):
                old = self.put(LABEL + ext, b"OLD")
                self.put(LABEL + ".part0.ts", b"NEW")
                self.put(LABEL + " (2).mkv", b"OTHER")
                self.d.recover_step()
                self.assertEqual(self.files(), sorted([LABEL + ext, LABEL + " (2).mkv", LABEL + " (3).ts"]))
                with open(old, "rb") as f:
                    self.assertEqual(f.read(), b"OLD")
                for f in self.files():
                    os.remove(os.path.join(self.dir, f))

    def test_resumed_in_a_second_file(self):
        # restarted within the slot: the rest is in "(2)", finished normally
        self.journal()
        self.put(LABEL + ".part0.ts")
        second = self.put(LABEL + " (2).ts")
        with open(self.d.results, "w") as f:
            f.write(json.dumps({"key": self.d.active.all()[0]["info"]["key"], "file": second}) + "\n")
        self.d.recover_step()
        self.assertEqual(self.files(), [LABEL + " (2).ts", LABEL + ".ts"])
        self.assertIn("puis repris dans un autre fichier", self.sms[0])

    def test_cut_twice(self):
        self.journal()
        self.journal(LABEL + " (2)")
        self.put(LABEL + ".part0.ts", b"")
        self.put(LABEL + " (2).part0.ts")
        self.d.recover_step()
        self.assertEqual(self.files(), [LABEL + " (2).ts"])
        r, = self.results()                       # something was recorded: no "failed" for the empty one
        self.assertEqual(r["state"], "interrupted")
        self.assertNotIn("repris", self.sms[0])

    def test_cut_while_measuring_after_the_end(self):
        self.journal()
        self.put(LABEL + ".ts")
        self.d.recover_step()
        r, = self.results()
        self.assertEqual((r["state"], os.path.basename(r["file"])), ("done", LABEL + ".ts"))
        self.journal()                            # cut between the result and the journal
        self.d.recover_step()
        self.assertEqual((len(self.results()), self.d.active.all()), (1, []))

    def test_waits_for_the_end_of_the_slot(self):
        self.put(LABEL + ".part0.ts")
        self.restart(CUT - timedelta(minutes=30))
        self.d.recover_step()
        self.assertEqual(self.files(), [LABEL + ".part0.ts"])
        self.restart()
        item = {"id": "b" * 12, "service": 201, "channel": "France 2", "flavour": "sd",
                "start": "2026-12-08T17:30:00+00:00", "end": "2026-12-08T21:00:00+00:00"}
        for store, it in ((self.d.instant, item), (self.d.ends, {"id": "x@y", "end": item["end"]})):
            store.put(it)                         # instant recording, or end moved after the slot
            self.d.recover_step()
            self.assertEqual(self.files(), [LABEL + ".part0.ts"])
            store.delete(it["id"])
        self.d.recover_step()
        self.assertEqual(self.files(), [LABEL + ".ts"])

    def test_growing_part_untouched(self):
        self.put(LABEL + ".part0.ts", when=datetime.now(TZ))
        self.journal()
        self.d.recover_step()
        self.assertEqual((self.files(), self.results()), ([LABEL + ".part0.ts"], []))
        self.assertEqual(len(self.d.active.all()), 1)

    def test_live_recording_untouched(self):
        # even when busy() missed it (a recording started just after the check) and its part is old
        self.put(LABEL + ".part0.ts")
        self.journal()
        live = mock.Mock(base=os.path.join(self.dir, LABEL))
        live.is_alive.return_value = True
        self.d.running["k"] = live
        self.d.recover_step()                     # busy
        with mock.patch.object(self.d, "busy", return_value=None):
            self.d.recover_step()
        self.assertEqual((self.files(), self.results()), ([LABEL + ".part0.ts"], []))

    def test_disk_mounted_late(self):
        self.journal()
        self.put(LABEL + ".part0.ts")
        os.rename(self.out, self.out + ".away")
        self.d.recover_step()
        self.assertEqual((self.results(), self.sms, len(self.d.active.all())), ([], [], 1))
        os.rename(self.out + ".away", self.out)
        self.d.recover_step()
        self.assertEqual(self.files(), [LABEL + ".ts"])

    def test_disk_error_concludes_nothing_and_retries_later(self):
        self.journal()
        self.put(LABEL + ".part0.ts", b"A")
        self.put(LABEL + ".part1.ts", b"B")
        with mock.patch.object(recorder.os, "replace", side_effect=OSError(5, "I/O error")):
            self.d.recover_step()
        self.assertEqual((self.results(), self.sms, len(self.d.active.all())), ([], [], 1))
        self.assertIn(LABEL + ".part1.ts", self.files())
        self.d.recover_step()                     # not hammered
        self.assertEqual(self.results(), [])
        self.d.recover_after = 0
        self.d.recover_step()
        self.assertEqual(self.files(), [LABEL + ".ts"])

    def test_unreadable_journal_and_results(self):
        for p in (self.d.active.path, self.d.results):
            with open(p, "w") as f:
                f.write('[{"id": \n')
        self.put(LABEL + ".part0.ts")
        self.d.recover_step()
        self.assertEqual(self.files(), [LABEL + ".ts"])
        self.assertEqual(self.d.active.all(), [])

    def test_foreign_files_ignored(self):
        kept = os.path.join(self.out, "_morceaux")
        os.makedirs(kept)
        self.put(LABEL + ".part0.ts", folder=kept)
        self.put("film.part1.ts")
        self.put("2026-13-45 18h40 - France 2.part0.ts")
        self.d.recover_step()
        self.assertEqual(len(self.files()), 2)
        self.assertEqual(os.listdir(kept), [LABEL + ".part0.ts"])
        self.assertEqual(self.results(), [])

    def test_conversion_disabled(self):
        self.put(LABEL + ".part0.ts")
        with mock.patch.dict(os.environ, FBXREC_CONVERT="0"):
            self.d.idle_step()
        self.assertEqual(self.files(), [LABEL + ".ts"])

    def test_unreadable_video_is_not_reported_as_intact(self):
        self.put(LABEL + ".part0.ts")
        with mock.patch.object(recorder, "FFPROBE", "true"):   # no output, like ffprobe on garbage
            self.d.recover_step()
        self.assertIsNone(self.results()[0]["gaps"])
        self.assertIn("trous non mesurés", self.sms[0])


class Journal(Base):
    def occ(self, seconds):
        now = datetime.now(TZ)
        return Occurrence("a" * 12, "NOPLP", 201, "sd", now, now + timedelta(seconds=seconds), now, "France 2")

    def test_entry_lives_as_long_as_the_recording(self):
        r = recorder.Recording(self.occ(60), self.out, self.d.results, journal=self.d.active)
        r.start()
        time.sleep(0.7)
        end = datetime.now(TZ) + timedelta(seconds=90)
        r.set_end(end)
        e, = self.d.active.all()
        self.assertEqual((e["id"], e["info"]["end"]), (r.base, end.isoformat()))
        r.stop()
        r.join(10)
        self.assertEqual(self.d.active.all(), [])

    def test_broken_journal_does_not_stop_a_recording(self):
        with open(self.d.active.path, "w") as f:
            f.write("{")
        r = recorder.Recording(self.occ(3), self.out, self.d.results, journal=self.d.active)
        with self.assertLogs("fbxrec", "ERROR"):
            r.start()
            r.join(20)
        self.assertEqual(self.results()[0]["state"], "done")

    def test_new_recording_never_takes_the_name_of_a_converted_one(self):
        o = self.occ(3)
        label = o.show_start.strftime("%Y-%m-%d %Hh%M") + " - France 2"
        self.put(label + ".mkv")
        r = recorder.Recording(o, self.out, self.d.results)
        self.assertTrue(r.base.endswith(" (2)"))

    def test_killed_process_then_restart(self):
        # the real thing: a process recording, SIGKILLed with its ffmpeg, then a new one
        code = ("import sys,time; from fbxrec import app; d=app.Daemon(sys.argv[1], sys.argv[2]);"
                f"d.channels=app.parse_playlist({PLAYLIST!r});"
                "d.start_instant({'service':201,'minutes':1}); time.sleep(60)")
        env = dict(os.environ, FAKE_GROW="1")
        p = subprocess.Popen([sys.executable, "-c", code, self.tmp.name, self.out], env=env,
                             cwd=os.path.dirname(HERE), start_new_session=True)
        folder = os.path.join(self.out, app.INSTANT_NAME)
        end = time.monotonic() + 20
        while time.monotonic() < end:
            parts = os.listdir(folder) if os.path.isdir(folder) else []
            if parts and os.path.getsize(os.path.join(folder, parts[0])) > 188:
                break
            time.sleep(0.1)
        os.killpg(p.pid, signal.SIGKILL)
        p.wait()
        part, = os.listdir(folder)
        self.assertTrue(part.endswith(".part0.ts"))
        self.restart(datetime.now(TZ) + timedelta(minutes=5))
        self.d.store.delete(self.sched["id"])     # its real slot must not make the test wait
        os.utime(os.path.join(folder, part), (time.time() - 300,) * 2)
        self.d.step()                             # the slot is over: not resumed
        self.assertEqual(self.d.running, {})
        self.d.idle_step()
        r, = self.results()
        self.assertEqual((r["state"], r["instant"], r["channel"], r["service"]),
                         ("interrupted", True, "France 2", 201))
        self.assertEqual([f.rsplit(".", 1)[1] for f in os.listdir(folder)], ["mkv"])


if __name__ == "__main__":
    unittest.main()
