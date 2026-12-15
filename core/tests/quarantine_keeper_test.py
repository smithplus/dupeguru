# This software is licensed under the "GPLv3" License as described in the "LICENSE" file,
# which should be included with this package. The terms are also available at
# http://www.gnu.org/licenses/gpl-3.0.html

import os

import pytest

Image = pytest.importorskip("PIL.Image")

from core.pe import keeper, quarantine  # noqa: E402


# --- quarantine


@pytest.fixture
def disk(tmp_path):
    """A fake disk: quarantine goes to <disk>/_por-borrar."""
    root = tmp_path / "Disk"
    (root / "Album" / "Sub").mkdir(parents=True)
    return root


def root_for(disk):
    return lambda path: (str(disk), str(disk / quarantine.QUARANTINE_DIRNAME))


def touch(path, content=b"x"):
    path.write_bytes(content)
    return path


def test_plan_keeps_relative_path_and_moves_raw_sidecar(disk):
    raw = touch(disk / "Album" / "Sub" / "IMG_1.CR3")
    touch(disk / "Album" / "Sub" / "IMG_1.xmp")
    touch(disk / "Album" / "Sub" / "IMG_1.JPG")
    moves = quarantine.plan([raw], root_for(disk))
    q = disk / "_por-borrar" / "Album" / "Sub"
    assert moves == [(str(raw), str(q / "IMG_1.CR3")), (str(disk / "Album/Sub/IMG_1.xmp"), str(q / "IMG_1.xmp"))]


def test_jpg_never_takes_the_raw_sidecar(disk):
    jpg = touch(disk / "Album" / "IMG_1.JPG")
    touch(disk / "Album" / "IMG_1.xmp")
    assert [src for src, _ in quarantine.plan([jpg], root_for(disk))] == [str(jpg)]


def test_never_overwrites(disk):
    a = touch(disk / "Album" / "a.jpg", b"new")
    existing = disk / "_por-borrar" / "Album" / "a.jpg"
    existing.parent.mkdir(parents=True)
    touch(existing, b"old")
    moves = quarantine.plan([a], root_for(disk))
    assert moves[0][1].endswith("a (2).jpg")
    done, errors = quarantine.execute(moves)
    assert not errors and len(done) == 1
    assert existing.read_bytes() == b"old"
    assert (disk / "_por-borrar" / "Album" / "a (2).jpg").read_bytes() == b"new"
    assert not a.exists()


def test_execute_skips_destination_created_after_plan(disk):
    a = touch(disk / "Album" / "a.jpg", b"new")
    moves = quarantine.plan([a], root_for(disk))
    dest = disk / "_por-borrar" / "Album" / "a.jpg"
    dest.parent.mkdir(parents=True)
    touch(dest, b"other")
    done, errors = quarantine.execute(moves)
    assert not done and len(errors) == 1
    assert a.read_bytes() == b"new" and dest.read_bytes() == b"other"


def test_execute_logs_moves(disk):
    a = touch(disk / "Album" / "a.jpg")
    quarantine.execute(quarantine.plan([a], root_for(disk)))
    log = (disk / "_por-borrar" / quarantine.LOG_NAME).read_text(encoding="utf-8")
    assert str(a) in log and "_por-borrar" in log


def test_refuses_files_already_in_quarantine(disk):
    q = disk / "_por-borrar" / "x.jpg"
    q.parent.mkdir()
    touch(q)
    with pytest.raises(quarantine.QuarantineError):
        quarantine.plan([q], root_for(disk))


def test_quarantine_root_on_system_disk_is_home():
    home = os.path.realpath(os.path.expanduser("~"))
    path = os.path.join(home, "some", "pic.jpg")
    assert quarantine.quarantine_root_for(path) == (home, os.path.join(home, "_por-borrar"))


# --- keeper


def make(path, size, exif=None, fmt="JPEG"):
    img = Image.new("RGB", size, (120, 80, 40))
    kwargs = {}
    if exif:
        e = Image.Exif()
        for tag, value in exif.items():
            e[tag] = value
        kwargs["exif"] = e
    img.save(path, fmt, **kwargs)
    return str(path)


CAMERA = {0x010F: "Canon", 0x0110: "Canon EOS R6", 0x0132: "2024:05:01 10:00:00"}
LIGHTROOM = {**CAMERA, 0x0131: "Adobe Photoshop Lightroom Classic 13.0 (Macintosh)"}


def test_bigger_resolution_wins(tmp_path):
    small = make(tmp_path / "small.jpg", (600, 400), CAMERA)
    big = make(tmp_path / "big.jpg", (1200, 800), LIGHTROOM)
    facts = keeper.read_facts([small, big], use_exiftool=False)
    assert keeper.suggest(facts) == (1, "mayor resolución")


def test_camera_original_beats_export_at_same_resolution(tmp_path):
    export = make(tmp_path / "export.jpg", (1200, 800), LIGHTROOM)
    original = make(tmp_path / "IMG_1.jpg", (1200, 800), CAMERA)
    facts = keeper.read_facts([export, original], use_exiftool=False)
    assert facts[0].is_export and not facts[1].is_export
    assert keeper.suggest(facts) == (1, "original de cámara")


def test_no_exif_counts_as_export(tmp_path):
    noexif = make(tmp_path / "a.png", (1200, 800), fmt="PNG")
    original = make(tmp_path / "b.jpg", (1190, 795), CAMERA)  # within 2%: same resolution
    facts = keeper.read_facts([noexif, original], use_exiftool=False)
    assert keeper.suggest(facts)[0] == 1


def test_raw_wins_over_everything():
    raw = keeper.Facts("/x/IMG_1.NEF")
    raw.width, raw.height, raw.has_exif = 4000, 3000, True
    jpg = keeper.Facts("/x/IMG_1.JPG")
    jpg.width, jpg.height, jpg.has_exif = 6000, 4000, True
    assert keeper.suggest([jpg, raw]) == (1, "RAW")


def test_facts_read_camera_and_date(tmp_path):
    f = keeper.read_facts([make(tmp_path / "c.jpg", (300, 200), CAMERA)], use_exiftool=False)[0]
    assert (f.width, f.height, f.camera, f.taken) == (300, 200, "Canon EOS R6", "2024:05:01 10:00:00")


def test_resolution_is_shown_upright(tmp_path):
    f = keeper.read_facts([make(tmp_path / "s.jpg", (300, 200), {**CAMERA, 0x0112: 6})], use_exiftool=False)[0]
    assert (f.width, f.height) == (200, 300)
