# This software is licensed under the "GPLv3" License as described in the "LICENSE" file,
# which should be included with this package. The terms are also available at
# http://www.gnu.org/licenses/gpl-3.0.html

"""Suggest which version of a picture to keep.

Rules, in order of importance:

1. RAW over anything else (JPG, PNG, PSD...).
2. Higher resolution over a reduced one (within 2%, resolutions are considered equal).
3. Camera original over an export: a picture whose EXIF ``Software`` names an editor (Lightroom,
   Photoshop, ...) or that has no EXIF at all is considered an export.
4. With EXIF over without EXIF.
5. Then the bigger file, then the shortest path.

It's only a suggestion: nothing here moves or marks anything.
"""

import functools
import json
import os
import shutil
import subprocess

from core.pe import fastblocks

EDITOR_SOFTWARE = (
    "lightroom",
    "photoshop",
    "capture one",
    "luminar",
    "affinity",
    "gimp",
    "darktable",
    "rawtherapee",
    "snapseed",
    "pixelmator",
    "photos ",
    "dxo",
    "on1",
    "canva",
    "instagram",
)
RESOLUTION_TOLERANCE = 0.02
EXIFTOOL_CANDIDATES = ("/opt/homebrew/bin/exiftool", "/usr/local/bin/exiftool", "/usr/bin/exiftool")


class Facts:
    """What we know about one picture file. Missing values are ``None``/empty."""

    def __init__(self, path):
        self.path = str(path)
        self.size = 0
        self.width = 0
        self.height = 0
        self.taken = ""
        self.make = ""
        self.model = ""
        self.software = ""
        self.has_exif = False
        self.is_raw = fastblocks.get_ext(self.path) in fastblocks.RAW_EXTS

    @property
    def pixels(self):
        return (self.width or 0) * (self.height or 0)

    @property
    def camera(self):
        make, model = self.make.strip(), self.model.strip()
        if model.lower().startswith(make.lower()):
            return model
        return f"{make} {model}".strip()

    @property
    def is_export(self):
        soft = self.software.lower()
        return (not self.has_exif) or any(name in soft for name in EDITOR_SOFTWARE)

    def __repr__(self):
        return f"<Facts {os.path.basename(self.path)} {self.width}x{self.height} raw={self.is_raw}>"


def _find_exiftool():
    found = shutil.which("exiftool")
    if found:
        return found
    for candidate in EXIFTOOL_CANDIDATES:
        if os.path.exists(candidate):
            return candidate
    return None


def _from_pillow(facts):
    from PIL import Image

    with Image.open(facts.path) as image:
        facts.width, facts.height = image.size
        exif = image.getexif()
        if exif and exif.get(0x0112) in {5, 6, 7, 8}:  # stored sideways: show it upright
            facts.width, facts.height = facts.height, facts.width
        if exif:
            facts.has_exif = True
            facts.make = str(exif.get(0x010F, "") or "")
            facts.model = str(exif.get(0x0110, "") or "")
            facts.software = str(exif.get(0x0131, "") or "")
            sub = exif.get_ifd(0x8769)
            facts.taken = str(sub.get(0x9003, "") or exif.get(0x0132, "") or "")


def _from_exiftool(all_facts, exiftool):
    args = [exiftool, "-j", "-n", "-Make", "-Model", "-Software", "-DateTimeOriginal", "-ImageWidth", "-ImageHeight"]
    try:
        out = subprocess.run(
            args + [f.path for f in all_facts], capture_output=True, text=True, timeout=60, check=False
        ).stdout
        rows = {os.path.normpath(r["SourceFile"]): r for r in json.loads(out or "[]")}
    except (OSError, ValueError, subprocess.SubprocessError):
        return
    for facts in all_facts:
        row = rows.get(os.path.normpath(facts.path))
        if not row:
            continue
        facts.make = facts.make or str(row.get("Make", "") or "")
        facts.model = facts.model or str(row.get("Model", "") or "")
        facts.software = facts.software or str(row.get("Software", "") or "")
        facts.taken = facts.taken or str(row.get("DateTimeOriginal", "") or "")
        facts.has_exif = facts.has_exif or bool(row.get("Make") or row.get("Model") or row.get("DateTimeOriginal"))
        if not facts.pixels and row.get("ImageWidth") and row.get("ImageHeight"):
            facts.width, facts.height = int(row["ImageWidth"]), int(row["ImageHeight"])


def read_facts(paths, use_exiftool=True):
    """:class:`Facts` for each of ``paths``. Only reads file headers."""
    result = []
    incomplete = []
    for path in paths:
        facts = Facts(path)
        try:
            facts.size = os.path.getsize(facts.path)
        except OSError:
            pass
        if facts.is_raw:
            try:
                _from_pillow(facts)  # TIFF based RAWs (NEF, CR2, DNG) have readable EXIF
            except Exception:
                pass
            # Pillow sees the small TIFF thumbnail of RAW files: take the real size from LibRaw.
            facts.width = facts.height = 0
            try:
                orientation, (w, h) = fastblocks.read_header(facts.path)
                facts.width, facts.height = (h, w) if orientation in {5, 6, 7, 8} else (w, h)
            except Exception:
                pass
        else:
            try:
                _from_pillow(facts)
            except Exception:
                pass
        if not (facts.has_exif and facts.taken and facts.pixels):
            incomplete.append(facts)
        result.append(facts)
    exiftool = _find_exiftool() if use_exiftool else None
    if incomplete and exiftool:
        _from_exiftool(incomplete, exiftool)
    return result


def _compare(a, b):
    """Negative if ``a`` should be kept rather than ``b``."""
    if a.is_raw != b.is_raw:
        return -1 if a.is_raw else 1
    big, small = max(a.pixels, b.pixels), min(a.pixels, b.pixels)
    if big and (big - small) / big > RESOLUTION_TOLERANCE:
        return -1 if a.pixels > b.pixels else 1
    if a.is_export != b.is_export:
        return -1 if not a.is_export else 1
    if a.has_exif != b.has_exif:
        return -1 if a.has_exif else 1
    if a.size != b.size:
        return -1 if a.size > b.size else 1
    if len(a.path) != len(b.path):
        return -1 if len(a.path) < len(b.path) else 1
    return -1 if a.path < b.path else (1 if a.path > b.path else 0)


def reasons(keep, other):
    """Short Spanish explanation of why ``keep`` is preferred over ``other``."""
    if keep.is_raw != other.is_raw:
        return "RAW"
    big, small = max(keep.pixels, other.pixels), min(keep.pixels, other.pixels)
    if big and (big - small) / big > RESOLUTION_TOLERANCE:
        return "mayor resolución"
    if keep.is_export != other.is_export:
        return "original de cámara"
    if keep.has_exif != other.has_exif:
        return "tiene EXIF"
    if keep.size != other.size:
        return "archivo más grande"
    return "ruta más corta"


def suggest(facts_list):
    """Index in ``facts_list`` of the version to keep, and the reason it wins against the runner-up."""
    if not facts_list:
        return None, ""
    order = sorted(
        range(len(facts_list)), key=functools.cmp_to_key(lambda i, j: _compare(facts_list[i], facts_list[j]))
    )
    best = order[0]
    why = reasons(facts_list[best], facts_list[order[1]]) if len(order) > 1 else ""
    return best, why
