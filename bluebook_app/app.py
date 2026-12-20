"""Interactive footnote review application.

Loads a .docx, lists its footnotes in document reference order, and presents
each one alongside the Bluebook and Redbook rules governing the selected
source type. Edits are made in a formatting-aware editor and written back into
a copy of the original container.

Review progress, assigned source types, and reviewer notes are not part of the
container; they are kept between runs by
:class:`~bluebook_app.session.SessionStore`.
"""

from __future__ import annotations

import sys
import traceback
from pathlib import Path
from typing import Optional

from PySide6.QtCore import Qt, QSize, QTimer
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
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSplitter,
    QTabWidget,
    QTextBrowser,
    QTextEdit,
    QToolBar,
    QVBoxLayout,
    QWidget,
)
from .abbrev import Abbreviator, DEFAULT_TABLE_SETS
from .caseabbrev import CasePipeline
from .docx_io import FormatVault, read_footnotes, write_footnotes
from .model import Footnote
from .nbsp import NBSP, SpaceLinter, excerpt
from .qt_bridge import (
    SpaceHighlighter,
    apply_runs,
    clone_runs,
    extract_runs,
    replace_selection_with_pieces,
    replace_span_preserving_format,
    runs_to_html,
)
from .rules import SOURCE_TYPES, RuleSet
from .session import SessionStore


EDITOR_FONT = "Times New Roman"
EDITOR_POINT_SIZE = 16

#: Reference pane, a point smaller than the editor so the two are
#: distinguishable at a glance without being jarring.
REFERENCE_POINT_SIZE = 15

#: Notes pane. Smaller than the editor: these are annotations, not copy to
#: be proofread character by character.
NOTES_POINT_SIZE = 13

#: Console. Monospaced, so it reads larger than the same nominal size in a
#: proportional face.
CONSOLE_POINT_SIZE = 11

#: Footnote list previews. Applied to the widget's inherited family rather
#: than EDITOR_FONT, so the list stays in the system UI face.
LIST_POINT_SIZE = 13

PREVIEW_LENGTH = 72
#: Qt represents a paragraph break in selected text as U+2029.
PARAGRAPH_SEPARATOR = "\u2029"


class FootnoteList(QWidget):
    """Left-hand panel listing every footnote with a text preview."""

    def __init__(self) -> None:
        super().__init__()
        self.search = QLineEdit()
        self.search.setPlaceholderText("Filter footnotes\u2026")
        self.search.setClearButtonEnabled(True)

        self.list = QListWidget()
        self.list.setAlternatingRowColors(True)

        list_font = self.list.font()
        list_font.setPointSize(LIST_POINT_SIZE)
        self.list.setFont(list_font)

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
            Number, review marker, note marker, and truncated text preview.
        """
        text = " ".join(footnote.plain_text().split())
        if len(text) > PREVIEW_LENGTH:
            text = text[:PREVIEW_LENGTH].rstrip() + "\u2026"
        marker = "\u2713 " if footnote.reviewed else "   "
        annotated = "\u270e " if footnote.note.strip() else "  "
        return f"{marker}{annotated}{footnote.number}.  {text}"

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


class NotesPane(QWidget):
    """Lower-left panel holding reviewer notes.

    Two scratchpads are offered: one attached to the selected footnote, and
    one applying to the document as a whole. Neither is written into the
    .docx; both are persisted by
    :class:`~bluebook_app.session.SessionStore`.
    """

    #: Interval before an edit is written to the session file, in
    #: milliseconds. Long enough that typing does not touch the disk on every
    #: keystroke, short enough that an unexpected exit loses nothing.
    AUTOSAVE_DELAY = 1500

    def __init__(self) -> None:
        super().__init__()
        self.footnote_note = QPlainTextEdit()
        self.footnote_note.setPlaceholderText(
            "Notes on this footnote\u2026"
        )
        self.document_note = QPlainTextEdit()
        self.document_note.setPlaceholderText(
            "Notes on the document as a whole\u2026"
        )

        for box in (self.footnote_note, self.document_note):
            box.setFont(QFont(EDITOR_FONT, NOTES_POINT_SIZE))
            box.setTabChangesFocus(True)

        self.tabs = QTabWidget()
        self.tabs.addTab(self.footnote_note, "Footnote")
        self.tabs.addTab(self.document_note, "Document")

        layout = QVBoxLayout(self)
        layout.setContentsMargins(4, 4, 4, 4)
        layout.setSpacing(3)
        layout.addWidget(
            QLabel("<span style='color:#666; font-size:11px;'>Notes</span>")
        )
        layout.addWidget(self.tabs, 1)

        self.set_footnote(None, "")

    def set_footnote(self, number: Optional[int], text: str) -> None:
        """Show the note belonging to one footnote.

        Parameters
        ----------
        number : int or None
            Footnote number, used to label the tab. None disables the tab,
            as when no document is loaded.
        text : str
            The stored note.

        Notes
        -----
        Signals are blocked during the load so that populating the box does
        not register as an edit and schedule a write.
        """
        self.footnote_note.blockSignals(True)
        self.footnote_note.setPlainText(text)
        self.footnote_note.blockSignals(False)
        self.footnote_note.setEnabled(number is not None)
        self.tabs.setTabText(
            0, "Footnote" if number is None else f"Footnote {number}"
        )

    def footnote_text(self) -> str:
        """Return the per-footnote note as typed.

        Returns
        -------
        str
            Current contents of the footnote tab.
        """
        return self.footnote_note.toPlainText()

    def set_document_text(self, text: str) -> None:
        """Load the document-wide note.

        Parameters
        ----------
        text : str
            The stored note.
        """
        self.document_note.blockSignals(True)
        self.document_note.setPlainText(text)
        self.document_note.blockSignals(False)

    def document_text(self) -> str:
        """Return the document-wide note as typed.

        Returns
        -------
        str
            Current contents of the document tab.
        """
        return self.document_note.toPlainText()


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


class ConsoleLog(QWidget):
    """Scrolling log of rule triggers and application messages."""

    LEVEL_COLORS = {
        "info": "#444444",
        "change": "#1a6b2a",
        "warn": "#8a6100",
        "error": "#a01010",
    }

    def __init__(self) -> None:
        super().__init__()
        self.view = QPlainTextEdit()
        self.view.setReadOnly(True)
        self.view.setMaximumBlockCount(2000)
        self.view.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.view.setFont(QFont("Menlo, Consolas, monospace", CONSOLE_POINT_SIZE))

        clear = QPushButton("Clear")
        clear.setMaximumWidth(70)
        clear.clicked.connect(self.view.clear)

        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 0, 0)
        header.addWidget(
            QLabel("<span style='color:#666; font-size:11px;'>Console</span>")
        )
        header.addStretch(1)
        header.addWidget(clear)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(6, 4, 6, 6)
        layout.setSpacing(3)
        layout.addLayout(header)
        layout.addWidget(self.view, 1)

    def log(self, message: str, level: str = "info", indent: int = 0) -> None:
        """Append one line to the console.

        Parameters
        ----------
        message : str
            Text to display. Escaped before insertion.
        level : {'info', 'change', 'warn', 'error'}, optional
            Governs the line color.
        indent : int, optional
            Leading indent, in two-space units.
        """
        from html import escape

        color = self.LEVEL_COLORS.get(level, self.LEVEL_COLORS["info"])
        pad = "&nbsp;" * (indent * 4)
        self.view.appendHtml(
            f"<span style='color:{color};'>{pad}{escape(message)}</span>"
        )
        bar = self.view.verticalScrollBar()
        bar.setValue(bar.maximum())

    def rule(self, title: str) -> None:
        """Append a separator line introducing a new operation.

        Parameters
        ----------
        title : str
            Heading text.
        """
        from html import escape

        self.view.appendHtml(
            f"<span style='color:#8c1515; font-weight:600;'>&#9656; "
            f"{escape(title)}</span>"
        )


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
        splitter.addWidget(self._wrap("Above-the-line text", self.reference))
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

    def __init__(
        self, ruleset: Optional[RuleSet], abbreviator: Optional[Abbreviator] = None
    ) -> None:
        super().__init__()
        self.setWindowTitle("Footnote Review")
        self.resize(1480, 920)

        self.path: Optional[Path] = None
        self.footnotes: list[Footnote] = []
        self.vault: Optional[FormatVault] = None
        self.originals: dict[str, list] = {}
        self.current: Optional[int] = None
        self.session = SessionStore()
        self.abbreviator = abbreviator
        self.case_pipeline = (
            CasePipeline(abbreviator) if abbreviator is not None else None
        )

        self.list_panel = FootnoteList()
        self.editor_pane = EditorPane()
        self.rules_panel = RulesPanel(ruleset)
        self.console = ConsoleLog()

        self.notes_panel = NotesPane()
        self._note_timer = QTimer(self)
        self._note_timer.setSingleShot(True)
        self._note_timer.setInterval(NotesPane.AUTOSAVE_DELAY)
        self._note_timer.timeout.connect(self._persist_session)

        # for nonbreaking spaces
        self.linter = SpaceLinter()
        self.highlighter = SpaceHighlighter(
            self.editor_pane.editor.document(), self.linter
        )

        right = QSplitter(Qt.Orientation.Vertical)
        right.addWidget(self.rules_panel)
        right.addWidget(self.console)
        right.setStretchFactor(0, 3)
        right.setStretchFactor(1, 1)
        right.setSizes([620, 280])

        left = QSplitter(Qt.Orientation.Vertical)
        left.addWidget(self.list_panel)
        left.addWidget(self.notes_panel)
        left.setStretchFactor(0, 3)
        left.setStretchFactor(1, 1)
        left.setSizes([600, 300])

        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.addWidget(left)
        splitter.addWidget(self.editor_pane)
        splitter.addWidget(right)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([320, 680, 480])
        self.setCentralWidget(splitter)

        self.editor_pane.editor.setContextMenuPolicy(
            Qt.ContextMenuPolicy.CustomContextMenu
        )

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

        # actions for abbreviating
        self.act_abbrev = QAction("Abbreviate Selection (Periodical)", self)
        self.act_abbrev.setShortcut(QKeySequence("Ctrl+Shift+A"))
        self.act_abbrev.setToolTip(
            "Abbreviate a periodical name against T13, T10, and T6 "
            "(Ctrl+Shift+A)"
        )

        self.act_abbrev_case = QAction("Abbreviate Case (Citation)", self)
        self.act_abbrev_case.setShortcut(QKeySequence("Ctrl+Shift+C"))
        self.act_abbrev_case.setToolTip(
            "Abbreviate a case name for a citation, per BB 10.2.2 "
            "(Ctrl+Shift+C)"
        )

        self.act_abbrev_case_text = QAction("Abbreviate Case (Textual)", self)
        self.act_abbrev_case_text.setShortcut(QKeySequence("Ctrl+Shift+X"))
        self.act_abbrev_case_text.setToolTip(
            "Abbreviate a case name appearing in a textual sentence, per "
            "BB 10.2.1(c) (Ctrl+Shift+X)"
        )

        self.act_state_court = QAction("Citing That State\u2019s Own Courts", self)
        self.act_state_court.setCheckable(True)
        self.act_state_court.setToolTip(
            "BB 10.2.1(f): retain \u201cState,\u201d \u201cCommonwealth,\u201d or "
            "\u201cPeople\u201d and drop the state name"
        )

        # actions for nonbreaking spaces
        self.act_insert_nbsp = QAction("Insert Nonbreaking Space", self)
        self.act_insert_nbsp.setShortcut(QKeySequence("Ctrl+Shift+Space"))
        self.act_insert_nbsp.setToolTip("Insert a nonbreaking space (RB 24.8)")

        self.act_check_spaces = QAction("Check Spaces", self)
        self.act_check_spaces.setShortcut(QKeySequence("Ctrl+Shift+N"))
        self.act_check_spaces.setToolTip("Report RB 24.8 issues in this footnote")

        self.act_fix_spaces = QAction("Fix All Spaces", self)
        self.act_fix_spaces.setShortcut(QKeySequence("Ctrl+Alt+N"))
        self.act_fix_spaces.setToolTip("Correct every flagged space in this footnote")

        # actions for making things bold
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
        edit_menu.addAction(self.act_abbrev)
        edit_menu.addAction(self.act_abbrev_case)
        edit_menu.addAction(self.act_abbrev_case_text)
        edit_menu.addAction(self.act_insert_nbsp)
        edit_menu.addAction(self.act_check_spaces)
        edit_menu.addAction(self.act_fix_spaces)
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
        toolbar.addAction(self.act_abbrev)
        toolbar.addAction(self.act_abbrev_case)
        toolbar.addAction(self.act_check_spaces)
        toolbar.addAction(self.act_fix_spaces)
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

        self.notes_panel.footnote_note.textChanged.connect(self._note_timer.start)
        self.notes_panel.document_note.textChanged.connect(self._note_timer.start)

        # runs the abbreviation
        self.act_abbrev.triggered.connect(lambda: self.abbreviate_selection())
        self.act_abbrev_case.triggered.connect(
            lambda: self.abbreviate_case("citation")
        )
        self.act_abbrev_case_text.triggered.connect(
            lambda: self.abbreviate_case("textual")
        )
        self.editor_pane.editor.customContextMenuRequested.connect(
            self.show_editor_menu
        )

        # runs the NB space check
        self.act_insert_nbsp.triggered.connect(self.insert_nonbreaking_space)
        self.act_check_spaces.triggered.connect(self.check_spaces)
        self.act_fix_spaces.triggered.connect(self.fix_spaces)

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

        restored = self.session.restore(self.path, footnotes)
        self.notes_panel.set_document_text(restored.document_note)
        if restored.restored:
            self.console.log(
                f"Restored progress for {restored.restored} footnote(s) "
                f"from {self.session.location.name}.",
                "info",
            )
            if restored.matched_by == "fingerprint":
                self.console.log(
                    "Matched by footnote identifiers; the file has moved or "
                    "been copied since that progress was recorded.",
                    "warn",
                    indent=1,
                )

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
        self._persist_session()
        self.statusBar().showMessage(f"Saved to {destination}.", 6000)

    # ------------------------------------------------------------------
    # Footnote navigation
    # ------------------------------------------------------------------

    def commit_current(self) -> None:
        """Flush the editor's contents into the active footnote."""
        self._flush_notes()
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
            self.notes_panel.set_footnote(None, "")
            return

        index = item.data(Qt.ItemDataRole.UserRole)
        self.current = index
        footnote = self.footnotes[index]

        self.notes_panel.set_footnote(footnote.number, footnote.note)

        self.editor_pane.heading.setText(
            f"<b>Footnote {footnote.number}</b> "
            f"<span style='color:#888;'>(id {footnote.doc_id})</span>"
        )
        if footnote.context_runs:
            self.editor_pane.reference.setHtml(
                runs_to_html(footnote.context_runs, REFERENCE_POINT_SIZE)
            )
        else:
            self.editor_pane.reference.setHtml(
                "<div style=\"color:#888; font-style:italic;\">"
                "No above-the-line text found for this footnote.</div>"
            )
        apply_runs(self.editor_pane.editor.document(), footnote.runs)
        self.highlighter.rehighlight()
        self.editor_pane.editor.document().setModified(False)

        self.rules_panel.set_key(footnote.source_type)
        self.act_reviewed.blockSignals(True)
        self.act_reviewed.setChecked(footnote.reviewed)
        self.act_reviewed.blockSignals(False)

        self.editor_pane.editor.setFocus()
        self.sync_format_actions()
        self.check_spaces(quiet=True)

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
        self._persist_session()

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
        self._persist_session()

    # ------------------------------------------------------------------
    # Session persistence
    # ------------------------------------------------------------------

    def _flush_notes(self) -> None:
        """Copy the notes pane's contents into the active footnote.

        Notes
        -----
        Called before any write to the session file and whenever the
        selection changes, so a note typed and immediately navigated away
        from is not lost.
        """
        if self.current is None:
            return
        footnote = self.footnotes[self.current]
        typed = self.notes_panel.footnote_text()
        if typed != footnote.note:
            footnote.note = typed
            self.list_panel.refresh_row(self.current)

    def _persist_session(self) -> None:
        """Write review flags, source types, and notes to the session file."""
        if self.path is None:
            return
        self._flush_notes()
        self.session.capture(
            self.path, self.footnotes, self.notes_panel.document_text()
        )
        self.session.save()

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
    # Abbreviation
    # ------------------------------------------------------------------

    def current_table_set(self) -> list[str]:
        """Determine which tables apply to the active footnote.

        Returns
        -------
        list of str
            Table identifiers in priority order, taken from the footnote's
            assigned source type.
        """
        key = "unassigned"
        if self.current is not None:
            key = self.footnotes[self.current].source_type
        return DEFAULT_TABLE_SETS.get(key, DEFAULT_TABLE_SETS["unassigned"])

    def show_editor_menu(self, point) -> None:
        """Present the editor's context menu with abbreviation commands.

        Parameters
        ----------
        point : PySide6.QtCore.QPoint
            Cursor position in viewport coordinates.
        """
        editor = self.editor_pane.editor
        menu = editor.createStandardContextMenu()
        menu.addSeparator()

        cursor = editor.textCursor()
        if not cursor.hasSelection() or self.abbreviator is None:
            placeholder = menu.addAction("Abbreviate selection")
            placeholder.setEnabled(False)
        else:
            tables = self.current_table_set()
            primary = menu.addAction(f"Abbreviate periodical ({', '.join(tables)})")
            primary.setShortcut(QKeySequence("Ctrl+Shift+A"))
            primary.triggered.connect(lambda: self.abbreviate_selection())

            cite = menu.addAction("Abbreviate case \u2014 citation")
            cite.setShortcut(QKeySequence("Ctrl+Shift+C"))
            cite.triggered.connect(lambda: self.abbreviate_case("citation"))

            textual = menu.addAction("Abbreviate case \u2014 textual sentence")
            textual.setShortcut(QKeySequence("Ctrl+Shift+X"))
            textual.triggered.connect(lambda: self.abbreviate_case("textual"))

            submenu = menu.addMenu("Abbreviate using\u2026")
            for key in self.abbreviator.available():
                action = submenu.addAction(self.abbreviator.label(key))
                action.triggered.connect(
                    lambda _checked=False, k=key: self.abbreviate_selection([k])
                )

        menu.addSeparator()
        menu.addAction(self.act_insert_nbsp)
        if self.collect_space_issues():
            menu.addAction(self.act_fix_spaces)

        menu.exec(editor.viewport().mapToGlobal(point))

    def abbreviate_selection(self, tables: Optional[list[str]] = None) -> None:
        """Apply the abbreviation tables to the editor's selection.

        Every proposed change is logged to the console before the text is
        replaced, so the basis for each substitution stays visible.

        Parameters
        ----------
        tables : list of str, optional
            Tables to consult, in priority order. Defaults to the set implied
            by the active footnote's source type.
        """
        editor = self.editor_pane.editor
        cursor = editor.textCursor()

        if self.abbreviator is None:
            self.console.log(
                "No abbreviation tables loaded. Check abbreviations.yaml.", "error"
            )
            return

        if not cursor.hasSelection():
            self.console.log("Nothing selected. Highlight text first.", "warn")
            return

        selected = cursor.selectedText()
        if PARAGRAPH_SEPARATOR in selected:
            self.console.log(
                "Selection spans a paragraph break. Select within one "
                "paragraph.", "warn"
            )
            return

        tables = tables or self.current_table_set()
        proposal = self.abbreviator.analyze(selected, tables)

        self.console.rule(f"Abbreviate \u2014 \u201c{selected}\u201d")
        self.console.log(
            "Tables: " + ", ".join(self.abbreviator.label(t) for t in tables),
            "info",
            indent=1,
        )

        if not proposal.triggers:
            self.console.log("No table entry matched. Text unchanged.", "info", indent=1)
            return

        for trigger in proposal.triggers:
            self.console.log(trigger.describe(), "change", indent=1)

        if not proposal.changed:
            self.console.log("Net result identical. Text unchanged.", "info", indent=1)
            return

        replace_selection_with_pieces(cursor, proposal.pieces)
        editor.setTextCursor(cursor)

        self.console.log(f"Result: \u201c{proposal.text}\u201d", "change", indent=1)
        self.statusBar().showMessage(
            f"{len(proposal.triggers)} change(s) applied.", 4000
        )

    def abbreviate_case(self, mode: str = "citation") -> None:
        """Apply BB R. 10.2 to the editor's selection.

        Parameters
        ----------
        mode : {'citation', 'textual'}
            ``'citation'`` abbreviates in full under BB 10.2.2.
            ``'textual'`` permits only the eight words of BB 10.2.1(c).
        """
        editor = self.editor_pane.editor
        cursor = editor.textCursor()

        if self.case_pipeline is None:
            self.console.log(
                "No abbreviation tables loaded. Check abbreviations.yaml.",
                "error",
            )
            return

        if not cursor.hasSelection():
            self.console.log("Nothing selected. Highlight a case name.", "warn")
            return

        selected = cursor.selectedText()
        if PARAGRAPH_SEPARATOR in selected:
            self.console.log(
                "Selection spans a paragraph break. Select within one "
                "paragraph.", "warn"
            )
            return

        state_court = self.act_state_court.isChecked()
        proposal = self.case_pipeline.analyze(selected, mode, state_court)

        label = "citation" if mode == "citation" else "textual sentence"
        rule = "BB 10.2.2" if mode == "citation" else "BB 10.2.1(c)"
        self.console.rule(f"Case name ({label}) \u2014 \u201c{selected}\u201d")
        self.console.log(f"Governing rule: {rule}.", "info", indent=1)
        if self.case_pipeline.flags_state_exception(selected):
            if state_court:
                self.console.log(
                    "State-court mode: retaining the bare term and dropping "
                    "the state name.", "warn", indent=1
                )
            else:
                self.console.log(
                    "BB 10.2.1(f): if this cites that state\u2019s own courts, "
                    "enable state-court mode instead.", "warn", indent=1
                )

        if not proposal.triggers:
            self.console.log("Nothing to change.", "info", indent=1)
            return

        for trigger in proposal.triggers:
            self.console.log(trigger.describe(), "change", indent=1)

        if not proposal.changed:
            self.console.log("Net result identical.", "info", indent=1)
            return

        replace_selection_with_pieces(cursor, proposal.pieces)
        editor.setTextCursor(cursor)

        self.console.log(f"Result: \u201c{proposal.text}\u201d", "change", indent=1)
        self.statusBar().showMessage(
            f"{len(proposal.triggers)} change(s) applied.", 4000
        )

    # ------------------------------------------------------------------
    # Nonbreaking spaces (RB 24.8)
    # ------------------------------------------------------------------

    def insert_nonbreaking_space(self) -> None:
        """Insert a nonbreaking space at the cursor.

        Notes
        -----
        Provided because Word's Ctrl+Shift+Space is an application shortcut
        rather than an operating-system one, so it produces no character in a
        Qt editor. On macOS, Option+Space inserts U+00A0 at the keyboard-layout
        level and works without this command.
        """
        cursor = self.editor_pane.editor.textCursor()
        fmt = QTextCharFormat(cursor.charFormat())
        cursor.insertText(NBSP, fmt)

    def collect_space_issues(self) -> list[tuple[int, str, object]]:
        """Scan the editor for whitespace violating RB 24.8.

        Returns
        -------
        list of tuple of (int, str, Issue)
            Absolute document position, the containing paragraph's text, and
            the issue, in ascending positional order.
        """
        document = self.editor_pane.editor.document()
        found: list[tuple[int, str, object]] = []
        block = document.begin()
        while block.isValid():
            text = block.text()
            for issue in self.linter.scan(text):
                found.append((block.position() + issue.start, text, issue))
            block = block.next()
        return found

    def check_spaces(self, quiet: bool = False) -> None:
        """Report RB 24.8 issues for the active footnote to the console.

        Parameters
        ----------
        quiet : bool, optional
            Suppress the heading and the all-clear message, so that loading a
            clean footnote does not add noise to the log.
        """
        if self.current is None:
            return
        issues = self.collect_space_issues()
        number = self.footnotes[self.current].number

        if not issues:
            if not quiet:
                self.console.rule(f"Spaces \u2014 footnote {number}")
                self.console.log("No issues found.", "info", indent=1)
            return

        self.console.rule(f"Spaces \u2014 footnote {number}")
        for _, text, issue in issues:
            level = "error" if issue.severity == "spurious" else "warn"
            self.console.log(
                f"{issue.citation}: {excerpt(text, issue)}", level, indent=1
            )
            self.console.log(issue.message, "info", indent=2)
        self.console.log(
            f"{len(issues)} issue(s). Ctrl+Alt+N to fix all.", "info", indent=1
        )

    def fix_spaces(self) -> None:
        """Correct every flagged space in the active footnote.

        Notes
        -----
        Replacements run back to front so that earlier offsets stay valid,
        and the whole pass sits in one edit block, so a single undo reverses
        it. Each substitution inherits the character format of the space it
        replaces, preserving small caps, italics, and unmanaged run
        properties.

        Three kinds of correction are possible: an ordinary space made
        nonbreaking (RB 24.8), a nonbreaking space made ordinary (RB 24.8),
        and a space deleted outright between adjacent single capitals
        (BB R. 6.1(a)). Each is tallied separately in the console.
        """
        if self.current is None:
            return
        issues = self.collect_space_issues()
        if not issues:
            self.console.log("No space issues to fix.", "info")
            return

        document = self.editor_pane.editor.document()
        cursor = QTextCursor(document)
        cursor.beginEditBlock()
        for position, _, issue in reversed(issues):
            replace_span_preserving_format(
                document, position, issue.length, issue.replacement
            )
        cursor.endEditBlock()

        counts: dict[str, int] = {}
        for _, _, issue in issues:
            counts[issue.severity] = counts.get(issue.severity, 0) + 1

        self.console.rule("Spaces \u2014 fixed")
        for severity, label in (
            ("missing", "space(s) made nonbreaking"),
            ("spurious", "nonbreaking space(s) made ordinary"),
            ("remove", "space(s) closed up (BB R. 6.1(a))"),
            ("split", "space(s) inserted (BB R. 6.1(a))"),
        ):
            if counts.get(severity):
                self.console.log(
                    f"{counts[severity]} {label}.", "change", indent=1
                )

        self.statusBar().showMessage(f"{len(issues)} space(s) corrected.", 4000)

    # ------------------------------------------------------------------
    # Shutdown
    # ------------------------------------------------------------------

    def closeEvent(self, event) -> None:  # noqa: N802 - Qt naming
        """Offer to save pending edits before closing.

        Parameters
        ----------
        event : PySide6.QtGui.QCloseEvent
            The close event, accepted or ignored depending on the answer.

        Notes
        -----
        Review progress and notes are written unconditionally, before the
        prompt. Declining to save the .docx discards text edits but not the
        record of what has been reviewed.
        """
        self.commit_current()
        self._persist_session()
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
    otherwise both data files are sought beside the package directory.
    """
    app = QApplication(sys.argv)
    app.setApplicationName("Footnote Review")

    root = Path(__file__).resolve().parent.parent
    rules_path = Path(sys.argv[1]) if len(sys.argv) > 1 else root / "rules.yaml"
    abbrev_path = root / "abbreviations.yaml"

    try:
        ruleset = RuleSet.load(rules_path)
    except Exception:  # noqa: BLE001 - app remains usable without rules
        ruleset = None

    try:
        abbreviator = Abbreviator.load(abbrev_path)
    except Exception:  # noqa: BLE001 - app remains usable without tables
        abbreviator = None

    window = MainWindow(ruleset, abbreviator)
    window.show()

    if ruleset is None:
        window.console.log(f"Rule set not loaded from {rules_path}.", "error")
    if abbreviator is None:
        window.console.log(f"Tables not loaded from {abbrev_path}.", "error")
    else:
        window.console.log(
            "Tables loaded: " + ", ".join(abbreviator.available()) + ".", "info"
        )
    window.console.log(f"Session state: {window.session.location}.", "info")

    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())