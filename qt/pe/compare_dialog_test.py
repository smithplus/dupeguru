# This software is licensed under the "GPLv3" License as described in the "LICENSE" file,
# which should be included with this package. The terms are also available at
# http://www.gnu.org/licenses/gpl-3.0.html

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
Image = pytest.importorskip("PIL.Image")

from PyQt5.QtWidgets import QApplication, QMessageBox  # noqa: E402

from core.engine import Match, get_groups  # noqa: E402
from core.pe import quarantine  # noqa: E402
from core.pe.cli import CliPhoto  # noqa: E402
from core.results import Results  # noqa: E402
from qt.pe import compare_dialog  # noqa: E402


class FakeModel:
    def __init__(self, groups):
        self.results = Results(self)
        self.results.groups = groups
        self.selected_dupes = []
        self.notified = []

    def notify(self, msg):
        self.notified.append(msg)

    def remove_duplicates(self, dupes):
        self.results.remove_duplicates([d for d in dupes if not self.results.get_group_of_duplicate(d).ref is d])
        self.notify("results_changed_but_keep_selection")


class FakeApp:
    def __init__(self, model):
        self.model = model


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def photo(path, size, exif=None):
    img = Image.new("RGB", size, (200, 100, 50))
    kwargs = {}
    if exif:
        e = Image.Exif()
        e.update(exif)
        kwargs["exif"] = e
    img.save(path, "JPEG", **kwargs)
    p = CliPhoto(path)
    p.is_ref = False
    return p


@pytest.fixture
def group_setup(tmp_path, monkeypatch):
    disk = tmp_path / "Disk"
    (disk / "Album").mkdir(parents=True)
    small = photo(disk / "Album" / "small.jpg", (300, 200), {0x0131: "Adobe Lightroom"})
    big = photo(disk / "Album" / "IMG_1.jpg", (1200, 800), {0x010F: "Canon", 0x0110: "EOS R6"})
    groups = get_groups([Match(small, big, 99)])
    monkeypatch.setattr(
        quarantine, "quarantine_root_for", lambda path: (str(disk), str(disk / quarantine.QUARANTINE_DIRNAME))
    )
    return disk, small, big, FakeModel(groups)


def test_suggested_version_is_preselected(qapp, group_setup):
    disk, small, big, model = group_setup
    dialog = compare_dialog.CompareDialog(None, FakeApp(model))
    dialog.show_group(0)
    assert len(dialog.cards) == 2
    keeper = dialog.keeper_card()
    assert keeper.file is big
    assert "Sugerida" in keeper.badge.text()
    other = [c for c in dialog.cards if c is not keeper][0]
    assert other.quarantineBox.isChecked() and not keeper.quarantineBox.isChecked()
    # Choosing the other one swaps everything, nothing moves
    dialog.set_keeper(dialog.cards.index(other))
    assert dialog.keeper_card() is other and keeper.quarantineBox.isChecked()
    assert os.path.exists(small.path) and os.path.exists(big.path)


def test_nothing_moves_when_cancelled(qapp, group_setup, monkeypatch):
    disk, small, big, model = group_setup
    monkeypatch.setattr(QMessageBox, "exec", lambda self: QMessageBox.Cancel)
    dialog = compare_dialog.CompareDialog(None, FakeApp(model))
    dialog.show_group(0)
    dialog.send_to_quarantine()
    assert os.path.exists(small.path) and len(model.results.groups) == 1


def test_confirmed_quarantine_moves_and_updates_results(qapp, group_setup, monkeypatch):
    disk, small, big, model = group_setup
    monkeypatch.setattr(QMessageBox, "exec", lambda self: QMessageBox.Yes)
    dialog = compare_dialog.CompareDialog(None, FakeApp(model))
    dialog.show_group(0)
    dialog.send_to_quarantine()
    assert not os.path.exists(small.path)
    assert (disk / "_por-borrar" / "Album" / "small.jpg").exists()
    assert os.path.exists(big.path)
    assert model.results.groups == []  # the group is solved


def test_preview_of_raw_less_file_is_null_not_crash(qapp, tmp_path):
    bad = tmp_path / "x.cr3"
    bad.write_bytes(b"nope")
    assert compare_dialog.load_preview(bad).isNull()
