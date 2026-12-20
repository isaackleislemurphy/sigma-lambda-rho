"""Data model for footnote content extracted from a .docx container."""

from __future__ import annotations

from dataclasses import dataclass, field, asdict
from typing import Optional

PARAGRAPH_BREAK = "\n"

#: Character-level properties the application manages explicitly. Every other
#: run property (fonts, sizes, colors, character styles) is preserved opaquely
#: through :class:`~bluebook_app.docx_io.FormatVault`.
MANAGED_TOGGLES = (
    "bold",
    "italic",
    "small_caps",
    "all_caps",
    "underline",
    "strike",
    "highlight",
)


@dataclass
class Run:
    """A contiguous span of footnote text sharing one character format.

    Parameters
    ----------
    text : str
        The literal text of the run. The sentinel value ``"\\n"`` denotes a
        paragraph break and carries no formatting.
    bold, italic, small_caps, all_caps, underline, strike, highlight : bool
        Managed character toggles, mapped to ``w:b``, ``w:i``, ``w:smallCaps``,
        ``w:caps``, ``w:u``, ``w:strike``, and ``w:highlight`` respectively.
    vert_align : {None, 'superscript', 'subscript'}
        Vertical alignment, mapped to ``w:vertAlign``.
    rpr_id : int, optional
        Index into the document's :class:`FormatVault`, identifying the
        original ``w:rPr`` element this run was extracted from. ``None`` for
        text typed fresh into the editor with no inherited format.
    """

    text: str
    bold: bool = False
    italic: bool = False
    small_caps: bool = False
    all_caps: bool = False
    underline: bool = False
    strike: bool = False
    highlight: bool = False
    vert_align: Optional[str] = None
    rpr_id: Optional[int] = None

    def same_format_as(self, other: "Run") -> bool:
        """Report whether two runs carry identical character formatting.

        Parameters
        ----------
        other : Run
            The run to compare against.

        Returns
        -------
        bool
            True when every formatting attribute matches, ignoring ``text``.
        """
        a, b = asdict(self), asdict(other)
        a.pop("text")
        b.pop("text")
        return a == b


@dataclass
class Footnote:
    """A single footnote, in document reference order.

    Parameters
    ----------
    doc_id : str
        The ``w:id`` attribute of the underlying ``w:footnote`` element. This
        is the stable key used to write edits back into the container.
    number : int
        One-based position in document reference order. Display only.
    runs : list of Run
        The footnote's formatted content, excluding the automatic reference
        mark.
    source_type : str
        Key into the loaded rule set, e.g. ``"case"``. Defaults to
        ``"unassigned"``.
    reviewed : bool
        User-set flag for tracking progress through the article.
    note : str 
        The user-inputted note corresponding to the footnote.
    """

    doc_id: str
    number: int
    runs: list[Run] = field(default_factory=list)
    context_runs: list[Run] = field(default_factory=list)
    source_type: str = "unassigned"
    reviewed: bool = False
    note: str = ""


    def plain_text(self) -> str:
        """Return the footnote's text with all formatting discarded.

        Returns
        -------
        str
            Concatenated run text, suitable for list previews and searching.
        """
        return "".join(r.text for r in self.runs)


def normalize(runs: list[Run]) -> list[Run]:
    """Merge adjacent runs with identical formatting and drop empty runs.

    Word fragments runs aggressively, often splitting a single word across
    several ``w:r`` elements after spell-check or revision tracking. Merging
    keeps the editor and the saved XML tidy.

    Parameters
    ----------
    runs : list of Run
        Raw run sequence.

    Returns
    -------
    list of Run
        Coalesced run sequence.
    """
    out: list[Run] = []
    for run in runs:
        if not run.text:
            continue
        if run.text == PARAGRAPH_BREAK:
            out.append(run)
            continue
        if out and out[-1].text != PARAGRAPH_BREAK and out[-1].same_format_as(run):
            out[-1].text += run.text
        else:
            out.append(run)
    return out