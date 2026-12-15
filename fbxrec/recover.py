"""Finalize recordings cut by a crash (service killed, VM or Freebox restarted).

A recording writes "<base>.partN.ts" and only gets its final name when it ends. On 2026-12-08 the
Freebox lost its disk and was restarted during a show: the slot was over when the VM came back,
so the part stayed as it was, never converted, listed nor reported.

What is known of such a recording comes from the journal (active.json, written when a capture
starts, removed when it ends). Without an entry, from the file itself: folder = name, file
name = show start + channel, and the schedule that matches them if it still exists."""
import logging
import os
import re
import time
from datetime import datetime

from . import schedule as sch
from .recorder import assemble, pts_gaps, taken
from .retention import folders

log = logging.getLogger("fbxrec")
PART_RE = re.compile(r"^(.+)\.part(\d+)\.ts$")
LABEL_RE = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}h\d{2}) - (.+?)(?: \(\d+\))?$")
MIN_AGE_S = 120   # a part written more recently may still be growing


def parts_of(base):
    """Parts of one recording in capture order (part10 after part9). Raises OSError when the
    folder cannot be read: "no part" must never be concluded from a disk that does not answer."""
    folder, label = os.path.split(base)
    try:
        names = os.listdir(folder)
    except FileNotFoundError:
        return []
    found = [(int(m.group(2)), os.path.join(folder, n)) for n in names
             if (m := PART_RE.match(n)) and m.group(1) == label]
    return [p for _, p in sorted(found)]


def orphan_bases(out_root):
    """Bases of every part named like a recording, in the folders the app manages."""
    bases = set()
    for name in folders(out_root):
        folder = os.path.join(out_root, name)
        for n in os.listdir(folder):
            m = PART_RE.match(n)
            if m and LABEL_RE.match(m.group(1)):
                bases.add(os.path.join(folder, m.group(1)))
    return bases


def describe(base, schedules, adjust=lambda s, o: o):
    """Result fields of a recording known only by its file, or None if the date is not one."""
    name = os.path.basename(os.path.dirname(base))
    stamp, channel = LABEL_RE.match(os.path.basename(base)).groups()
    try:
        show = datetime.strptime(stamp, "%Y-%m-%d %Hh%M").replace(tzinfo=sch.TZ)
    except ValueError:
        return None
    info = {"name": name, "channel": channel, "show_start": show.isoformat()}
    for s in schedules:
        if s["name"] == name and s["channel"].replace("/", "-") == channel:
            o = sch.occurrence_on(s, show.date())
            if o and o.show_start == show:
                o = adjust(s, o)
                info.update(key=o.key, channel=o.channel, service=o.service,
                            start=o.start.isoformat(), end=o.end.isoformat(), instant=False)
                break
    return info


def resumed(base, others):
    """The service restarted within the slot and went on in "<base> (n)" (recorder._bump)."""
    def split(b):
        m = re.match(r"^(.+) \((\d+)\)$", b)
        return (m.group(1), int(m.group(2))) if m else (b, 1)
    root, i = split(base)
    return any(r == root and n > i for r, n in map(split, others))


def final_base(base):
    """Where to put the recovered file: its own name, or "(n)" if a finished file has it."""
    if not taken(base):
        return base
    root, i = re.sub(r" \(\d+\)$", "", base), 2
    while taken(f"{root} ({i})") or os.path.exists(f"{root} ({i}).part0.ts"):
        i += 1
    return f"{root} ({i})"


def finalize(base, info):
    """Turn what is on the disk into a finished recording. Returns the completed info, "wait" if
    a part was written too recently, or None if there is nothing to keep."""
    parts = parts_of(base)
    stats = [(p, os.stat(p)) for p in parts]
    if any(time.time() - st.st_mtime < MIN_AGE_S for _, st in stats):
        return "wait"
    full = [p for p, st in stats if st.st_size]
    info = dict(info)
    info.pop("part", None)
    if full:
        until = max(st.st_mtime for _, st in stats if st.st_size)
        info.update(state="interrupted", segments=len(full), reconnects=len(full) - 1,
                    recorded_until=datetime.fromtimestamp(until, sch.TZ).isoformat(timespec="seconds"))
        # measured before the file gets its final name: a crash meanwhile leaves the parts to redo
        info["file"] = assemble(full, final_base(base) + ".ts", lambda src: info.update(
            size=os.path.getsize(src), **pts_gaps(src)))
    else:
        # cut after the end of the capture, while its gaps were being measured: the file is whole
        done = next((base + e for e in (".ts", ".mkv") if os.path.exists(base + e)), None)
        if done:
            info.update(state="done", file=done, size=os.path.getsize(done), **pts_gaps(done))
    for p, st in stats:
        if not st.st_size:
            os.remove(p)
    return info if info.get("file") else None
