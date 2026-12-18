"""Interactive footnote review application.

Loads a .docx, lists its footnotes in document reference order, and presents
each one alongside the Bluebook and Redbook rules governing the selected
source type. Edits are made in a formatting-aware editor and written back into
a copy of the original container.
"""

from __future__ import annotations

import sys
import traceback
from pathlib import Path
from typing import Optional

from PySide6.QtCore import Qt, QSize
from PySide6.QtGui import (
    QAction,
    QFont,
    QKeySequence,
    QTextCharFormat,
    QTextCursor,
)
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QSplitter,
    QTextBrowser,
    QTextEdit,
    QToolBar,
    QVBoxLayout,
    QWidget,
)

from .docx_io import FormatVault, read_footnotes, write_footnotes
from .model import Footnote
from .qt_bridge import apply_runs, clone_runs, extract_runs, runs_to_html
from .rules import SOURCE_TYPES, RuleSet

EDITOR_FONT = "Times New Roman"
EDITOR_POINT_SIZE = 12
PREVIEW_LENGTH = 72


class FootnoteList(QWidget):
    """Left-hand panel listing every footnote with a text preview."""

    def __init__(self) -> None:
        super().__init__()
        self.search = QLineEdit()
        self.search.setPlaceholderText("Filter footnotes\u2026")
        self.search.setClearButtonEnabled(True)

        self.list = QListWidget()
        self.list.setAlternatingRowColors(True)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(4, 4, 4, 4)
        layout.addWidget(self.search)
        layout.addWidget(self.list)

        self.search.textChanged.connect(self._apply_filter)
        self._footnotes: list[Footnote] = []

    def populate(self, footnotes: list[Footnote]) -> None:
        """Rebuild the list from a set of footnotes.

        Parameters
        ----------
        footnotes : list of Footnote
            Footnotes in document reference order.
        """
        self._footnotes = footnotes
        self.list.clear()
        for index, footnote in enumerate(footnotes):
            item = QListWidgetItem(self._label(footnote))
            item.setData(Qt.ItemDataRole.UserRole, index)
            self.list.addItem(item)
        self._apply_filter(self.search.text())

    def refresh_row(self, index: int) -> None:
        """Update one row's label after its footnote changed.

        Parameters
        ----------
        index : int
            Position of the footnote in the backing list.
        """
        for row in range(self.list.count()):
            item = self.list.item(row)
            if item.data(Qt.ItemDataRole.UserRole) == index:
                item.setText(self._label(self._footnotes[index]))
                return

    def select(self, index: int) -> None:
        """Programmatically select a footnote by backing-list position.

        Parameters
        ----------
        index : int
            Position of the footnote to select.
        """
        for row in range(self.list.count()):
            item = self.list.item(row)
            if item.data(Qt.ItemDataRole.UserRole) == index:
                self.list.setCurrentRow(row)
                return

    @staticmethod
    def _label(footnote: Footnote) -> str:
        """Compose the display label for one footnote.

        Parameters
        ----------
        footnote : Footnote
            Footnote to describe.

        Returns
        -------
        str
            Number, review marker, and truncated text preview.
        """
        text = " ".join(footnote.plain_text().split())
        if len(text) > PREVIEW_LENGTH:
            text = text[:PREVIEW_LENGTH].rstrip() + "\u2026"
        marker = "\u2713 " if footnote.reviewed else "   "
        return f"{marker}{footnote.number}.  {text}"

    def _apply_filter(self, needle: str) -> None:
        """Hide rows whose footnote text does not contain the filter string.

        Parameters
        ----------
        needle : str
            Case-insensitive search text.
        """
        needle = needle.strip().lower()
        for row in range(self.list.count()):
            item = self.list.item(row)
            index = item.data(Qt.ItemDataRole.UserRole)
            haystack = self._footnotes[index].plain_text().lower()
            item.setHidden(bool(needle) and needle not in haystack)


class RulesPanel(QWidget):
    """Right-hand panel showing the rules for the selected source type."""

    def __init__(self, ruleset: Optional[RuleSet]) -> None:
        super().__init__()
        self._ruleset = ruleset

        self.selector = QComboBox()
        for key, label in SOURCE_TYPES:
            self.selector.addItem(label, key)

        self.view = QTextBrowser()
        self.view.setOpenExternalLinks(True)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(6, 6, 6, 6)
        layout.addWidget(QLabel("<b>Source type</b>"))
        layout.addWidget(self.selector)
        layout.addSpacing(6)
        layout.addWidget(self.view, 1)

    def current_key(self) -> str:
        """Return the currently selected source-type key.

        Returns
        -------
        str
            Key into the rule set, e.g. ``"case"``.
        """
        return self.selector.currentData()

    def set_key(self, key: str) -> None:
        """Select a source type without emitting a change signal.

        Parameters
        ----------
        key : str
            Source-type key to display.
        """
        self.selector.blockSignals(True)
        index = self.selector.findData(key)
        self.selector.setCurrentIndex(index if index >= 0 else 0)
        self.selector.blockSignals(False)
        self.show_rules(self.current_key())

    def show_rules(self, key: str) -> None:
        """Render the rule text and examples for a source type.

        Parameters
        ----------
        key : str
            Source-type key.
        """
        if self._ruleset is None:
            self.view.setHtml(
                "<p style='color:#a00;'>No rule set loaded. Place "
                "<code>rules.yaml</code> beside the package or pass its path "
                "on the command line.</p>"
            )
            return
        self.view.setHtml(self._ruleset.html(key))


class EditorPane(QWidget):
    """Main pane: read-only reference view above, live editor below."""

    def __init__(self) -> None:
        super().__init__()
        self.heading = QLabel("<i>No document loaded.</i>")
        self.heading.setContentsMargins(4, 2, 4, 2)

        self.reference = QTextBrowser()
        self.reference.setMinimumHeight(90)

        self.editor = QTextEdit()
        self.editor.setAcceptRichText(False)
        self.editor.setMinimumHeight(140)
        self.editor.setTabChangesFocus(False)

        font = QFont(EDITOR_FONT, EDITOR_POINT_SIZE)
        self.editor.setFont(font)
        self.editor.document().setDefaultFont(font)

        splitter = QSplitter(Qt.Orientation.Vertical)
        splitter.addWidget(self._wrap("As loaded", self.reference))
        splitter.addWidget(self._wrap("Working copy", self.editor))
        splitter.setSizes([180, 320])

        layout = QVBoxLayout(self)
        layout.setContentsMargins(4, 4, 4, 4)
        layout.addWidget(self.heading)
        layout.addWidget(splitter, 1)

    @staticmethod
    def _wrap(title: str, widget: QWidget) -> QWidget:
        """Pair a widget with a small caption above it.

        Parameters
        ----------
        title : str
            Caption text.
        widget : PySide6.QtWidgets.QWidget
            Widget to caption.

        Returns
        -------
        PySide6.QtWidgets.QWidget
            Container holding the caption and the widget.
        """
        box = QWidget()
        layout = QVBoxLayout(box)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(2)
        caption = QLabel(f"<span style='color:#666; font-size:11px;'>{title}</span>")
        layout.addWidget(caption)
        layout.addWidget(widget, 1)
        return box


class MainWindow(QMainWindow):
    """Application window coordinating the list, editor, and rules panels."""

    def __init__(self, ruleset: Optional[RuleSet]) -> None:
        super().__init__()
        self.setWindowTitle("Footnote Review")
        self.resize(1480, 920)

        self.path: Optional[Path] = None
        self.footnotes: list[Footnote] = []
        self.vault: Optional[FormatVault] = None
        self.originals: dict[str, list] = {}
        self.current: Optional[int] = None

        self.list_panel = FootnoteList()
        self.editor_pane = EditorPane()
        self.rules_panel = RulesPanel(ruleset)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.addWidget(self.list_panel)
        splitter.addWidget(self.editor_pane)
        splitter.addWidget(self.rules_panel)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([340, 700, 440])
        self.setCentralWidget(splitter)

        self._build_actions()
        self._wire()
        self.statusBar().showMessage("Open a .docx to begin.")

    # ------------------------------------------------------------------
    # Construction
    # ------------------------------------------------------------------

    def _build_actions(self) -> None:
        """Create menus, toolbars, and keyboard shortcuts."""
        self.act_open = QAction("&Open\u2026", self)
        self.act_open.setShortcut(QKeySequence.StandardKey.Open)

        self.act_save = QAction("&Save", self)
        self.act_save.setShortcut(QKeySequence.StandardKey.Save)

        self.act_save_as = QAction("Save &As\u2026", self)
        self.act_save_as.setShortcut(QKeySequence.StandardKey.SaveAs)

        self.act_prev = QAction("Previous", self)
        self.act_prev.setShortcut(QKeySequence("Alt+Up"))

        self.act_next = QAction("Next", self)
        self.act_next.setShortcut(QKeySequence("Alt+Down"))

        self.act_reviewed = QAction("Mark Reviewed", self)
        self.act_reviewed.setCheckable(True)
        self.act_reviewed.setShortcut(QKeySequence("Ctrl+D"))

        self.act_revert = QAction("Revert Footnote", self)
        self.act_revert.setShortcut(QKeySequence("Ctrl+Shift+Z"))

        self.act_bold = QAction("B", self)
        self.act_bold.setCheckable(True)
        self.act_bold.setShortcut(QKeySequence.StandardKey.Bold)
        self.act_bold.setToolTip("Bold (Ctrl+B)")

        self.act_italic = QAction("I", self)
        self.act_italic.setCheckable(True)
        self.act_italic.setShortcut(QKeySequence.StandardKey.Italic)
        self.act_italic.setToolTip("Italic (Ctrl+I)")

        self.act_small_caps = QAction("SC", self)
        self.act_small_caps.setCheckable(True)
        self.act_small_caps.setShortcut(QKeySequence("Ctrl+Shift+K"))
        self.act_small_caps.setToolTip("Small caps (Ctrl+Shift+K)")

        self.act_underline = QAction("U", self)
        self.act_underline.setCheckable(True)
        self.act_underline.setShortcut(QKeySequence.StandardKey.Underline)
        self.act_underline.setToolTip("Underline (Ctrl+U)")

        self.act_super = QAction("x\u00b2", self)
        self.act_super.setCheckable(True)
        self.act_super.setShortcut(QKeySequence("Ctrl+Shift+="))
        self.act_super.setToolTip("Superscript")

        file_menu = self.menuBar().addMenu("&File")
        file_menu.addActions([self.act_open, self.act_save, self.act_save_as])

        edit_menu = self.menuBar().addMenu("&Edit")
        edit_menu.addActions(
            [self.act_bold, self.act_italic, self.act_small_caps,
             self.act_underline, self.act_super]
        )
        edit_menu.addSeparator()
        edit_menu.addAction(self.act_revert)

        nav_menu = self.menuBar().addMenu("&Navigate")
        nav_menu.addActions([self.act_prev, self.act_next, self.act_reviewed])

        toolbar = QToolBar("Main")
        toolbar.setIconSize(QSize(18, 18))
        toolbar.addActions([self.act_open, self.act_save])
        toolbar.addSeparator()
        toolbar.addActions([self.act_prev, self.act_next, self.act_reviewed])
        toolbar.addSeparator()
        toolbar.addActions(
            [self.act_bold, self.act_italic, self.act_small_caps,
             self.act_underline, self.act_super]
        )
        toolbar.addSeparator()
        toolbar.addAction(self.act_revert)
        self.addToolBar(toolbar)

        bold_font = QFont()
        bold_font.setBold(True)
        self.act_bold.setFont(bold_font)
        italic_font = QFont()
        italic_font.setItalic(True)
        self.act_italic.setFont(italic_font)

    def _wire(self) -> None:
        """Connect widget signals to their handlers."""
        self.act_open.triggered.connect(self.open_document)
        self.act_save.triggered.connect(self.save_document)
        self.act_save_as.triggered.connect(lambda: self.save_document(ask=True))
        self.act_prev.triggered.connect(lambda: self.step(-1))
        self.act_next.triggered.connect(lambda: self.step(1))
        self.act_reviewed.toggled.connect(self.set_reviewed)
        self.act_revert.triggered.connect(self.revert_footnote)

        self.act_bold.triggered.connect(self.toggle_bold)
        self.act_italic.triggered.connect(self.toggle_italic)
        self.act_small_caps.triggered.connect(self.toggle_small_caps)
        self.act_underline.triggered.connect(self.toggle_underline)
        self.act_super.triggered.connect(self.toggle_superscript)

        self.list_panel.list.currentItemChanged.connect(self.on_selection_changed)
        self.rules_panel.selector.currentIndexChanged.connect(self.on_type_changed)
        self.editor_pane.editor.cursorPositionChanged.connect(self.sync_format_actions)

    # ------------------------------------------------------------------
    # Document lifecycle
    # ------------------------------------------------------------------

    def open_document(self) -> None:
        """Prompt for a .docx and load its footnotes."""
        path, _ = QFileDialog.getOpenFileName(
            self, "Open document", "", "Word documents (*.docx)"
        )
        if not path:
            return
        try:
            footnotes, vault = read_footnotes(path)
        except Exception as exc:  # noqa: BLE001 - surfaced to the user
            QMessageBox.critical(
                self, "Could not read document", f"{exc}\n\n{traceback.format_exc()}"
            )
            return

        self.path = Path(path)
        self.footnotes = footnotes
        self.vault = vault
        self.originals = {fn.doc_id: clone_runs(fn.runs) for fn in footnotes}
        self.current = None

        self.list_panel.populate(footnotes)
        self.setWindowTitle(f"Footnote Review \u2014 {self.path.name}")
        self.statusBar().showMessage(f"Loaded {len(footnotes)} footnotes.")
        if footnotes:
            self.list_panel.select(0)

    def save_document(self, ask: bool = False) -> None:
        """Write edited footnotes back to disk.

        Parameters
        ----------
        ask : bool, optional
            When True, always prompt for a destination. When False, overwrite
            the opened file after taking a ``.bak.docx`` copy.
        """
        if self.path is None or self.vault is None:
            return
        self.commit_current()

        destination = self.path
        if ask:
            suggested = str(self.path.with_name(self.path.stem + " (edited).docx"))
            chosen, _ = QFileDialog.getSaveFileName(
                self, "Save as", suggested, "Word documents (*.docx)"
            )
            if not chosen:
                return
            destination = Path(chosen)

        try:
            write_footnotes(self.path, destination, self.footnotes, self.vault)
        except Exception as exc:  # noqa: BLE001 - surfaced to the user
            QMessageBox.critical(
                self, "Could not save", f"{exc}\n\n{traceback.format_exc()}"
            )
            return

        self.editor_pane.editor.document().setModified(False)
        self.statusBar().showMessage(f"Saved to {destination}.", 6000)

    # ------------------------------------------------------------------
    # Footnote navigation
    # ------------------------------------------------------------------

    def commit_current(self) -> None:
        """Flush the editor's contents into the active footnote."""
        if self.current is None:
            return
        document = self.editor_pane.editor.document()
        if not document.isModified():
            return
        footnote = self.footnotes[self.current]
        footnote.runs = extract_runs(document)
        self.list_panel.refresh_row(self.current)
        document.setModified(False)

    def on_selection_changed(
        self, item: Optional[QListWidgetItem], _previous: Optional[QListWidgetItem]
    ) -> None:
        """Load the newly selected footnote into the editor.

        Parameters
        ----------
        item : PySide6.QtWidgets.QListWidgetItem or None
            Newly selected row.
        _previous : PySide6.QtWidgets.QListWidgetItem or None
            Previously selected row. Unused.
        """
        self.commit_current()
        if item is None:
            self.current = None
            return

        index = item.data(Qt.ItemDataRole.UserRole)
        self.current = index
        footnote = self.footnotes[index]

        self.editor_pane.heading.setText(
            f"<b>Footnote {footnote.number}</b> "
            f"<span style='color:#888;'>(id {footnote.doc_id})</span>"
        )
        self.editor_pane.reference.setHtml(
            runs_to_html(self.originals.get(footnote.doc_id, footnote.runs))
        )
        apply_runs(self.editor_pane.editor.document(), footnote.runs)

        self.rules_panel.set_key(footnote.source_type)
        self.act_reviewed.blockSignals(True)
        self.act_reviewed.setChecked(footnote.reviewed)
        self.act_reviewed.blockSignals(False)

        self.editor_pane.editor.setFocus()
        self.sync_format_actions()

    def step(self, delta: int) -> None:
        """Move to an adjacent visible footnote.

        Parameters
        ----------
        delta : int
            ``-1`` for the previous footnote, ``1`` for the next.
        """
        rows = [
            row
            for row in range(self.list_panel.list.count())
            if not self.list_panel.list.item(row).isHidden()
        ]
        if not rows:
            return
        current_row = self.list_panel.list.currentRow()
        position = rows.index(current_row) if current_row in rows else -1
        target = max(0, min(len(rows) - 1, position + delta))
        self.list_panel.list.setCurrentRow(rows[target])

    def set_reviewed(self, checked: bool) -> None:
        """Flag or unflag the active footnote as reviewed.

        Parameters
        ----------
        checked : bool
            New review state.
        """
        if self.current is None:
            return
        self.footnotes[self.current].reviewed = checked
        self.list_panel.refresh_row(self.current)

    def revert_footnote(self) -> None:
        """Restore the active footnote to its as-loaded state."""
        if self.current is None:
            return
        footnote = self.footnotes[self.current]
        original = self.originals.get(footnote.doc_id)
        if original is None:
            return
        if (
            QMessageBox.question(
                self,
                "Revert footnote",
                f"Discard all edits to footnote {footnote.number}?",
            )
            != QMessageBox.StandardButton.Yes
        ):
            return
        footnote.runs = clone_runs(original)
        apply_runs(self.editor_pane.editor.document(), footnote.runs)
        self.list_panel.refresh_row(self.current)

    def on_type_changed(self, _index: int) -> None:
        """Record a new source type and refresh the rules panel.

        Parameters
        ----------
        _index : int
            Combo-box row. Unused; the key is read from the panel.
        """
        key = self.rules_panel.current_key()
        self.rules_panel.show_rules(key)
        if self.current is not None:
            self.footnotes[self.current].source_type = key

    # ------------------------------------------------------------------
    # Character formatting
    # ------------------------------------------------------------------

    def _merge(self, fmt: QTextCharFormat) -> None:
        """Apply a character format to the selection or the insertion point.

        Parameters
        ----------
        fmt : PySide6.QtGui.QTextCharFormat
            Format to merge. Only the properties it sets are affected, so the
            vault index and all unmanaged properties survive untouched.
        """
        editor = self.editor_pane.editor
        cursor = editor.textCursor()
        if not cursor.hasSelection():
            cursor.select(QTextCursor.SelectionType.WordUnderCursor)
        cursor.mergeCharFormat(fmt)
        editor.mergeCurrentCharFormat(fmt)

    def toggle_bold(self) -> None:
        """Toggle bold on the current selection."""
        fmt = QTextCharFormat()
        weight = (
            QFont.Weight.Bold if self.act_bold.isChecked() else QFont.Weight.Normal
        )
        fmt.setFontWeight(weight)
        self._merge(fmt)

    def toggle_italic(self) -> None:
        """Toggle italics on the current selection."""
        fmt = QTextCharFormat()
        fmt.setFontItalic(self.act_italic.isChecked())
        self._merge(fmt)

    def toggle_underline(self) -> None:
        """Toggle underlining on the current selection."""
        fmt = QTextCharFormat()
        fmt.setFontUnderline(self.act_underline.isChecked())
        self._merge(fmt)

    def toggle_small_caps(self) -> None:
        """Toggle small caps on the current selection.

        The underlying characters are never altered; only the rendering
        changes, so the original case survives the save.
        """
        fmt = QTextCharFormat()
        fmt.setFontCapitalization(
            QFont.Capitalization.SmallCaps
            if self.act_small_caps.isChecked()
            else QFont.Capitalization.MixedCase
        )
        self._merge(fmt)

    def toggle_superscript(self) -> None:
        """Toggle superscript on the current selection."""
        fmt = QTextCharFormat()
        fmt.setVerticalAlignment(
            QTextCharFormat.VerticalAlignment.AlignSuperScript
            if self.act_super.isChecked()
            else QTextCharFormat.VerticalAlignment.AlignNormal
        )
        self._merge(fmt)

    def sync_format_actions(self) -> None:
        """Reflect the format at the cursor in the toolbar's checked states."""
        fmt = self.editor_pane.editor.currentCharFormat()
        for action, state in (
            (self.act_bold, fmt.fontWeight() >= QFont.Weight.DemiBold),
            (self.act_italic, fmt.fontItalic()),
            (self.act_underline, fmt.fontUnderline()),
            (
                self.act_small_caps,
                fmt.fontCapitalization() == QFont.Capitalization.SmallCaps,
            ),
            (
                self.act_super,
                fmt.verticalAlignment()
                == QTextCharFormat.VerticalAlignment.AlignSuperScript,
            ),
        ):
            action.blockSignals(True)
            action.setChecked(state)
            action.blockSignals(False)

    # ------------------------------------------------------------------
    # Shutdown
    # ------------------------------------------------------------------

    def closeEvent(self, event) -> None:  # noqa: N802 - Qt naming
        """Offer to save pending edits before closing.

        Parameters
        ----------
        event : PySide6.QtGui.QCloseEvent
            The close event, accepted or ignored depending on the answer.
        """
        self.commit_current()
        if self.path is None:
            event.accept()
            return
        answer = QMessageBox.question(
            self,
            "Close",
            "Save changes before closing?",
            QMessageBox.StandardButton.Yes
            | QMessageBox.StandardButton.No
            | QMessageBox.StandardButton.Cancel,
        )
        if answer == QMessageBox.StandardButton.Cancel:
            event.ignore()
            return
        if answer == QMessageBox.StandardButton.Yes:
            self.save_document(ask=True)
        event.accept()


def main() -> int:
    """Launch the application.

    Returns
    -------
    int
        Process exit code.

    Notes
    -----
    An optional command-line argument supplies the path to ``rules.yaml``;
    otherwise the file is sought beside the package directory.
    """
    app = QApplication(sys.argv)
    app.setApplicationName("Footnote Review")

    rules_path = Path(sys.argv[1]) if len(sys.argv) > 1 else (
        Path(__file__).resolve().parent.parent / "rules.yaml"
    )
    try:
        ruleset = RuleSet.load(rules_path)
    except Exception:  # noqa: BLE001 - app remains usable without rules
        ruleset = None

    window = MainWindow(ruleset)
    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())