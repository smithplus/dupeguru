# This software is licensed under the "GPLv3" License as described in the "LICENSE" file,
# which should be included with this package. The terms are also available at
# http://www.gnu.org/licenses/gpl-3.0.html

import csv
from pathlib import Path

import pytest

np = pytest.importorskip("numpy")
Image = pytest.importorskip("PIL.Image")

from core.pe import fastblocks, matchblock  # noqa: E402
from core.pe.cache_sqlite import SqliteCache  # noqa: E402
from core.pe.cli import CliPhoto, main as cli_main  # noqa: E402


def make_picture(seed=0, size=(1200, 800)):
    """A photo-like picture: smooth gradients plus a few colored shapes."""
    rng = np.random.default_rng(seed)
    w, h = size
    y, x = np.mgrid[0:h, 0:w]
    arr = np.zeros((h, w, 3), dtype=np.float64)
    for c in range(3):
        fx, fy, phase = rng.uniform(0.5, 3, 2).tolist() + [rng.uniform(0, 6)]
        arr[..., c] = 127 + 120 * np.sin(fx * x / w * 6.28 + phase) * np.cos(fy * y / h * 6.28)
    for _ in range(6):
        cx, cy, r = rng.integers(0, w), rng.integers(0, h), rng.integers(h // 10, h // 4)
        arr[(x - cx) ** 2 + (y - cy) ** 2 < r**2] = rng.integers(0, 255, 3)
    return Image.fromarray(np.clip(arr, 0, 255).astype(np.uint8))


@pytest.fixture
def pictures(tmp_path):
    base = make_picture(1)
    base.save(tmp_path / "original.jpg", quality=95)
    base.resize((600, 400), Image.LANCZOS).save(tmp_path / "small_export.jpg", quality=85)
    base.save(tmp_path / "same_as_png.png")
    # Same picture stored sideways with an EXIF orientation tag, like cameras do.
    exif = Image.Exif()
    exif[0x0112] = 6
    base.transpose(Image.Transpose.ROTATE_90).save(tmp_path / "camera_sideways.jpg", quality=95, exif=exif)
    make_picture(2).save(tmp_path / "unrelated.jpg", quality=95)
    return tmp_path


def load(folder):
    result = []
    for p in sorted(Path(folder).iterdir()):
        if p.is_file():
            photo = CliPhoto(p)
            photo.is_ref = False
            result.append(photo)
    return result


def mean_block_diff(a, b):
    return np.abs(np.array(a, dtype=int) - np.array(b, dtype=int)).mean()


def test_draft_blocks_close_to_full_decode(tmp_path):
    make_picture(3, (4000, 3000)).save(tmp_path / "big.jpg", quality=92)
    full = fastblocks.analyze(str(tmp_path / "big.jpg"), 15, False, draft=False)
    fast = fastblocks.analyze(str(tmp_path / "big.jpg"), 15, False, draft=True)
    assert fast["dimensions"] == (4000, 3000)
    assert len(fast["blocks"][0]) == 225
    # average difference per color channel, out of 255
    assert mean_block_diff(full["blocks"][0], fast["blocks"][0]) < 0.5


def test_blocks_cover_proportional_areas():
    # 4 colored quadrants on an odd-sized picture: every block falls in exactly one quadrant
    # except the middle row/column, which straddles two.
    arr = np.zeros((97, 151, 3), dtype=np.uint8)
    arr[:, 76:] = (255, 0, 0)
    arr[49:, :, 1] = 255
    blocks = fastblocks.blocks_from_image(Image.fromarray(arr), 15)
    assert blocks[0] == (0, 0, 0)
    assert blocks[14] == (255, 0, 0)
    assert blocks[14 * 15] == (0, 255, 0)
    assert blocks[-1] == (255, 255, 0)


def test_orientation_transforms_match_pillow():
    from PIL import ImageOps

    img = make_picture(5, (60, 40))
    for orientation in range(1, 9):
        exif = img.getexif()
        exif[0x0112] = orientation
        ref = img.copy()
        ref.info["exif"] = exif.tobytes()
        expected = ImageOps.exif_transpose(ref)
        assert fastblocks.blocks_from_image(img, 15, orientation) == fastblocks.blocks_from_image(expected, 15)


def test_worker_reports_errors_instead_of_raising(tmp_path):
    bad = tmp_path / "broken.jpg"
    bad.write_bytes(b"not a picture")
    path, result, error = fastblocks.worker((str(bad), 15, False, True))
    assert result is None and error


def test_parallel_prepare_fills_cache_like_sequential(pictures, tmp_path):
    seq_cache = str(tmp_path / "seq.db")
    par_cache = str(tmp_path / "par.db")
    seq = matchblock.prepare_pictures(load(pictures), seq_cache, True, False, workers=1)
    par = matchblock.prepare_pictures(load(pictures), par_cache, True, False, workers=3)
    assert sorted(p.name for p in seq) == sorted(p.name for p in par)
    a, b = SqliteCache(seq_cache), SqliteCache(par_cache)
    assert len(a) == len(b) == 5
    for p in seq:
        assert a[p.unicode_path] == b[p.unicode_path]
    # A second run only reads the cache
    again = matchblock.prepare_pictures(load(pictures), par_cache, True, False, workers=3)
    assert len(again) == 5


def test_getmatches_finds_versions_of_the_same_picture(pictures, tmp_path):
    matches = matchblock.getmatches(
        load(pictures), str(tmp_path / "cache.db"), threshold=90, match_scaled=True, workers=2
    )
    pairs = {frozenset((m.first.name, m.second.name)) for m in matches}
    names = {n for pair in pairs for n in pair}
    assert {"original.jpg", "small_export.jpg", "same_as_png.png", "camera_sideways.jpg"} <= names
    assert "unrelated.jpg" not in names


def test_exif_rotated_picture_matches_without_match_rotated(pictures, tmp_path):
    # Upstream compared blocks[0] of both pictures, which is empty for orientations 2-8.
    for workers in (1, 2):
        matches = matchblock.getmatches(
            load(pictures), str(tmp_path / f"cache{workers}.db"), threshold=90, match_scaled=True, workers=workers
        )
        pairs = {frozenset((m.first.name, m.second.name)) for m in matches}
        assert frozenset(("original.jpg", "camera_sideways.jpg")) in pairs, workers


def test_set_many_replaces_existing_entries(tmp_path):
    cache = SqliteCache(str(tmp_path / "c.db"))
    blocks = [[(1, 2, 3)]] + [[]] * 7
    cache.set_many([("/a", blocks, 10), ("/b", blocks, 10)])
    newer = [[(4, 5, 6)]] + [[]] * 7
    cache.set_many([("/a", newer, 11)])
    assert len(cache) == 2
    assert cache["/a"][0] == [(4, 5, 6)]


def test_cli_writes_dupeguru_csv(pictures, tmp_path):
    out = tmp_path / "out.csv"
    (pictures / "_por-borrar").mkdir()
    make_picture(1).save(pictures / "_por-borrar" / "quarantined.jpg", quality=95)
    code = cli_main(
        [
            str(pictures),
            "-o",
            str(out),
            "--match-scaled",
            "--threshold",
            "90",
            "--exclude",
            "_por-borrar",
            "--cache",
            str(tmp_path / "cli.db"),
            "--workers",
            "2",
        ]
    )
    assert code == 0
    rows = list(csv.reader(open(out, encoding="utf-8")))
    assert rows[0] == ["Group ID", "Filename", "Folder", "Size (KB)", "Kind", "Match %", "Dupe Count"]
    names = {r[1] for r in rows[1:]}
    assert "original.jpg" in names and "quarantined.jpg" not in names
    assert all(r[0].isdigit() for r in rows[1:])


def test_unreadable_raw_doesnt_stop_the_scan(pictures, tmp_path):
    # A ".nef" that isn't a RAW makes LibRaw raise its own error type, in the worker and in the
    # sequential fallback.
    (pictures / "fake.nef").write_bytes(b"not a raw file at all" * 100)
    (pictures / "._original.jpg").write_bytes(b"\x00\x05\x16\x07AppleDouble")
    for workers in (1, 2):
        prepared = matchblock.prepare_pictures(
            load(pictures), str(tmp_path / f"c{workers}.db"), True, False, workers=workers
        )
        names = {p.name for p in prepared}
        assert "fake.nef" not in names and "original.jpg" in names
    out = tmp_path / "out.csv"
    assert cli_main([str(pictures), "-o", str(out), "--cache", str(tmp_path / "cli.db"), "--workers", "2"]) == 0


def test_cli_100_percent_only_for_identical_files(tmp_path):
    def scan(name, second_bytes):
        folder = tmp_path / name
        folder.mkdir()
        make_picture(7).save(folder / "a.png")
        (folder / "b.png").write_bytes(second_bytes(folder / "a.png"))
        out = tmp_path / f"{name}.csv"
        cli_main([str(folder), "-o", str(out), "--cache", str(tmp_path / "c.db"), "--workers", "1"])
        return {r["Match %"] for r in csv.DictReader(open(out, encoding="utf-8"))}

    def same_pixels_other_bytes(path):
        import io

        buf = io.BytesIO()
        Image.open(path).save(buf, "PNG", compress_level=1)
        return buf.getvalue()

    assert scan("identical", lambda p: p.read_bytes()) == {"100"}
    assert scan("recompressed", same_pixels_other_bytes) == {"99"}
