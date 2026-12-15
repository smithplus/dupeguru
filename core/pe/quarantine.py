# This software is licensed under the "GPLv3" License as described in the "LICENSE" file,
# which should be included with this package. The terms are also available at
# http://www.gnu.org/licenses/gpl-3.0.html

"""Send pictures to a quarantine folder instead of deleting them.

A file at ``/Volumes/Disk/Album/IMG_1.CR3`` goes to ``/Volumes/Disk/_por-borrar/Album/IMG_1.CR3``:
same disk (a plain rename, nothing is copied), same relative path, so it's easy to put back. RAW
files take their ``.xmp`` sidecar with them. Nothing is ever overwritten: if the destination
exists, the file gets a `` (2)``, `` (3)``... suffix. Every move is appended to
``_por-borrar/_movidos.tsv``.

Usage is two steps on purpose: :func:`plan` computes what would happen (to show it and ask for
confirmation), :func:`execute` does it.
"""

import os
import time

from core.pe.fastblocks import RAW_EXTS, get_ext

QUARANTINE_DIRNAME = "_por-borrar"
LOG_NAME = "_movidos.tsv"


class QuarantineError(Exception):
    pass


def mount_point(path):
    path = os.path.realpath(os.path.abspath(path))
    while not os.path.ismount(path):
        parent = os.path.dirname(path)
        if parent == path:
            break
        path = parent
    return path


def quarantine_root_for(path):
    """``(root_of_relative_paths, quarantine_folder)`` for ``path``.

    On an external volume, the volume root. On the system disk, the home folder (we can't write
    at ``/``).
    """
    mount = mount_point(path)
    if mount == "/":
        home = os.path.realpath(os.path.expanduser("~"))
        real = os.path.realpath(path)
        if not real.startswith(home + os.sep):
            raise QuarantineError("No quarantine folder for %s (not on an external disk nor in the home folder)" % path)
        return home, os.path.join(home, QUARANTINE_DIRNAME)
    return mount, os.path.join(mount, QUARANTINE_DIRNAME)


def sidecars(path):
    """Sidecar files that belong to ``path`` (only RAW files have them): ``IMG_1.xmp``, ``IMG_1.CR3.xmp``."""
    if get_ext(path) not in RAW_EXTS:
        return []
    folder, name = os.path.split(path)
    stem = os.path.splitext(name)[0]
    wanted = {(stem + ".xmp").lower(), (name + ".xmp").lower()}
    try:
        entries = os.listdir(folder or ".")
    except OSError:
        return []
    return sorted(os.path.join(folder, e) for e in entries if e.lower() in wanted)


def _free_destination(dest, taken):
    if not os.path.lexists(dest) and dest not in taken:
        return dest
    base, ext = os.path.splitext(dest)
    i = 2
    while True:
        candidate = f"{base} ({i}){ext}"
        if not os.path.lexists(candidate) and candidate not in taken:
            return candidate
        i += 1


def plan(paths, root_for=None):
    """List of ``(source, destination)`` moves for ``paths`` and their sidecars.

    Raises :exc:`QuarantineError` if a path is already in quarantine or doesn't exist.
    ``root_for`` replaces :func:`quarantine_root_for` (tests).
    """
    root_for = root_for or quarantine_root_for
    moves = []
    taken = set()
    seen = set()
    for path in paths:
        path = os.path.abspath(str(path))
        if not os.path.isfile(path):
            raise QuarantineError("%s doesn't exist" % path)
        root, qroot = root_for(path)
        rel = os.path.relpath(path, root)
        if rel.split(os.sep)[0] == QUARANTINE_DIRNAME:
            raise QuarantineError("%s is already in quarantine" % path)
        for src in [path] + sidecars(path):
            if src in seen:
                continue
            seen.add(src)
            dest = _free_destination(os.path.join(qroot, os.path.relpath(src, root)), taken)
            taken.add(dest)
            moves.append((src, dest))
    return moves


def execute(moves):
    """Perform ``moves`` (from :func:`plan`). Returns ``(done, errors)``.

    Each move is a rename on the same disk. A destination that appeared since :func:`plan` is never
    overwritten: that move is reported as an error and skipped.
    """
    done, errors = [], []
    logs = {}
    for src, dest in moves:
        try:
            if os.path.lexists(dest):
                raise QuarantineError("%s already exists" % dest)
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            os.rename(src, dest)
            done.append((src, dest))
            qroot = dest[: dest.index(os.sep + QUARANTINE_DIRNAME + os.sep) + len(QUARANTINE_DIRNAME) + 1]
            logs.setdefault(qroot, []).append((src, dest))
        except (OSError, QuarantineError) as e:
            errors.append((src, dest, str(e)))
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    for qroot, items in logs.items():
        try:
            with open(os.path.join(qroot, LOG_NAME), "a", encoding="utf-8") as fp:
                for src, dest in items:
                    fp.write(f"{stamp}\t{src}\t{dest}\n")
        except OSError:
            pass
    return done, errors
