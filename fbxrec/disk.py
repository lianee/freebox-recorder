"""The Freebox disk share: is it mounted, and mount it again.

/etc/fstab has it "nofail", so the VM starts without it, but systemd tries only once: if the
Freebox is not ready at that moment, nothing mounts it later. Read from /etc/fstab and
/proc/self/mounts, never from the share itself, where a dead server blocks every call."""
import logging
import os
import re
import subprocess

log = logging.getLogger("fbxrec")
FSTAB, MOUNTS = "/etc/fstab", "/proc/self/mounts"
run = subprocess.run   # replaced in tests


def _cifs_points(path):
    with open(path) as f:
        rows = [l.split() for l in f if not l.lstrip().startswith("#")]
    # both files write a space as \040
    return [re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), r[1])
            for r in rows if len(r) >= 3 and r[2] == "cifs"]


def missing(out_root):
    """Mount point of the share that should hold out_root and is not mounted, else None."""
    out = os.path.abspath(out_root)
    try:
        points = [p for p in _cifs_points(FSTAB) if out == p or out.startswith(p.rstrip("/") + "/")]
    except FileNotFoundError:
        return None
    point = max(points, key=len, default=None)
    return point if point and point not in _cifs_points(MOUNTS) else None


def check(out_root):
    """Raises OSError when not mounted: writing there would fill the VM's own small disk."""
    point = missing(out_root)
    if point:
        raise OSError(f"{point} is not mounted")


def remount(out_root):
    """Mount the share if it is missing. True when it was just mounted."""
    point = missing(out_root)
    if not point:
        return False
    # timeout(1) runs as root too: this process could not kill a hung mount itself
    r = run(["sudo", "-n", "timeout", "60", "mount", point], capture_output=True, text=True)
    if r.returncode != 0:
        log.warning("%s is not mounted, mount failed: %s", point, (r.stderr or r.stdout).strip()[:200] or r.returncode)
        return False
    log.info("%s was not mounted: mounted again", point)
    return True
