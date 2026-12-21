"""Archive retention: delete recordings older than a number of days, then the oldest ones until the archive fits a
size limit. Pure planning here; the server applies the plan (files, their sidecars, MongoDB documents)."""
import os

SIDECARS = (".transcript.json", ".call.json")


def plan(files, now, max_days=0, max_bytes=0):
    """files: [(path, mtime, size)] of recordings (sidecars excluded). Returns the paths to delete, oldest first.
    max_days / max_bytes of 0 switch that limit off."""
    files = sorted(files, key=lambda f: f[1])
    out = []
    if max_days and max_days > 0:
        cutoff = now - max_days * 86400
        out = [f for f in files if f[1] < cutoff]
    if max_bytes and max_bytes > 0:
        kept = [f for f in files if f not in out]
        total = sum(f[2] for f in kept)
        for f in kept:
            if total <= max_bytes:
                break
            out.append(f)
            total -= f[2]
    return [f[0] for f in out]


def delete(path, archive_dir):
    """Remove a recording with its sidecars, and its day folder once empty (never the archive folder itself).
    Returns the bytes freed."""
    freed = 0
    for p in [path] + [path + s for s in SIDECARS]:
        try:
            freed += os.path.getsize(p)
            os.remove(p)
        except OSError:
            pass
    folder = os.path.dirname(path)
    if os.path.abspath(folder) == os.path.abspath(archive_dir):
        return freed
    try:
        if not os.listdir(folder):
            os.rmdir(folder)
    except OSError:
        pass
    return freed
