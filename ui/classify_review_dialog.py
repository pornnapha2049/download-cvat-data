"""
Captcha-style manual review of cropped classification images.

Two ways to review (switch with G):

  Grid (default)  - a 3x3 / 4x4 / 5x5 grid of crops that currently share a class.
                    Click the crops that are in the WRONG class, press the number of the right class
                    (or X when a crop is unusable). Enter confirms the rest of the page as correct.
  One by one      - a single large crop; press its class number (or Space when the label is right).

Every decision moves the crop on disk (see core/classify_review.py) and can be undone with Ctrl+Z.
Progress is saved after every page, so the review can be closed and resumed at any time.
"""

from __future__ import annotations

from pathlib import Path

from PyQt5.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout, QGridLayout, QLabel, QPushButton, QComboBox, QFrame,
    QStackedWidget, QProgressBar, QShortcut, QSizePolicy, QWidget, QMessageBox
)
from PyQt5.QtCore import Qt, pyqtSignal, QTimer
from PyQt5.QtGui import QPixmap, QKeySequence

from core.classify_review import ClassifyReviewStore, OK, RELABEL, REJECT, DELETE
from core.layout import DatasetLayout
from ui.theme import PALETTE

GRID_SIZES = (3, 4, 5)                     # tiles per side
MIN_TILE, MAX_TILE = 72, 260               # thumbnail edge limits in pixels
TILE_CHROME = 34                           # caption + padding around each thumbnail
GRID_SPACING = 8
MAX_KEYED_CLASSES = 9                      # classes 1..9 get a number key, the rest a drop-down
CACHE_LIMIT = 400

_STATE_STYLE = {
    "none":     ("#e4e7ec", "#ffffff"),
    "selected": (PALETTE["teal"], "#eef0ff"),
    "relabel":  ("#f79009", "#fffaeb"),
    "reject":   ("#f04438", "#fef3f2"),
    "delete":   ("#7a271a", "#fee4e2"),
}


class ThumbCell(QFrame):
    """One crop in the grid. Emits its index when clicked."""

    clicked = pyqtSignal(int)

    def __init__(self, index: int, side: int):
        super().__init__()
        self.index = index
        self.setObjectName("reviewTile")
        self.setCursor(Qt.PointingHandCursor)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(5, 5, 5, 5)
        lay.setSpacing(3)
        self.img = QLabel()
        self.img.setFixedSize(side, side)
        self.img.setAlignment(Qt.AlignCenter)
        self.img.setStyleSheet("background: #101828; border-radius: 5px;")
        lay.addWidget(self.img)
        self.cap = QLabel()
        self.cap.setAlignment(Qt.AlignCenter)
        self.cap.setFixedHeight(20)
        self.cap.setStyleSheet("font-size: 12px; font-weight: 600; background: transparent;")
        lay.addWidget(self.cap)
        self.set_state("none", "")

    def set_pixmap(self, pix: QPixmap | None):
        if pix is None or pix.isNull():
            self.img.clear()
        else:
            self.img.setPixmap(pix)

    def set_state(self, state: str, caption: str):
        border, fill = _STATE_STYLE[state]
        width = 2 if state == "none" else 3
        self.setStyleSheet(
            f"QFrame#reviewTile {{ border: {width}px solid {border}; background: {fill}; border-radius: 9px; }}"
        )
        self.cap.setText(caption)
        self.cap.setStyleSheet(
            "font-size: 12px; font-weight: 600; background: transparent; color: %s;"
            % ("#b42318" if state in ("reject", "delete") else "#b54708" if state == "relabel" else PALETTE["text"])
        )

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton:
            self.clicked.emit(self.index)


class ClassifyReviewDialog(QDialog):
    def __init__(self, layout: DatasetLayout, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Review crops — captcha mode")
        self.resize(1280, 900)
        self.setMinimumSize(760, 600)

        self.store = ClassifyReviewStore(layout)
        self.classes: list[str] = self.store.class_names()
        self.mode = "grid"
        self.grid_n = 4
        self.filter_cls: str | None = None
        self.queue: list[Path] = []          # pending crops of the current filter; the head is on screen
        self.page: list[Path] = []           # grid: crops on screen
        self.decisions: dict[int, tuple] = {}    # grid: tile index -> ("relabel", cls) | ("reject",) | ("delete",)
        self.selected: set[int] = set()
        self.cells: list[ThumbCell] = []
        self.tile_side = 140                 # follows the window size (see _fit_tiles)
        self._built_classes: list[str] | None = None
        self._cache: dict[tuple, QPixmap] = {}
        self._single_pix: QPixmap | None = None

        self._resize_timer = QTimer(self)
        self._resize_timer.setSingleShot(True)
        self._resize_timer.setInterval(120)
        self._resize_timer.timeout.connect(self._fit_tiles)

        self._build_ui()
        self._build_shortcuts()
        self._reload_queue()

    # ================================================================ UI
    def _build_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(18, 14, 18, 14)
        root.setSpacing(10)

        # ---- top bar: class filter, mode, grid size
        top = QHBoxLayout()
        top.setSpacing(10)
        top.addWidget(QLabel("Reviewing"))
        self.cmb_filter = QComboBox()
        self.cmb_filter.setMinimumWidth(240)
        self.cmb_filter.setFocusPolicy(Qt.NoFocus)
        self.cmb_filter.currentIndexChanged.connect(self._on_filter_changed)
        top.addWidget(self.cmb_filter)
        top.addSpacing(8)

        self.btn_mode_grid = self._mode_button("Grid", "grid")
        self.btn_mode_single = self._mode_button("One by one", "single")
        top.addWidget(self.btn_mode_grid)
        top.addWidget(self.btn_mode_single)
        top.addSpacing(8)

        self.lbl_grid_size = QLabel("Grid")
        top.addWidget(self.lbl_grid_size)
        self.cmb_grid = QComboBox()
        self.cmb_grid.setFocusPolicy(Qt.NoFocus)
        for n in GRID_SIZES:
            self.cmb_grid.addItem(f"{n} × {n}", n)
        self.cmb_grid.setCurrentIndex(GRID_SIZES.index(self.grid_n))
        self.cmb_grid.currentIndexChanged.connect(self._on_grid_size_changed)
        top.addWidget(self.cmb_grid)
        top.addStretch(1)
        root.addLayout(top)

        # ---- progress
        prog = QHBoxLayout()
        self.prog = QProgressBar()
        self.prog.setTextVisible(False)
        self.prog.setFixedHeight(10)
        prog.addWidget(self.prog, 1)
        self.lbl_stats = QLabel()
        self.lbl_stats.setStyleSheet(f"color: {PALETTE['muted']}; font-size: 12px;")
        prog.addWidget(self.lbl_stats)
        self.btn_purge = QPushButton()
        self.btn_purge.setProperty("class", "DangerButton")
        self.btn_purge.setFocusPolicy(Qt.NoFocus)
        self.btn_purge.setCursor(Qt.PointingHandCursor)
        self.btn_purge.setToolTip("Remove the images marked 'delete' from the disk for good")
        self.btn_purge.clicked.connect(lambda _=False: self._purge(ask=True))
        self.btn_purge.hide()
        prog.addWidget(self.btn_purge)
        root.addLayout(prog)

        self.lbl_help = QLabel()
        self.lbl_help.setWordWrap(True)
        self.lbl_help.setStyleSheet(f"color: {PALETTE['text']}; font-size: 13px;")
        root.addWidget(self.lbl_help)

        # ---- stage: grid page / single page / finished page
        self.stack = QStackedWidget()
        root.addWidget(self.stack, 1)

        grid_page = QWidget()
        gp = QHBoxLayout(grid_page)
        gp.setContentsMargins(0, 0, 0, 0)
        self.grid_host = QWidget()
        self.grid_layout = QGridLayout(self.grid_host)
        self.grid_layout.setContentsMargins(0, 0, 0, 0)
        self.grid_layout.setSpacing(GRID_SPACING)
        gp.addStretch(1)
        gp.addWidget(self.grid_host, 0, Qt.AlignCenter)
        gp.addStretch(1)
        self.stack.addWidget(grid_page)

        single_page = QWidget()
        sp = QVBoxLayout(single_page)
        sp.setContentsMargins(0, 0, 0, 0)
        sp.setSpacing(8)
        self.single_img = QLabel()
        self.single_img.setAlignment(Qt.AlignCenter)
        self.single_img.setMinimumSize(360, 280)
        self.single_img.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)
        self.single_img.setStyleSheet("background: #101828; border-radius: 10px;")
        sp.addWidget(self.single_img, 1)
        self.single_info = QLabel()
        self.single_info.setAlignment(Qt.AlignCenter)
        self.single_info.setStyleSheet(f"font-size: 15px; font-weight: 700; color: {PALETTE['ink']};")
        sp.addWidget(self.single_info)
        self.stack.addWidget(single_page)

        self.done_label = QLabel()
        self.done_label.setAlignment(Qt.AlignCenter)
        self.done_label.setWordWrap(True)
        self.done_label.setStyleSheet(f"font-size: 16px; font-weight: 600; color: {PALETTE['text']};")
        self.stack.addWidget(self.done_label)

        # ---- class buttons
        self.class_row = QGridLayout()
        self.class_row.setSpacing(6)
        root.addLayout(self.class_row)
        self.class_buttons: list[QPushButton] = []
        self.cmb_more = QComboBox()
        self.cmb_more.setFocusPolicy(Qt.NoFocus)
        self.cmb_more.activated.connect(self._on_more_class)
        self._build_class_buttons()

        # ---- actions
        act = QHBoxLayout()
        act.setSpacing(8)
        self.btn_undo = self._action_button("Undo  (Ctrl+Z)", "SecondaryNavButton", self._undo)
        self.btn_skip = self._action_button("Skip  (S)", "SecondaryNavButton", self._skip)
        self.btn_reject = self._action_button("Unusable  (X)", "DangerButton", self._reject)
        self.btn_delete = self._action_button("Delete  (Del)", "DangerButton", self._delete)
        self.btn_primary = self._action_button("Confirm page  (Enter)", "PrimaryButton", self._primary)
        act.addWidget(self.btn_undo)
        act.addStretch(1)
        act.addWidget(self.btn_skip)
        act.addWidget(self.btn_reject)
        act.addWidget(self.btn_delete)
        act.addWidget(self.btn_primary)
        root.addLayout(act)

        self._make_grid_cells()
        self._sync_mode_buttons()

    def _mode_button(self, text: str, mode: str) -> QPushButton:
        b = QPushButton(text)
        b.setCheckable(True)
        b.setStyleSheet(
            f"QPushButton {{ padding: 6px 14px; border: 1px solid {PALETTE['line']}; border-radius: 8px;"
            f" background: #ffffff; color: {PALETTE['text']}; font-weight: 600; }}"
            f"QPushButton:checked {{ background: {PALETTE['teal']}; border-color: {PALETTE['teal']}; color: #ffffff; }}"
        )
        b.setFocusPolicy(Qt.NoFocus)
        b.setCursor(Qt.PointingHandCursor)
        b.clicked.connect(lambda _=False, m=mode: self._set_mode(m))
        return b

    def _action_button(self, text: str, css_class: str, slot) -> QPushButton:
        b = QPushButton(text)
        b.setProperty("class", css_class)
        b.setFocusPolicy(Qt.NoFocus)
        b.setCursor(Qt.PointingHandCursor)
        b.clicked.connect(lambda _=False: slot())
        return b

    def _build_class_buttons(self):
        if self._built_classes == self.classes:
            return
        self._built_classes = list(self.classes)
        for b in self.class_buttons:
            self.class_row.removeWidget(b)
            b.hide()
            b.setParent(None)          # leaves the dialog at once (deleteLater alone keeps it visible)
            b.deleteLater()
        self.class_buttons = []
        self.class_row.removeWidget(self.cmb_more)
        self.cmb_more.hide()

        per_row = 5
        for i, name in enumerate(self.classes[:MAX_KEYED_CLASSES]):
            b = QPushButton(f"{i + 1}   {name}")
            b.setProperty("class", "SecondaryNavButton")
            b.setFocusPolicy(Qt.NoFocus)
            b.setCursor(Qt.PointingHandCursor)
            b.setToolTip(f"Press {i + 1}")
            b.clicked.connect(lambda _=False, n=name: self._on_class_chosen(n))
            self.class_row.addWidget(b, i // per_row, i % per_row)
            self.class_buttons.append(b)
            b.show()
        extra = self.classes[MAX_KEYED_CLASSES:]
        if extra:
            self.cmb_more.clear()
            self.cmb_more.addItem("More classes…")
            self.cmb_more.addItems(extra)
            n = len(self.class_buttons)
            self.class_row.addWidget(self.cmb_more, n // per_row, n % per_row)
            self.cmb_more.show()

    def _make_grid_cells(self):
        for c in self.cells:
            self.grid_layout.removeWidget(c)
            c.hide()
            c.setParent(None)
            c.deleteLater()
        self.cells = []
        side = self.tile_side
        for i in range(self.grid_n * self.grid_n):
            cell = ThumbCell(i, side)
            cell.clicked.connect(self._on_tile_clicked)
            self.grid_layout.addWidget(cell, i // self.grid_n, i % self.grid_n)
            self.cells.append(cell)

    def _build_shortcuts(self):
        def sc(keys, slot):
            for k in ([keys] if isinstance(keys, str) else keys):
                QShortcut(QKeySequence(k), self, activated=slot)

        sc(["Return", "Enter", "Space", "Y"], self._primary)
        sc("X", self._reject)
        sc(["Delete", "D"], self._delete)
        sc("S", self._skip)
        sc("Ctrl+Z", self._undo)
        sc("G", self._toggle_mode)
        sc("Ctrl+A", self._select_all)
        sc(["Backspace", "0"], self._clear_page)
        for i in range(MAX_KEYED_CLASSES):
            QShortcut(QKeySequence(str(i + 1)), self, activated=lambda i=i: self._on_class_key(i))

    # ================================================================ queue / rendering
    def _reload_queue(self):
        """Rebuild the list of pending crops for the current filter and redraw."""
        self.classes = self.store.class_names()
        self._build_class_buttons()
        self.queue = self.store.pending(self.filter_cls)
        self._render()

    def _render(self):
        self.decisions.clear()
        self.selected.clear()
        self._refresh_header()
        if not self.queue:
            self._show_done()
            return
        if self.mode == "grid":
            self.stack.setCurrentIndex(0)
            self._render_grid()
        else:
            self.stack.setCurrentIndex(1)
            self._render_single()
        self._update_controls()
        QTimer.singleShot(0, self._prefetch)

    def _render_grid(self):
        n_tiles = self.grid_n * self.grid_n
        self.page = self.queue[:n_tiles]
        side = self.tile_side
        for i, cell in enumerate(self.cells):
            if i < len(self.page):
                cell.setVisible(True)
                cell.set_pixmap(self._thumb(self.page[i], side))
            else:
                cell.setVisible(False)
        for i in range(len(self.page)):
            self._refresh_tile(i)

    def _render_single(self):
        path = self.queue[0]
        self._single_pix = QPixmap(str(path))
        self._fit_single()
        total = len(self.queue)
        self.single_info.setText(
            f"Current label:  {path.parent.name}        "
            f"<span style='color:{PALETTE['muted']}; font-weight:400;'>{path.name}  ·  {total} left</span>"
        )
        self.single_info.setTextFormat(Qt.RichText)

    def _fit_single(self):
        if self._single_pix is None or self._single_pix.isNull():
            self.single_img.clear()
            return
        size = self.single_img.size()
        self.single_img.setPixmap(
            self._single_pix.scaled(size, Qt.KeepAspectRatio, Qt.SmoothTransformation)
            if (self._single_pix.width() > size.width() or self._single_pix.height() > size.height())
            else self._single_pix.scaled(size, Qt.KeepAspectRatio, Qt.FastTransformation)
        )

    def _wanted_tile_side(self) -> int:
        """Biggest thumbnail edge that lets the whole n x n grid fit in the stage (multiple of 8)."""
        n = self.grid_n
        w, h = self.stack.width(), self.stack.height()
        by_w = (w - GRID_SPACING * (n - 1)) / n - 12
        by_h = (h - GRID_SPACING * (n - 1)) / n - TILE_CHROME
        side = int(min(by_w, by_h)) // 8 * 8
        return max(MIN_TILE, min(MAX_TILE, side))

    def _fit_tiles(self):
        """Resize the grid thumbnails to the window; called (debounced) on resize / show / grid change."""
        side = self._wanted_tile_side()
        if side == self.tile_side:
            return
        self.tile_side = side
        for cell in self.cells:
            cell.img.setFixedSize(side, side)
        if self.mode == "grid" and self.queue:
            for i, cell in enumerate(self.cells[:len(self.page)]):
                cell.set_pixmap(self._thumb(self.page[i], side))
            QTimer.singleShot(0, self._prefetch)

    def showEvent(self, e):
        super().showEvent(e)
        QTimer.singleShot(0, self._fit_tiles)

    def resizeEvent(self, e):
        super().resizeEvent(e)
        if self.mode == "single" and self.queue:
            self._fit_single()
        self._resize_timer.start()

    def _show_done(self):
        st = self.store.stats()
        self.stack.setCurrentIndex(2)
        scope = f"“{self.filter_cls}”" if self.filter_cls else "all classes"
        self.done_label.setText(
            f"✓  Nothing left to review in {scope}\n\n"
            f"Totals so far:   {st['ok']} confirmed   ·   {st['relabeled']} relabeled   ·   "
            f"{st['rejected']} unusable   ·   {st['deleted']} deleted"
        )
        self._update_controls()

    def _thumb(self, path: Path, side: int) -> QPixmap:
        key = (str(path), side)
        pix = self._cache.get(key)
        if pix is None:
            src = QPixmap(str(path))
            pix = src.scaled(side, side, Qt.KeepAspectRatio, Qt.SmoothTransformation) if not src.isNull() else src
            if len(self._cache) >= CACHE_LIMIT:
                self._cache.pop(next(iter(self._cache)))
            self._cache[key] = pix
        return pix

    def _prefetch(self):
        """Decode the next page / next crops while the user is deciding, so paging feels instant."""
        if not self.isVisible():
            return
        if self.mode == "grid":
            side = self.tile_side
            n = self.grid_n * self.grid_n
            for p in self.queue[n:2 * n]:
                self._thumb(p, side)

    # ================================================================ header / controls
    def _refresh_header(self):
        st = self.store.stats()
        self.prog.setMaximum(max(1, st["total"]))
        self.prog.setValue(st["reviewed"])
        self.lbl_stats.setText(
            f"{st['reviewed']} / {st['total']} reviewed   ·   ✓ {st['ok']}   ↔ {st['relabeled']}   ✕ {st['rejected']}   🗑 {st['deleted']}"
        )
        self.btn_purge.setVisible(st["deleted"] > 0)
        self.btn_purge.setText(f"Delete {st['deleted']} file(s) permanently")
        # class filter with live pending counts
        self.cmb_filter.blockSignals(True)
        self.cmb_filter.clear()
        self.cmb_filter.addItem(f"All classes  —  {st['pending']} pending", None)
        for name in sorted(st["per_class"]):
            pc = st["per_class"][name]
            self.cmb_filter.addItem(f"{name}  —  {pc['pending']} pending / {pc['total']}", name)
        idx = self.cmb_filter.findData(self.filter_cls)
        self.cmb_filter.setCurrentIndex(max(0, idx))
        self.cmb_filter.blockSignals(False)

        if self.mode == "grid":
            self.lbl_help.setText(
                "Click the crops that are in the <b>wrong class</b>, then press the number of the correct class "
                "(<b>X</b> = unusable, <b>Del</b> = delete). <b>Enter</b> confirms every other crop on this page as correct."
            )
        else:
            self.lbl_help.setText(
                "Press the number of the correct class. <b>Space</b> keeps the current label, <b>X</b> = unusable, <b>Del</b> = delete."
            )
        self.lbl_help.setTextFormat(Qt.RichText)

    def _update_controls(self):
        has = bool(self.queue)
        grid = self.mode == "grid"
        self.btn_undo.setEnabled(self.store.can_undo())
        self.btn_skip.setEnabled(has and len(self.queue) > (len(self.page) if grid else 1))
        self.btn_reject.setEnabled(has)
        self.btn_delete.setEnabled(has)
        self.btn_primary.setEnabled(has)
        self.btn_primary.setText("Confirm page  (Enter)" if grid else "Label is correct  (Space)")
        self.btn_reject.setText("Unusable selected  (X)" if grid else "Unusable  (X)")
        self.btn_delete.setText("Delete selected  (Del)" if grid else "Delete  (Del)")
        self.lbl_grid_size.setVisible(grid)
        self.cmb_grid.setVisible(grid)
        for b in self.class_buttons:
            b.setEnabled(has)
        self.cmb_more.setEnabled(has)

    def _sync_mode_buttons(self):
        self.btn_mode_grid.setChecked(self.mode == "grid")
        self.btn_mode_single.setChecked(self.mode == "single")

    # ================================================================ interaction
    def _set_mode(self, mode: str):
        self.mode = mode
        self._sync_mode_buttons()
        self._render()

    def _toggle_mode(self):
        self._set_mode("single" if self.mode == "grid" else "grid")

    def _on_filter_changed(self, _idx: int):
        self.filter_cls = self.cmb_filter.currentData()
        self.queue = self.store.pending(self.filter_cls)
        self._render()

    def _on_grid_size_changed(self, _idx: int):
        self.grid_n = self.cmb_grid.currentData()
        self.tile_side = self._wanted_tile_side()
        self._make_grid_cells()
        if self.mode == "grid":
            self._render()

    def _on_tile_clicked(self, idx: int):
        if idx >= len(self.page):
            return
        if idx in self.decisions:            # a decided tile goes back to "correct"
            del self.decisions[idx]
        elif idx in self.selected:
            self.selected.discard(idx)
        else:
            self.selected.add(idx)
        self._refresh_tile(idx)

    def _refresh_tile(self, idx: int):
        path = self.page[idx]
        dec = self.decisions.get(idx)
        if dec is None:
            state = "selected" if idx in self.selected else "none"
            cap = path.parent.name
        elif dec[0] == RELABEL:
            state, cap = "relabel", f"{path.parent.name}  →  {dec[1]}"
        else:
            state, cap = ("delete", "🗑  delete") if dec[0] == DELETE else ("reject", "✕  unusable")
        self.cells[idx].set_state(state, cap)

    def _select_all(self):
        if self.mode == "grid":
            self.selected = {i for i in range(len(self.page)) if i not in self.decisions}
            for i in range(len(self.page)):
                self._refresh_tile(i)

    def _clear_page(self):
        if self.mode == "grid" and self.page:
            self.decisions.clear()
            self.selected.clear()
            for i in range(len(self.page)):
                self._refresh_tile(i)

    def _on_class_key(self, i: int):
        if i < len(self.classes):
            self._on_class_chosen(self.classes[i])

    def _on_more_class(self, idx: int):
        if idx > 0:
            self._on_class_chosen(self.cmb_more.itemText(idx))
        self.cmb_more.setCurrentIndex(0)

    def _on_class_chosen(self, cls: str):
        if not self.queue:
            return
        if self.mode == "single":
            path = self.queue[0]
            self._commit([(path, RELABEL, cls)], consumed=1)
            return
        if not self.selected:
            self.lbl_help.setText("Select the wrong crops first (click them), then press the class number.")
            return
        for i in sorted(self.selected):
            if self.page[i].parent.name == cls:
                self.decisions.pop(i, None)          # already in that class: nothing to change
            else:
                self.decisions[i] = (RELABEL, cls)
        touched = sorted(self.selected)
        self.selected.clear()
        for i in touched:
            self._refresh_tile(i)

    def _reject(self):
        self._mark(REJECT)

    def _delete(self):
        self._mark(DELETE)

    def _mark(self, kind: str):
        """Unusable (kept aside) or delete (staged, purged later): the selected crops / the current crop."""
        if not self.queue:
            return
        if self.mode == "single":
            self._commit([(self.queue[0], kind)], consumed=1)
            return
        for i in sorted(self.selected):
            self.decisions[i] = (kind,)
        touched = sorted(self.selected)
        self.selected.clear()
        for i in touched:
            self._refresh_tile(i)

    def _primary(self):
        if not self.queue:
            return
        if self.mode == "single":
            self._commit([(self.queue[0], OK)], consumed=1)
            return
        decs = []
        for i, path in enumerate(self.page):
            d = self.decisions.get(i)
            if d is None:
                decs.append((path, OK))
            elif d[0] == RELABEL:
                decs.append((path, RELABEL, d[1]))
            else:
                decs.append((path, d[0]))        # reject or delete
        self._commit(decs, consumed=len(self.page))

    def _skip(self):
        """Leave the crops on screen unreviewed and send them to the back of the queue."""
        n = len(self.page) if self.mode == "grid" else 1
        if len(self.queue) <= n:
            return
        self.queue = self.queue[n:] + self.queue[:n]
        self._render()

    def _commit(self, decisions: list[tuple], consumed: int):
        self.store.apply(decisions)
        del self.queue[:consumed]
        self._render()

    def _undo(self):
        restored = self.store.undo()
        if not restored:
            return
        back = set(restored)
        self.queue = restored + [p for p in self.queue if p not in back]
        self._render()

    def _purge(self, ask: bool = True) -> bool:
        n = self.store.deleted_count()
        if not n:
            return True
        if ask:
            box = QMessageBox(self)
            box.setIcon(QMessageBox.Warning)
            box.setWindowTitle("Delete permanently?")
            box.setText(f"Permanently delete {n} image(s) you marked for deletion?")
            box.setInformativeText(
                "This cannot be undone.\nChoose 'Keep for now' to leave them in classify/_deleted/ "
                "(they are ignored by Split and Train) and decide later."
            )
            yes = box.addButton("Delete permanently", QMessageBox.DestructiveRole)
            box.addButton("Keep for now", QMessageBox.RejectRole)
            box.exec_()
            if box.clickedButton() != yes:
                return False
        self.store.purge_deleted()
        self._refresh_header()
        self._update_controls()
        return True

    def done(self, result: int):
        """Runs for Esc, the close button and accept: save progress, then offer to purge the deleted files."""
        self.store.save()
        self._purge(ask=True)
        super().done(result)
