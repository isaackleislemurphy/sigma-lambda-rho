"""Translate between the run model and Qt's rich-text document.

``QTextDocument`` is used as the editing surface because it models small caps
as a genuine character property (``QFont.Capitalization.SmallCaps``) rather
than by upcasing the underlying text. Preserving the literal characters is
essential: once ``Yale L.J.`` is upcased for display, the original casing is
unrecoverable on save.
"""

from __future__ import annotations

import copy

from PySide6.QtCore import Qt
from PySide6.QtGui import (
    QColor,
    QFont,
    QSyntaxHighlighter,
    QTextCharFormat,
    QTextCursor,
    QTextDocument,
)

from .model import Run, normalize, PARAGRAPH_BREAK

#: Property slot on QTextCharFormat used to ferry the FormatVault index
#: through the editor. Qt preserves user properties across fragment splits,
#: merges, copies, and undo, which is what makes opaque preservation of
#: unmanaged run properties possible.
RPR_ID_PROPERTY = 0x100001

HIGHLIGHT_COLOR = QColor(255, 255, 0)

#: Qt inserts U+2028 for soft line breaks within a block. These map back to
#: ``w:br`` on save.
LINE_SEPARATOR = "\u2028"

#: Inline images and other embedded objects surface as U+FFFC. The editor has
#: no way to round-trip them, so they are dropped rather than written back as
#: literal text.
OBJECT_REPLACEMENT = "\ufffc"


def char_format(run: Run) -> QTextCharFormat:
    """Build a Qt character format from a run's managed toggles.

    Parameters
    ----------
    run : Run
        Source run.

    Returns
    -------
    PySide6.QtGui.QTextCharFormat
        Format carrying the seven managed toggles, vertical alignment, and the
        vault index identifying the run's original ``w:rPr``.
    """
    fmt = QTextCharFormat()
    fmt.setFontItalic(run.italic)
    fmt.setFontWeight(QFont.Weight.Bold if run.bold else QFont.Weight.Normal)
    fmt.setFontUnderline(run.underline)
    fmt.setFontStrikeOut(run.strike)

    if run.small_caps:
        fmt.setFontCapitalization(QFont.Capitalization.SmallCaps)
    elif run.all_caps:
        fmt.setFontCapitalization(QFont.Capitalization.AllUppercase)
    else:
        fmt.setFontCapitalization(QFont.Capitalization.MixedCase)

    if run.vert_align == "superscript":
        fmt.setVerticalAlignment(QTextCharFormat.VerticalAlignment.AlignSuperScript)
    elif run.vert_align == "subscript":
        fmt.setVerticalAlignment(QTextCharFormat.VerticalAlignment.AlignSubScript)
    else:
        fmt.setVerticalAlignment(QTextCharFormat.VerticalAlignment.AlignNormal)

    if run.highlight:
        fmt.setBackground(HIGHLIGHT_COLOR)

    if run.rpr_id is not None:
        fmt.setProperty(RPR_ID_PROPERTY, int(run.rpr_id))

    return fmt


def run_from_format(text: str, fmt: QTextCharFormat) -> Run:
    """Reconstruct a run from editor text and its character format.

    Parameters
    ----------
    text : str
        Literal text of the span.
    fmt : PySide6.QtGui.QTextCharFormat
        Format governing that span.

    Returns
    -------
    Run
        Run carrying the managed toggles and, where present, the vault index
        needed to restore unmanaged run properties on save.
    """
    capitalization = fmt.fontCapitalization()
    vertical = fmt.verticalAlignment()

    if vertical == QTextCharFormat.VerticalAlignment.AlignSuperScript:
        vert_align = "superscript"
    elif vertical == QTextCharFormat.VerticalAlignment.AlignSubScript:
        vert_align = "subscript"
    else:
        vert_align = None

    rpr_id = None
    if fmt.hasProperty(RPR_ID_PROPERTY):
        rpr_id = int(fmt.property(RPR_ID_PROPERTY))

    return Run(
        text=text,
        bold=fmt.fontWeight() >= QFont.Weight.DemiBold,
        italic=fmt.fontItalic(),
        small_caps=capitalization == QFont.Capitalization.SmallCaps,
        all_caps=capitalization == QFont.Capitalization.AllUppercase,
        underline=fmt.fontUnderline(),
        strike=fmt.fontStrikeOut(),
        highlight=fmt.background().style() != Qt.BrushStyle.NoBrush,
        vert_align=vert_align,
        rpr_id=rpr_id,
    )


def apply_runs(document: QTextDocument, runs: list[Run]) -> None:
    """Replace a document's contents with the given runs.

    Parameters
    ----------
    document : PySide6.QtGui.QTextDocument
        Target document. Cleared before writing.
    runs : list of Run
        Content to render. A run whose text is exactly ``"\\n"`` is treated as
        a paragraph break.

    Notes
    -----
    Undo is disabled during the rebuild and re-enabled afterward, so loading a
    footnote does not leave a spurious entry on the undo stack.
    """
    document.setUndoRedoEnabled(False)
    document.clear()

    cursor = QTextCursor(document)
    cursor.beginEditBlock()
    for run in runs:
        if run.text == PARAGRAPH_BREAK:
            cursor.insertBlock()
            cursor.setCharFormat(QTextCharFormat())
            continue
        cursor.insertText(run.text.replace("\n", LINE_SEPARATOR), char_format(run))
    cursor.endEditBlock()

    document.setUndoRedoEnabled(True)
    document.setModified(False)


def extract_runs(document: QTextDocument) -> list[Run]:
    """Read a document back out as a run sequence.

    Parameters
    ----------
    document : PySide6.QtGui.QTextDocument
        Source document.

    Returns
    -------
    list of Run
        Coalesced runs, with paragraph breaks represented by sentinel runs.

    Notes
    -----
    Formatting is sampled one character at a time rather than through
    ``QTextBlock.iterator``, whose binding differs across PySide releases.
    Adjacent characters sharing a format are merged by
    :func:`~bluebook_app.model.normalize`, so the cost is bounded by footnote
    length and the output is identical.

    A soft line break that happens to form a fragment of its own will be
    written back as a paragraph break rather than a ``w:br``. This is the one
    formatting detail the round trip does not reproduce exactly.
    """
    runs: list[Run] = []
    cursor = QTextCursor(document)

    block = document.begin()
    first = True
    while block.isValid():
        if not first:
            runs.append(Run(text=PARAGRAPH_BREAK))
        first = False

        text = block.text()
        base = block.position()
        for offset, char in enumerate(text):
            if char == OBJECT_REPLACEMENT:
                continue
            cursor.setPosition(base + offset + 1)
            runs.append(
                run_from_format(
                    "\n" if char == LINE_SEPARATOR else char,
                    cursor.charFormat(),
                )
            )
        block = block.next()

    return normalize(runs)


def clone_runs(runs: list[Run]) -> list[Run]:
    """Deep-copy a run sequence.

    Used to snapshot a footnote's as-loaded state so edits can be reverted.

    Parameters
    ----------
    runs : list of Run
        Sequence to copy.

    Returns
    -------
    list of Run
        Independent copy.
    """
    return [copy.copy(run) for run in runs]


def runs_to_html(runs: list[Run], point_size: int = 11) -> str:
    """Render runs as read-only HTML for the reference pane.

    Parameters
    ----------
    runs : list of Run
        Content to render.
    point_size : int, optional
        Base font size in points.

    Returns
    -------
    str
        HTML fragment. Small caps are rendered via ``font-variant`` so the
        underlying characters remain visible in their original case.
    """
    from html import escape

    paragraphs: list[list[str]] = [[]]
    for run in runs:
        if run.text == PARAGRAPH_BREAK:
            paragraphs.append([])
            continue

        styles: list[str] = []
        if run.small_caps:
            styles.append("font-variant: small-caps")
        if run.all_caps:
            styles.append("text-transform: uppercase")
        if run.highlight:
            styles.append(f"background-color: {HIGHLIGHT_COLOR.name()}")

        body = escape(run.text).replace("\n", "<br/>").replace("\t", "&emsp;")
        if run.italic:
            body = f"<i>{body}</i>"
        if run.bold:
            body = f"<b>{body}</b>"
        if run.underline:
            body = f"<u>{body}</u>"
        if run.strike:
            body = f"<s>{body}</s>"
        if run.vert_align == "superscript":
            body = f"<sup>{body}</sup>"
        elif run.vert_align == "subscript":
            body = f"<sub>{body}</sub>"

        style = f' style="{"; ".join(styles)}"' if styles else ""
        paragraphs[-1].append(f"<span{style}>{body}</span>")

    rendered = "".join(
        f"<p style='margin: 0 0 8px 0;'>{''.join(parts)}</p>"
        for parts in paragraphs
        if parts
    )
    return (
        f"<div style=\"font-family: 'Times New Roman', serif; "
        f'font-size: {point_size}pt; line-height: 140%;">{rendered}</div>'
    )


def replace_selection_with_pieces(
    cursor: QTextCursor, pieces: list[tuple[str, int]]
) -> None:
    """Substitute a selection, carrying formats over from the source text.

    Each piece's character format is sampled from the character it derives
    from *before* the deletion occurs, so small caps, italics, and the
    ``RPR_ID_PROPERTY`` carried on the original fragments all survive.

    Parameters
    ----------
    cursor : PySide6.QtGui.QTextCursor
        Cursor with an active selection. Mutated in place; on return it
        selects the newly inserted text.
    pieces : list of tuple of (str, int)
        Replacement spans paired with their offset within the selection.

    Notes
    -----
    The whole substitution is wrapped in a single edit block, so one Ctrl+Z
    reverses it.
    """
    if not cursor.hasSelection() or not pieces:
        return

    start = cursor.selectionStart()
    end = cursor.selectionEnd()

    probe = QTextCursor(cursor.document())
    formats: list[QTextCharFormat] = []
    for _, offset in pieces:
        # charFormat() reports the format of the character *before* the
        # cursor, so sample one position past the character of interest.
        probe.setPosition(min(start + offset + 1, end))
        formats.append(QTextCharFormat(probe.charFormat()))

    cursor.beginEditBlock()
    cursor.removeSelectedText()
    for (text, _), fmt in zip(pieces, formats):
        cursor.insertText(text, fmt)
    finish = cursor.position()
    cursor.endEditBlock()

    cursor.setPosition(start)
    cursor.setPosition(finish, QTextCursor.MoveMode.KeepAnchor)


def replace_span_preserving_format(
    document: QTextDocument, start: int, length: int, text: str
) -> None:
    """Replace a span of a document, carrying its character format over.

    Parameters
    ----------
    document : PySide6.QtGui.QTextDocument
        Document to modify.
    start : int
        Absolute position of the span's first character.
    length : int
        Length of the span.
    text : str
        Replacement text.

    Notes
    -----
    The format is sampled from the span's final character, which for the
    single-character substitutions this is used for is the character being
    replaced. The ``RPR_ID_PROPERTY`` therefore survives, and the run is not
    split on save.
    """
    cursor = QTextCursor(document)
    cursor.setPosition(start)
    cursor.setPosition(start + length, QTextCursor.MoveMode.KeepAnchor)
    if not text:
        cursor.removeSelectedText()
        return
    fmt = QTextCharFormat(cursor.charFormat())
    cursor.insertText(text, fmt)


class SpaceHighlighter(QSyntaxHighlighter):
    """Paints whitespace that violates RB 24.8.

    Parameters
    ----------
    document : PySide6.QtGui.QTextDocument
        Document to watch.
    linter : bluebook_app.nbsp.SpaceLinter
        Supplies the rules.

    Notes
    -----
    Formats are applied through :meth:`QSyntaxHighlighter.setFormat`, which
    writes to the block's *layout* formats. Those are invisible to
    ``QTextCursor.charFormat``, so the warning paint never reaches
    :func:`extract_runs` and cannot be written into the saved document as a
    ``w:highlight``.
    """

    #: Deliberately distinct from HIGHLIGHT_COLOR, which is pure yellow and
    #: denotes a real highlight in the document rather than a lint warning.
    COLORS = {
        "missing": QColor(255, 196, 0),
        "spurious": QColor(255, 120, 120),
        "remove": QColor(255, 243, 92),
        "split": QColor(255, 243, 92),
    }

    def __init__(self, document: QTextDocument, linter) -> None:
        super().__init__(document)
        self._linter = linter

    def highlightBlock(self, text: str) -> None:  # noqa: N802 - Qt naming
        """Mark offending whitespace in one paragraph.

        Parameters
        ----------
        text : str
            The paragraph's plain text.
        """
        for issue in self._linter.scan(text):
            fmt = QTextCharFormat()
            color = self.COLORS.get(issue.severity, self.COLORS["missing"])
            fmt.setBackground(color)
            fmt.setUnderlineStyle(
                QTextCharFormat.UnderlineStyle.WaveUnderline
            )
            fmt.setUnderlineColor(color.darker(160))
            fmt.setToolTip(f"{issue.citation} \u2014 {issue.message}")
            self.setFormat(issue.start, issue.length, fmt)