# This software is licensed under the "GPLv3" License as described in the "LICENSE" file,
# which should be included with this package. The terms are also available at
# http://www.gnu.org/licenses/gpl-3.0.html

"""Side by side comparison of all the versions in a group, with a keep suggestion and quarantine.

Nothing is moved until the user clicks "Mandar a cuarentena..." and confirms the list of moves.
"""

import os

from PyQt5.QtCore import Qt, QSize
from PyQt5.QtGui import QImage, QImageReader, QPixmap
from PyQt5.QtWidgets import (
    QApplication,
    QButtonGroup,
    QCheckBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QProgressDialog,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from hscommon.util import format_size
from core.pe import fastblocks, keeper, quarantine

PREVIEW_SIZE = 400


def load_preview(path, box=PREVIEW_SIZE):
    """A QImage of ``path`` fitting in ``box`` x ``box``, upright. RAW/PSD use their preview."""
    path = str(path)
    if fastblocks.get_ext(path) not in fastblocks.extra_handled_exts():
        reader = QImageReader(path)
        reader.setAutoTransform(True)
        size = reader.size()
        if size.isValid() and (size.width() > box or size.height() > box):
            reader.setScaledSize(size.scaled(box, box, Qt.KeepAspectRatio))
        image = reader.read()
        if not image.isNull():
            return image
    try:
        image, orientation, _ = fastblocks.open_picture(path, draft=True)
        image = fastblocks.orient(image, orientation)
        image.thumbnail((box, box))
        image = image.convert("RGB")
        data = image.tobytes()
        qimage = QImage(data, image.width, image.height, image.width * 3, QImage.Format_RGB888)
        return qimage.copy()  # detach from ``data``
    except Exception:
        return QImage()


def format_taken(value):
    # EXIF "2024:05:01 10:00:00" -> "2024-05-01 10:00"
    if len(value) >= 16 and value[4] == ":" and value[7] == ":":
        return f"{value[:4]}-{value[5:7]}-{value[8:10]} {value[11:16]}"
    return value or "—"


class PictureCard(QFrame):
    def __init__(self, parent, facts, is_suggested, why):
        super().__init__(parent)
        self.facts = facts
        self.setFrameShape(QFrame.StyledPanel)
        layout = QVBoxLayout(self)
        self.badge = QLabel(("★ Sugerida: " + why) if is_suggested and why else ("★ Sugerida" if is_suggested else " "))
        self.badge.setStyleSheet("color: #1a7f37; font-weight: bold;" if is_suggested else "")
        layout.addWidget(self.badge)
        self.imageLabel = QLabel()
        self.imageLabel.setAlignment(Qt.AlignCenter)
        self.imageLabel.setMinimumSize(QSize(PREVIEW_SIZE, PREVIEW_SIZE))
        image = load_preview(facts.path)
        if image.isNull():
            self.imageLabel.setText("(no se puede mostrar)")
        else:
            self.imageLabel.setPixmap(QPixmap.fromImage(image))
        layout.addWidget(self.imageLabel)
        name = os.path.basename(facts.path)
        kind = "RAW" if facts.is_raw else fastblocks.get_ext(facts.path).upper()
        origin = "exportada" if facts.is_export else "original de cámara"
        if facts.software:
            origin += f" ({facts.software})"
        lines = [
            f"<b>{name}</b>",
            f"Resolución: {facts.width} × {facts.height}" if facts.pixels else "Resolución: —",
            f"Peso: {format_size(facts.size, 1)} · {kind}",
            f"Fecha de toma: {format_taken(facts.taken)}",
            f"Cámara: {facts.camera or '—'}",
            f"Origen: {origin}",
            f"Carpeta: {os.path.dirname(facts.path)}",
        ]
        info = QLabel("<br>".join(lines))
        info.setTextInteractionFlags(Qt.TextSelectableByMouse)
        info.setWordWrap(True)
        info.setMaximumWidth(PREVIEW_SIZE + 20)
        layout.addWidget(info)
        self.keepButton = QPushButton("Conservar esta")
        self.keepButton.setCheckable(True)
        layout.addWidget(self.keepButton)
        self.quarantineBox = QCheckBox("A cuarentena")
        layout.addWidget(self.quarantineBox)
        self.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Preferred)


class CompareDialog(QDialog):
    """Shows one group at a time. ``app`` is the qt DupeGuru app."""

    def __init__(self, parent, app):
        super().__init__(parent, Qt.Window)
        self.app = app
        self.model = app.model
        self.group_index = 0
        self.cards = []
        self.setWindowTitle("Comparar versiones")
        self.resize(1200, 820)
        layout = QVBoxLayout(self)
        self.titleLabel = QLabel()
        layout.addWidget(self.titleLabel)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        layout.addWidget(self.scroll, 1)
        buttons = QHBoxLayout()
        self.prevButton = QPushButton("◀ Grupo anterior")
        self.nextButton = QPushButton("Grupo siguiente ▶")
        self.revealButton = QPushButton("Mostrar en Finder")
        self.quarantineButton = QPushButton("Mandar a cuarentena…")
        self.quarantineButton.setDefault(False)
        self.prevButton.clicked.connect(lambda: self.show_group(self.group_index - 1))
        self.nextButton.clicked.connect(lambda: self.show_group(self.group_index + 1))
        self.revealButton.clicked.connect(self.reveal)
        self.quarantineButton.clicked.connect(self.send_to_quarantine)
        for b in (self.prevButton, self.nextButton, self.revealButton):
            buttons.addWidget(b)
        buttons.addStretch(1)
        buttons.addWidget(self.quarantineButton)
        layout.addLayout(buttons)

    # --- groups
    @property
    def groups(self):
        return self.model.results.groups

    def show_for_selection(self):
        index = 0
        if self.model.selected_dupes:
            group = self.model.results.get_group_of_duplicate(self.model.selected_dupes[0])
            if group in self.groups:
                index = self.groups.index(group)
        self.show_group(index)
        self.show()
        self.raise_()
        self.activateWindow()

    def current_group(self):
        if 0 <= self.group_index < len(self.groups):
            return self.groups[self.group_index]
        return None

    def show_group(self, index):
        if not self.groups:
            self.titleLabel.setText("No hay grupos en los resultados.")
            self.scroll.setWidget(QWidget())
            self.cards = []
            self._update_buttons()
            return
        self.group_index = max(0, min(index, len(self.groups) - 1))
        group = self.current_group()
        files = [group.ref] + list(group.dupes)
        facts = keeper.read_facts([f.path for f in files])
        suggested, why = keeper.suggest(facts)
        container = QWidget()
        row = QHBoxLayout(container)
        self.cards = []
        self.keepGroup = QButtonGroup(container)
        self.keepGroup.setExclusive(True)
        for i, (f, fa) in enumerate(zip(files, facts)):
            card = PictureCard(container, fa, i == suggested, why)
            card.file = f
            self.keepGroup.addButton(card.keepButton, i)
            card.quarantineBox.toggled.connect(self._update_buttons)
            row.addWidget(card)
            self.cards.append(card)
        row.addStretch(1)
        self.keepGroup.idClicked.connect(self.set_keeper)
        self.scroll.setWidget(container)
        percentage = group.percentage
        self.titleLabel.setText(
            f"Grupo {self.group_index + 1} de {len(self.groups)} · {len(files)} versiones · "
            f"parecido {percentage:.0f} %. La sugerida está preseleccionada: nada se mueve sin confirmar."
        )
        self.set_keeper(suggested)

    def set_keeper(self, index):
        for i, card in enumerate(self.cards):
            is_keeper = i == index
            card.keepButton.setChecked(is_keeper)
            card.quarantineBox.setEnabled(not is_keeper)
            card.quarantineBox.setChecked(not is_keeper)
            card.setStyleSheet("PictureCard { border: 2px solid #1a7f37; }" if is_keeper else "")
        self._update_buttons()

    def keeper_card(self):
        for card in self.cards:
            if card.keepButton.isChecked():
                return card
        return None

    def _update_buttons(self, *args):
        count = sum(1 for c in self.cards if c.quarantineBox.isChecked())
        self.quarantineButton.setText(f"Mandar {count} a cuarentena…" if count else "Mandar a cuarentena…")
        self.quarantineButton.setEnabled(bool(count))
        self.prevButton.setEnabled(self.group_index > 0)
        self.nextButton.setEnabled(self.group_index < len(self.groups) - 1)

    def reveal(self):
        card = self.keeper_card() or (self.cards[0] if self.cards else None)
        if card is not None:
            from hscommon import desktop

            desktop.reveal_path(card.file.path)

    # --- quarantine
    def send_to_quarantine(self):
        keeper_card = self.keeper_card()
        to_move = [c.file for c in self.cards if c.quarantineBox.isChecked() and c is not keeper_card]
        if not to_move:
            return
        keeper_file = keeper_card.file if keeper_card is not None else None
        if confirm_and_quarantine(self, self.model, to_move, keeper_file) is None:
            return
        # If all the other versions were moved, the group is gone from the results and the same
        # index now shows the next group.
        self.show_group(self.group_index)


def confirm_and_quarantine(parent, model, files, keeper_file=None):
    """Show the list of moves, and if confirmed, move ``files`` to quarantine.

    Moved files are removed from the results. ``keeper_file`` (if any) becomes its group's
    reference. Returns the moved files, or None if cancelled.
    """
    try:
        moves = quarantine.plan([f.path for f in files])
    except quarantine.QuarantineError as e:
        QMessageBox.warning(parent, "Cuarentena", str(e))
        return None
    listing = "\n\n".join(f"{src}\n→ {dest}" for src, dest in moves)
    box = QMessageBox(parent)
    box.setIcon(QMessageBox.Question)
    box.setWindowTitle("Confirmar cuarentena")
    box.setText(f"¿Mover {len(moves)} archivo(s) a la cuarentena? No se borra ni se sobrescribe nada.")
    box.setInformativeText(listing if len(listing) < 1500 else "La lista completa está en «Mostrar detalles».")
    box.setDetailedText(listing)
    box.setStandardButtons(QMessageBox.Yes | QMessageBox.Cancel)
    box.setDefaultButton(QMessageBox.Cancel)
    if box.exec() != QMessageBox.Yes:
        return None
    done, errors = quarantine.execute(moves)
    moved_sources = {src for src, _ in done}
    moved = [f for f in files if os.path.abspath(str(f.path)) in moved_sources]
    results = model.results
    if keeper_file is not None:
        group = results.get_group_of_duplicate(keeper_file)
        if group is not None and group.ref is not keeper_file:
            results.make_ref(keeper_file)
    # A moved file can't stay as a group reference: hand that role to a version that stays.
    for f in moved:
        group = results.get_group_of_duplicate(f)
        if group is not None and group.ref is f:
            remaining = [d for d in group.dupes if d not in moved]
            if remaining:
                results.make_ref(remaining[0])
    model.remove_duplicates(moved)
    if errors:
        QMessageBox.warning(
            parent, "Cuarentena", "No se movieron:\n\n" + "\n".join(f"{src}: {err}" for src, _, err in errors)
        )
    return moved


def use_suggested_refs(parent, model):
    """Make the suggested version the reference of every group. Moves nothing."""
    groups = list(model.results.groups)
    if not groups:
        return
    progress = QProgressDialog("Leyendo EXIF para sugerir qué conservar…", "Cancelar", 0, len(groups), parent)
    progress.setWindowModality(Qt.WindowModal)
    changed = 0
    for i, group in enumerate(groups):
        if progress.wasCanceled():
            break
        progress.setValue(i)
        QApplication.processEvents()
        files = [group.ref] + list(group.dupes)
        index, _ = keeper.suggest(keeper.read_facts([f.path for f in files]))
        if index and model.results.make_ref(files[index]):
            changed += 1
    progress.setValue(len(groups))
    model.notify("results_changed")
    QMessageBox.information(
        parent,
        "Sugerencias",
        f"La versión sugerida quedó como referencia en {changed} de {len(groups)} grupos. "
        "No se movió ningún archivo: revisá y marcá las que quieras mandar a cuarentena.",
    )
