# This software is licensed under the "GPLv3" License as described in the "LICENSE" file,
# which should be included with this package. The terms are also available at
# http://www.gnu.org/licenses/gpl-3.0.html

"""Picture mode scan from the command line, without Qt.

    python -m core.pe.cli /Volumes/Disk/Photos -o dupes.csv --exclude _por-borrar --match-scaled

Writes a CSV with the same columns as dupeGuru's "Export to CSV" (Group ID, Filename, Folder,
Size (KB), Kind, Match %, Dupe Count). It only reads the scanned folders: it never moves, renames
or deletes anything.
"""

import argparse
import csv
import logging
import multiprocessing
import os
import sys
import time
from pathlib import Path

from hscommon.jobprogress.job import Job
from hscommon.util import format_size

from core import fs
from core.directories import Directories, DirectoryState
from core.pe import fastblocks
from core.pe.photo import Photo
from core.pe.scanner import ScannerPE
from core.scanner import ScanType
from core.util import format_perc, format_dupe_count

COLUMNS = ["Group ID", "Filename", "Folder", "Size (KB)", "Kind", "Match %", "Dupe Count"]
DEFAULT_CACHE = os.path.expanduser("~/Library/Caches/dupeguru-cli/cached_pictures_fast.db")


class CliPhoto(Photo):
    """Photo class that reads everything through Pillow/rawpy (core.pe.fastblocks)."""

    HANDLED_EXTS = Photo.HANDLED_EXTS | fastblocks.extra_handled_exts()

    def get_orientation(self):
        if not hasattr(self, "_cached_orientation"):
            try:
                self._cached_orientation, _ = fastblocks.read_header(str(self.path))
            except Exception:
                self._cached_orientation = 0
        return self._cached_orientation

    def _plat_get_dimensions(self):
        _, dimensions = fastblocks.read_header(str(self.path))
        return tuple(dimensions)

    def _plat_get_blocks(self, block_count_per_side, orientation):
        image, _, _ = fastblocks.open_picture(str(self.path), draft=self.draft)
        return fastblocks.blocks_from_image(image, block_count_per_side, orientation)

    draft = True


def group_rows(groups):
    """Rows like dupeGuru's CSV export: the reference first, then its duplicates."""
    for group_id, group in enumerate(groups):
        for dupe in [group.ref] + group.dupes:
            m = group.get_match_of(dupe)
            if m:
                percentage, dupe_count = m.percentage, 0
            else:
                percentage, dupe_count = group.percentage, len(group.dupes)
            yield [
                group_id,
                dupe.name,
                str(dupe.folder_path),
                format_size(dupe.size, 0, 1, False),
                dupe.extension,
                format_perc(percentage),
                format_dupe_count(dupe_count),
            ]


def main(argv=None):
    parser = argparse.ArgumentParser(description="dupeGuru picture scan (multi-core), CSV output")
    parser.add_argument("folders", nargs="+", help="folders to scan (only read)")
    parser.add_argument("-o", "--output", required=True, help="CSV file to write")
    parser.add_argument("--exclude", action="append", default=[], help="folder name or path to skip (repeatable)")
    parser.add_argument("--threshold", type=int, default=95, help="minimum match %% (dupeGuru's filter hardness)")
    parser.add_argument("--match-scaled", action="store_true", help="match pictures of different dimensions")
    parser.add_argument("--match-rotated", action="store_true", help="match pictures of different rotations")
    parser.add_argument("--no-mix-kinds", action="store_true", help="don't match a .jpg with a .png, .nef, ...")
    parser.add_argument("--workers", type=int, default=None, help="processes (default: all CPU cores)")
    parser.add_argument(
        "--slow", action="store_true", help="original behavior: one process, full-size decoding (for benchmarks)"
    )
    parser.add_argument("--cache", default=DEFAULT_CACHE, help="picture cache file (default: %(default)s)")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO if args.verbose else logging.WARNING, format="%(message)s")
    os.makedirs(os.path.dirname(os.path.abspath(args.cache)), exist_ok=True)
    CliPhoto.draft = not args.slow
    # Hash cache: 100% matches are checked byte by byte (else shown as 99%), like in the app.
    fs.filesdb.connect(os.path.join(os.path.dirname(os.path.abspath(args.cache)), "hash_cache.db"))

    directories = Directories()
    for folder in args.folders:
        directories.add_path(Path(folder))
    excluded = set()
    for excl in args.exclude:
        if os.path.isabs(excl):
            excluded.add(os.path.normpath(excl))
    excluded_names = {e for e in args.exclude if not os.path.isabs(e)}
    if excluded_names:
        for folder in args.folders:
            for root, dirs, _ in os.walk(folder):
                for d in list(dirs):
                    if d in excluded_names:
                        excluded.add(os.path.join(root, d))
                        dirs.remove(d)
    for path in excluded:
        directories.set_state(Path(path), DirectoryState.EXCLUDED)

    last_print = [0.0]

    def progress(percent, desc=""):
        now = time.time()
        if desc and now - last_print[0] > 1:
            print(f"\r{desc} ({percent}%)" + " " * 10, end="", file=sys.stderr, flush=True)
            last_print[0] = now
        return True

    t0 = time.time()
    files = directories.get_files(fileclasses=[CliPhoto])
    # "._name" files are macOS metadata (AppleDouble) on exFAT/FAT disks, not pictures.
    files = [f for f in files if f.size > 0 and not f.name.startswith("._")]
    print(f"{len(files)} pictures found", file=sys.stderr)

    scanner = ScannerPE()
    scanner.scan_type = ScanType.FUZZYBLOCK
    scanner.min_match_percentage = args.threshold
    scanner.match_scaled = args.match_scaled
    scanner.match_rotated = args.match_rotated
    scanner.mix_file_kind = not args.no_mix_kinds
    scanner.cache_path = args.cache
    scanner.picture_workers = 1 if args.slow else args.workers
    scanner.fast_picture_decode = not args.slow
    groups = scanner.get_dupe_groups(files, j=Job(1, progress))
    elapsed = time.time() - t0
    print(file=sys.stderr)

    fs.filesdb.close()
    with open(args.output, "w", newline="", encoding="utf-8") as fp:
        writer = csv.writer(fp)
        writer.writerow(COLUMNS)
        writer.writerows(group_rows(groups))
    dupes = sum(len(g.dupes) for g in groups)
    print(f"{len(groups)} groups, {dupes} duplicates, {elapsed:.1f} s -> {args.output}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    multiprocessing.freeze_support()
    sys.exit(main())
