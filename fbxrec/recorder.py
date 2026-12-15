"""Recording engine: segmented ffmpeg capture with reconnect, then integrity stats."""
import json
import logging
import os
import re
import subprocess
import threading
import time
from datetime import datetime

from . import disk
from .schedule import TZ

log = logging.getLogger("fbxrec")
FFMPEG = os.environ.get("FBXREC_FFMPEG", "ffmpeg")
FFPROBE = os.environ.get("FBXREC_FFPROBE", "ffprobe")
URL = "rtsp://mafreebox.freebox.fr/fbxtv_pub/stream?namespace=1&service={service}&flavour={flavour}"
RETRY_DELAY = float(os.environ.get("FBXREC_RETRY_DELAY", "5"))
# output not growing for this long = ffmpeg hung (2026-10-18: Freebox disk share stalled, the RTSP
# input died and ffmpeg waited forever, ignoring SIGTERM): kill it, the run loop retries
STALL_TIMEOUT = float(os.environ.get("FBXREC_STALL_TIMEOUT", "60"))

DISK_ALERT_S = 60   # the Freebox disk missing for this long when a recording should start: SMS


def safe_dirname(name):
    # names are validated upstream (no slash, no ".."); this guards the filesystem anyway
    if "/" in name or name in ("", ".", ".."):
        raise ValueError(f"unsafe name: {name!r}")
    return name


def taken(base):
    """A finished recording has this name (converted or not: a .ts beside a .mkv of the same
    name is deleted by convert.py as already converted)."""
    return os.path.exists(base + ".ts") or os.path.exists(base + ".mkv")


def write_result(path, info):
    info["finished"] = datetime.now(TZ).isoformat(timespec="seconds")
    with open(path, "a") as f:
        f.write(json.dumps(info, ensure_ascii=False) + "\n")


class Recording(threading.Thread):
    def __init__(self, occ, out_root, results_path, now=lambda: datetime.now(TZ), on_done=None, journal=None,
                 on_disk_wait=None):
        super().__init__(daemon=True, name=f"rec-{occ.key}")
        self.occ, self.now, self.on_done = occ, now, on_done
        self.out_root, self.on_disk_wait = out_root, on_disk_wait
        self.journal, self.reserved = journal, False   # recordings in progress, for recover.py
        self.end = occ.end   # may move while recording (set_end), the capture loop stops ffmpeg there
        self.dir = os.path.join(out_root, safe_dirname(occ.name))
        stamp = occ.show_start.strftime("%Y-%m-%d %Hh%M")
        # the folder already carries the show name: the file gets date first (sorts by date) + channel.
        # A few playlist names contain "/" (e.g. "TeleBom/TeleDom"): shown as "-" in the file name.
        label = f"{stamp} - {occ.channel.replace('/', '-')}"
        self.label, self.base = label, os.path.join(self.dir, label)
        # restarted mid-slot (daemon or VM reboot): never overwrite the first part
        self.next_i = 2
        while taken(self.base) or os.path.exists(self.base + ".part0.ts"):
            self._bump()
        self.results_path = results_path
        self.proc = None
        self.stopped = threading.Event()
        self.info = {"key": occ.key, "name": occ.name, "channel": occ.channel, "service": occ.service, "show_start": occ.show_start.isoformat(),
                     "start": occ.start.isoformat(), "end": occ.end.isoformat(),
                     "segments": 0, "reconnects": 0, "stalls": 0, "missed": 0, "corrupt": 0,
                     "audio": "fra", "state": "recording"}

    def _bump(self):
        self.base = os.path.join(self.dir, f"{self.label} ({self.next_i})")
        self.next_i += 1

    def _reserve(self):
        """Claim the first part atomically: two recordings of the same channel started in the
        same second got the same name and both ffmpeg wrote one file (2026-10-20)."""
        while True:
            if not taken(self.base):
                try:
                    os.close(os.open(self.base + ".part0.ts", os.O_CREAT | os.O_EXCL | os.O_WRONLY))
                    if not taken(self.base):
                        return
                    os.remove(self.base + ".part0.ts")   # recover.py just gave that name to an older part
                except FileExistsError:
                    pass
            self._bump()

    def _journal(self, active):
        """Best effort: recover.py can do without, a recording must not fail for it."""
        if not self.journal:
            return
        try:
            if active:
                self.journal.put({"id": self.base, "info": dict(self.info)})
            else:
                self.journal.delete(self.base)
        except (OSError, ValueError):
            log.exception("%s: journal of recordings in progress", self.occ.key)

    def set_end(self, end):
        self.end = end
        self.info["end"] = end.isoformat()
        if self.reserved:
            self._journal(True)

    def stop(self):
        self.stopped.set()
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()

    def _capture(self, part, audio_map):
        cmd = [FFMPEG, "-nostdin", "-v", "warning", "-rtsp_transport", "udp",
               "-i", URL.format(service=self.occ.service, flavour=self.occ.flavour),
               "-map", "0:v:0", "-map", audio_map, "-c", "copy",
               "-f", "mpegts", "-y", part]
        self.proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
                                     errors="replace")
        # no -t: the end can move while recording, so this loop ends the capture itself
        size, grown, err = -1, time.monotonic(), ""
        self.wrote = False   # seen growing: the file may be out of sight afterwards, gone with the disk
        while True:
            remaining = (self.end - self.now()).total_seconds()
            try:
                _, err = self.proc.communicate(timeout=max(0.2, min(5, STALL_TIMEOUT / 2, remaining)))
                break
            except subprocess.TimeoutExpired:   # retrying communicate() loses no output
                pass
            if (self.end - self.now()).total_seconds() <= 0:
                self.proc.terminate()   # repeated each turn; a hung ffmpeg is killed by the watchdog below
            cur = os.path.getsize(part) if os.path.exists(part) else 0
            self.wrote = self.wrote or cur > 0
            if cur != size:
                size, grown = cur, time.monotonic()
            elif time.monotonic() - grown > STALL_TIMEOUT:
                self.info["stalls"] += 1
                log.warning("%s: no data for %.0f s, killing ffmpeg", self.occ.key, STALL_TIMEOUT)
                self.proc.kill()
        return self.proc.returncode, err

    def _open_disk(self):
        """Create the first part, waiting for the Freebox disk until the end of the slot if it
        does not answer (app.py mounts it again meanwhile). False if it never came."""
        since, alerted = None, False
        while since is None or not self.stopped.is_set() and self.now() < self.end:
            try:
                disk.check(self.out_root)
                os.makedirs(self.dir, exist_ok=True)
                self._reserve()
                self.info.pop("disk_error", None)
                if since is not None:
                    self.info["late_s"] = round(time.monotonic() - since)
                    log.info("%s: disk back after %d s", self.occ.key, self.info["late_s"])
                return True
            except OSError as e:
                if since is None:
                    since = time.monotonic()
                    log.warning("%s: disk unavailable, waiting for it: %s", self.occ.key, e)
                self.info["disk_error"] = str(e)
            if not alerted and time.monotonic() - since >= DISK_ALERT_S:
                alerted = True
                if self.on_disk_wait:
                    self.on_disk_wait(self.info)
            self.stopped.wait(RETRY_DELAY)
        return False

    def run(self):
        if self._open_disk():
            self.reserved = True
            self._journal(True)
            self._record()
        else:
            self._finish([])

    def _record(self):
        parts, audio_map, n, retry = [], "0:a:m:language:fra", 0, False
        # time without capture: pts_gaps cannot see it, each part restarts its clock
        cut, last = 0.0, time.monotonic()   # last: end of the last capture that wrote something
        while not self.stopped.is_set():
            if (self.end - self.now()).total_seconds() < 2:
                break
            if retry:   # counted only once the new capture really starts: the slot may end during the delay
                self.info["reconnects"] += 1
                retry = False
            part = f"{self.base}.part{n}.ts"
            self.info["part"] = part   # the player may read the capture in progress
            began = time.monotonic()
            rc, err = self._capture(part, audio_map)
            self.info["missed"] += sum(int(x) for x in re.findall(r"missed (\d+) packets", err))
            self.info["corrupt"] += len(re.findall(r"orrupt", err))
            if "matches no streams" in err and audio_map.endswith("fra"):
                # channel without a French-tagged track: fall back to the first one, and say so
                log.warning("%s: no French audio track, using the first audio track", self.occ.key)
                audio_map, self.info["audio"] = "0:a:0", "first (no fra tag)"
                continue
            # a part that cannot be seen may be there with the disk gone: its number is never used
            # again, else ffmpeg would overwrite it once the disk is back
            size = os.path.getsize(part) if os.path.exists(part) else None
            if size or self.wrote:
                cut += began - last
                last = time.monotonic()
            if size != 0:
                parts.append(part)
                n += 1
            if self.stopped.is_set():
                break
            if (self.end - self.now()).total_seconds() >= 2:
                retry = True
                log.warning("%s: ffmpeg exited early (rc=%s): %s", self.occ.key, rc,
                            err.strip().splitlines()[-1:] or "")
                time.sleep(RETRY_DELAY)
        if not self.stopped.is_set():
            cut += time.monotonic() - last   # 0 unless the capture was down at the end
        self.info["cut_s"] = round(cut)
        self._journal(True)   # for recover.py if the disk is lost now
        try:
            disk.check(self.out_root)
            there = set(os.listdir(self.dir))
            parts = [p for p in parts if os.path.basename(p) in there]
            p0 = f"{self.base}.part0.ts"   # reserved by _reserve: do not leave it empty after a failure
            if not parts and os.path.basename(p0) in there and not os.path.getsize(p0):
                os.remove(p0)
            self._finish(parts)
        except OSError as e:   # the journal entry stays: recover.py finishes the work
            log.error("%s: disk lost at the end, to be finalized later: %s", self.occ.key, e)

    def _finish(self, parts):
        self.info.pop("part", None)
        self.info["segments"] = len(parts)
        self.info["file"] = assemble(parts, f"{self.base}.ts") if parts else None
        self.info["state"] = "stopped" if self.stopped.is_set() else "done"
        if self.info["file"]:
            self.info["size"] = os.path.getsize(self.info["file"])
            self.info.update(pts_gaps(self.info["file"]))
        else:
            self.info["state"] = "failed"
        write_result(self.results_path, self.info)
        self.reserved = False
        self._journal(False)
        log.info("%s: %s", self.occ.key, self.info)
        if self.on_done:
            self.on_done(self.info)


def assemble(parts, final, check=lambda src: None):
    """Join the parts into `final`, which only ever appears complete: a crash while copying leaves
    the parts and a .tmp, never a truncated .ts. check(path) runs just before the final name is given."""
    src = parts[0]
    if len(parts) > 1:
        src = final + ".tmp"
        try:
            # MPEG-TS segments can be concatenated byte for byte
            with open(src, "wb") as out:
                for p in parts:
                    with open(p, "rb") as f:
                        while chunk := f.read(1 << 20):
                            out.write(chunk)
        except OSError:
            if os.path.exists(src):
                os.remove(src)   # disk full: do not keep it full
            raise
    check(src)
    os.replace(src, final)
    if len(parts) > 1:
        for p in parts:
            os.remove(p)
    return final


def video_pts(path):
    """Timestamps of the video packets that have one, in file order (reads the whole file)."""
    r = subprocess.run([FFPROBE, "-v", "quiet", "-select_streams", "v:0", "-show_entries",
                        "packet=pts_time", "-of", "csv=p=0", path],
                       capture_output=True, text=True, timeout=3600)
    lines = (l.strip().rstrip(",") for l in r.stdout.splitlines())
    return [float(l) for l in lines if l and l != "N/A"]


def pts_gaps(path):
    """Count video timestamp gaps between 1 and 60 s (the PVR damage signature)."""
    try:
        pts = video_pts(path)
    except (OSError, subprocess.TimeoutExpired) as e:
        return {"gaps": None, "gap_error": str(e)}
    prev, gaps, missing = None, 0, 0.0
    for t in pts:
        if prev is not None and 1 < t - prev < 60:
            gaps += 1
            missing += t - prev
        prev = t
    if prev is None:   # unreadable file: "no gap" would be a lie
        return {"gaps": None, "gap_error": "no video timestamp"}
    return {"gaps": gaps, "missing_s": round(missing)}
