"""Benchmark the picture mode analysis ("Analyzed X/Y pictures") and matching phases.

    QT_QPA_PLATFORM=offscreen python benchmarks/picture_scan_bench.py --code /path/to/dupeguru \
        --list files.txt --cache /tmp/bench.db --label after

``--code`` is the dupeGuru checkout to import (upstream master for "before", this branch for
"after"). Only reads the listed pictures. Prints one JSON line with timings and CPU usage:
``avg_cores`` is CPU time / wall time, ``peak_cores`` the highest %CPU sum (/100) sampled across
the process and its children.
"""

import argparse
import json
import os
import resource
import subprocess
import sys
import threading
import time


def cpu_seconds():
    s = resource.getrusage(resource.RUSAGE_SELF)
    c = resource.getrusage(resource.RUSAGE_CHILDREN)
    return s.ru_utime + s.ru_stime + c.ru_utime + c.ru_stime


class CoreSampler(threading.Thread):
    def __init__(self):
        super().__init__(daemon=True)
        self.peak = 0.0
        self.samples = []
        self.stop = False

    def run(self):
        me = os.getpid()
        while not self.stop:
            out = subprocess.run(["ps", "-axo", "pid=,ppid=,pcpu="], capture_output=True, text=True).stdout
            rows = [line.split() for line in out.splitlines() if line.strip()]
            tree = {me}
            changed = True
            while changed:
                changed = False
                for pid, ppid, _ in rows:
                    if int(ppid) in tree and int(pid) not in tree:
                        tree.add(int(pid))
                        changed = True
            total = sum(float(pc) for pid, _, pc in rows if int(pid) in tree) / 100
            self.samples.append(total)
            self.peak = max(self.peak, total)
            time.sleep(1)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--code", required=True)
    parser.add_argument("--list", required=True)
    parser.add_argument("--cache", required=True)
    parser.add_argument("--label", required=True)
    parser.add_argument("--workers", type=int, default=None)
    parser.add_argument("--threshold", type=int, default=95)
    parser.add_argument("--keep-cache", action="store_true", help="reuse the cache (time the warm path)")
    parser.add_argument("--pairs-out", help="write matched pairs (path, path, %%) to this TSV file")
    args = parser.parse_args()

    sys.path.insert(0, args.code)
    os.chdir(args.code)
    from pathlib import Path
    from PyQt5.QtGui import QGuiApplication

    app = QGuiApplication(sys.argv)  # noqa: F841 (Qt image plugins)
    from qt.pe.photo import File
    from core.pe import matchblock
    import inspect

    paths = [line.rstrip("\n") for line in open(args.list, encoding="utf-8") if line.strip()]
    handled = [p for p in paths if File.can_handle(Path(p))]
    pictures = []
    for p in handled:
        f = File(Path(p))
        f.is_ref = False
        pictures.append(f)
    if os.path.exists(args.cache) and not args.keep_cache:
        os.remove(args.cache)
    fast = "workers" in inspect.signature(matchblock.prepare_pictures).parameters
    kwargs = {"workers": args.workers} if fast else {}

    sampler = CoreSampler()
    sampler.start()
    t0, c0 = time.time(), cpu_seconds()
    prepared = matchblock.prepare_pictures(pictures, args.cache, False, False, **kwargs)
    t1, c1 = time.time(), cpu_seconds()
    analyze_samples = list(sampler.samples)
    matches = matchblock.getmatches(prepared, args.cache, args.threshold, match_scaled=True, **kwargs)
    t2, c2 = time.time(), cpu_seconds()
    sampler.stop = True

    if args.pairs_out:
        with open(args.pairs_out, "w", encoding="utf-8") as fp:
            for m in matches:
                a, b = sorted([str(m.first.path), str(m.second.path)])
                fp.write(f"{a}\t{b}\t{m.percentage}\n")
    exts = {}
    for p in handled:
        e = os.path.splitext(p)[1].lower()
        exts[e] = exts.get(e, 0) + 1
    print(
        json.dumps(
            {
                "label": args.label,
                "listed": len(paths),
                "handled": len(handled),
                "analyzed_ok": len(prepared),
                "by_ext": exts,
                "analyze_s": round(t1 - t0, 1),
                "analyze_pics_per_s": round(len(handled) / max(t1 - t0, 1e-9), 1),
                "analyze_avg_cores": round((c1 - c0) / max(t1 - t0, 1e-9), 2),
                "analyze_peak_cores": round(max(analyze_samples or [0]), 1),
                "match_s": round(t2 - t1, 1),
                "match_avg_cores": round((c2 - c1) / max(t2 - t1, 1e-9), 2),
                "total_s": round(t2 - t0, 1),
                "matches": len(matches),
            }
        ),
        flush=True,
    )


if __name__ == "__main__":
    main()
