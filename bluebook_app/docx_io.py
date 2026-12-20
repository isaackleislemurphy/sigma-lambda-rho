"""Read and write footnote content directly in the OOXML container.

``python-docx`` exposes no footnote API, so this module operates on
``word/footnotes.xml`` and ``word/document.xml`` inside the .docx zip.
"""

from __future__ import annotations

import copy
import shutil
import zipfile
from pathlib import Path
from typing import Optional

from lxml import etree

from .model import Footnote, Run, normalize, PARAGRAPH_BREAK

W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
XML = "http://www.w3.org/XML/1998/namespace"

FOOTNOTES_PART = "word/footnotes.xml"
DOCUMENT_PART = "word/document.xml"

#: Child-element order required by the ``CT_RPr`` schema. Word tolerates minor
#: deviations but Open XML validators do not, so new toggles are inserted at
#: the correct index rather than appended.
RPR_ORDER = [
    "rStyle", "rFonts", "b", "bCs", "i", "iCs", "caps", "smallCaps", "strike",
    "dstrike", "outline", "shadow", "emboss", "imprint", "noProof",
    "snapToGrid", "vanish", "webHidden", "color", "spacing", "w", "kern",
    "position", "sz", "szCs", "highlight", "u", "effect", "bdr", "shd",
    "fitText", "vertAlign", "rtl", "cs", "em", "lang", "eastAsianLayout",
    "specVanish", "oMath",
]

_FALSEY = {"0", "false", "off"}


def q(tag: str) -> str:
    """Qualify a tag name with the WordprocessingML namespace.

    Parameters
    ----------
    tag : str
        Local element or attribute name, e.g. ``"smallCaps"``.

    Returns
    -------
    str
        Clark-notation qualified name.
    """
    return f"{{{W}}}{tag}"


class FormatVault:
    """Stores original ``w:rPr`` elements so unmanaged properties survive.

    The editor understands seven character toggles. Everything else -- run
    fonts, point sizes, colors, character styles, language tags -- is opaque.
    Rather than discard it, each distinct ``w:rPr`` is deep-copied here and
    referenced by index from the corresponding :class:`Run`.
    """

    def __init__(self) -> None:
        self._templates: list[etree._Element] = []

    def store(self, rpr: Optional[etree._Element]) -> Optional[int]:
        """Deep-copy a run-properties element into the vault.

        Parameters
        ----------
        rpr : lxml.etree._Element or None
            The ``w:rPr`` element to preserve.

        Returns
        -------
        int or None
            Index of the stored template, or None if ``rpr`` was None.
        """
        if rpr is None:
            return None
        self._templates.append(copy.deepcopy(rpr))
        return len(self._templates) - 1

    def fetch(self, rpr_id: Optional[int]) -> etree._Element:
        """Retrieve a fresh copy of a stored template.

        Parameters
        ----------
        rpr_id : int or None
            Vault index, or None to obtain an empty ``w:rPr``.

        Returns
        -------
        lxml.etree._Element
            A deep copy, safe to mutate.
        """
        if rpr_id is None or not (0 <= rpr_id < len(self._templates)):
            return etree.Element(q("rPr"))
        return copy.deepcopy(self._templates[rpr_id])


def _is_on(rpr: Optional[etree._Element], tag: str) -> bool:
    """Evaluate an OOXML toggle property.

    A bare ``<w:i/>`` means on; ``<w:i w:val="0"/>`` means explicitly off.

    Parameters
    ----------
    rpr : lxml.etree._Element or None
        Run-properties element.
    tag : str
        Local name of the toggle, e.g. ``"b"``.

    Returns
    -------
    bool
        True when the toggle is active.
    """
    if rpr is None:
        return False
    el = rpr.find(q(tag))
    if el is None:
        return False
    return (el.get(q("val")) or "true").lower() not in _FALSEY


def _underline_on(rpr: Optional[etree._Element]) -> bool:
    """Report whether a run is underlined.

    ``w:u`` is value-based rather than a toggle; ``w:val="none"`` disables it.

    Parameters
    ----------
    rpr : lxml.etree._Element or None
        Run-properties element.

    Returns
    -------
    bool
        True when an underline style other than ``none`` is set.
    """
    if rpr is None:
        return False
    el = rpr.find(q("u"))
    return el is not None and (el.get(q("val")) or "single").lower() != "none"


def _highlight_on(rpr: Optional[etree._Element]) -> bool:
    """Report whether a run carries a highlight other than ``none``.

    Parameters
    ----------
    rpr : lxml.etree._Element or None
        Run-properties element.

    Returns
    -------
    bool
        True when ``w:highlight`` is present and active.
    """
    if rpr is None:
        return False
    el = rpr.find(q("highlight"))
    return el is not None and (el.get(q("val")) or "none").lower() != "none"


def _vert_align(rpr: Optional[etree._Element]) -> Optional[str]:
    """Extract the vertical alignment of a run.

    Parameters
    ----------
    rpr : lxml.etree._Element or None
        Run-properties element.

    Returns
    -------
    {'superscript', 'subscript'} or None
        The alignment, or None for baseline text.
    """
    if rpr is None:
        return None
    el = rpr.find(q("vertAlign"))
    if el is None:
        return None
    val = (el.get(q("val")) or "baseline").lower()
    return val if val in ("superscript", "subscript") else None


def _run_text(run_el: etree._Element) -> str:
    """Flatten the text-bearing children of a ``w:r`` element.

    Parameters
    ----------
    run_el : lxml.etree._Element
        A ``w:r`` element.

    Returns
    -------
    str
        Concatenated text. Tabs become ``\\t``, breaks become ``\\n``, and
        non-breaking hyphens become U+2011. Field instruction text and
        deleted text are excluded by the caller.
    """
    parts: list[str] = []
    for child in run_el:
        tag = etree.QName(child).localname
        if tag == "t":
            parts.append(child.text or "")
        elif tag == "tab":
            parts.append("\t")
        elif tag in ("br", "cr"):
            parts.append("\n")
        elif tag == "noBreakHyphen":
            parts.append("\u2011")
    return "".join(parts)


def _has_ancestor(el: etree._Element, localname: str, stop: etree._Element) -> bool:
    """Test for an ancestor element with the given local name.

    Parameters
    ----------
    el : lxml.etree._Element
        Starting element.
    localname : str
        Local name to search for, e.g. ``"del"``.
    stop : lxml.etree._Element
        Ancestor at which to halt the walk.

    Returns
    -------
    bool
        True when a matching ancestor is found below ``stop``.
    """
    node = el.getparent()
    while node is not None and node is not stop:
        if etree.QName(node).localname == localname:
            return True
        node = node.getparent()
    return False


def _make_run(
    text: str, rpr: Optional[etree._Element], rpr_id: Optional[int] = None
) -> Run:
    """Build a :class:`Run` from literal text and an optional ``w:rPr`` element.

    Parameters
    ----------
    text : str
        Literal text of the run.
    rpr : lxml.etree._Element or None
        Run-properties element governing formatting.
    rpr_id : int or None, optional
        Vault index for runs that will be written back to the container.

    Returns
    -------
    Run
        Constructed run carrying all managed character toggles.
    """
    return Run(
        text=text,
        bold=_is_on(rpr, "b"),
        italic=_is_on(rpr, "i"),
        small_caps=_is_on(rpr, "smallCaps"),
        all_caps=_is_on(rpr, "caps"),
        underline=_underline_on(rpr),
        strike=_is_on(rpr, "strike"),
        highlight=_highlight_on(rpr),
        vert_align=_vert_align(rpr),
        rpr_id=rpr_id,
    )


def _trim_leading_whitespace(runs: list[Run]) -> list[Run]:
    """Drop leading spaces or blank paragraph breaks after the prior footnote.

    Parameters
    ----------
    runs : list of Run
        Normalized run sequence.

    Returns
    -------
    list of Run
        Run sequence with leading whitespace and empty breaks removed.
    """
    out = list(runs)
    while out:
        if out[0].text == PARAGRAPH_BREAK:
            out.pop(0)
            continue
        stripped = out[0].text.lstrip()
        if not stripped:
            out.pop(0)
            continue
        if stripped != out[0].text:
            out[0] = copy.copy(out[0])
            out[0].text = stripped
        break
    return out


def _extract_body_contexts(
    document_xml: bytes, footnote_numbers: dict[str, int]
) -> dict[str, list[Run]]:
    """Extract above-the-line text after footnote X-1 through footnote X.

    Parameters
    ----------
    document_xml : bytes
        Raw contents of ``word/document.xml``.
    footnote_numbers : dict of str to int
        Mapping of footnote ``w:id`` to 1-based display number.

    Returns
    -------
    dict of str to list of Run
        Formatted body text preceding each footnote reference, ending with its
        superscript call number.
    """
    root = etree.fromstring(document_xml)
    body = root.find(q("body"))
    if body is None:
        return {}

    contexts: dict[str, list[Run]] = {}
    buffer: list[Run] = []

    for p_el in body.iter(q("p")):
        for r_el in p_el.iter(q("r")):
            if _has_ancestor(r_el, "p", p_el):
                continue
            if _has_ancestor(r_el, "del", p_el):
                continue

            rpr = r_el.find(q("rPr"))
            chunk: list[str] = []

            for child in r_el:
                tag = etree.QName(child).localname
                if tag == "t":
                    chunk.append(child.text or "")
                elif tag == "tab":
                    chunk.append("\t")
                elif tag in ("br", "cr"):
                    chunk.append("\n")
                elif tag == "noBreakHyphen":
                    chunk.append("\u2011")
                elif tag == "footnoteReference":
                    if chunk:
                        buffer.append(_make_run("".join(chunk), rpr))
                        chunk.clear()
                    fid = child.get(q("id"))
                    if fid in footnote_numbers and fid not in contexts:
                        buffer.append(
                            Run(
                                text=str(footnote_numbers[fid]),
                                vert_align="superscript",
                            )
                        )
                        contexts[fid] = _trim_leading_whitespace(
                            normalize(buffer)
                        )
                        buffer = []

            if chunk:
                buffer.append(_make_run("".join(chunk), rpr))

        if buffer and buffer[-1].text != PARAGRAPH_BREAK:
            buffer.append(Run(text=PARAGRAPH_BREAK))

    return contexts


def _extract_paragraph(p_el: etree._Element, vault: FormatVault) -> list[Run]:
    """Convert one ``w:p`` inside a footnote into runs.

    Parameters
    ----------
    p_el : lxml.etree._Element
        The paragraph element.
    vault : FormatVault
        Receives the original run-properties elements.

    Returns
    -------
    list of Run
        Runs in document order. The automatic reference mark and any
        tracked-deletion text are omitted.
    """
    runs: list[Run] = []
    for r_el in p_el.iter(q("r")):
        if _has_ancestor(r_el, "del", p_el):
            continue
        if r_el.find(q("footnoteRef")) is not None:
            continue
        text = _run_text(r_el)
        if not text:
            continue
        rpr = r_el.find(q("rPr"))
        runs.append(_make_run(text, rpr, vault.store(rpr)))
    return runs


def _reference_order(document_xml: bytes) -> list[str]:
    """Recover footnote ids in the order their marks appear in the body.

    Parameters
    ----------
    document_xml : bytes
        Raw contents of ``word/document.xml``.

    Returns
    -------
    list of str
        Footnote ids, deduplicated, in document order.
    """
    root = etree.fromstring(document_xml)
    seen: list[str] = []
    for ref in root.iter(q("footnoteReference")):
        fid = ref.get(q("id"))
        if fid is not None and fid not in seen:
            seen.append(fid)
    return seen


def read_footnotes(path: str | Path) -> tuple[list[Footnote], FormatVault]:
    """Extract all footnotes from a .docx file.

    Parameters
    ----------
    path : str or pathlib.Path
        Path to the source document.

    Returns
    -------
    footnotes : list of Footnote
        Footnotes in document reference order, numbered from one.
    vault : FormatVault
        Preserved run-properties templates for the same document.

    Raises
    ------
    ValueError
        If the container holds no footnotes part.
    """
    with zipfile.ZipFile(path) as z:
        names = set(z.namelist())
        if FOOTNOTES_PART not in names:
            raise ValueError("This document contains no footnotes part.")
        footnotes_xml = z.read(FOOTNOTES_PART)
        document_xml = z.read(DOCUMENT_PART)

    vault = FormatVault()
    root = etree.fromstring(footnotes_xml)

    by_id: dict[str, etree._Element] = {}
    for fn in root.findall(q("footnote")):
        # Separator, continuationSeparator, and continuationNotice entries are
        # structural furniture, not content.
        if fn.get(q("type")):
            continue
        fid = fn.get(q("id"))
        if fid is not None and int(fid) >= 0:
            by_id[fid] = fn

    ordered_ids = [fid for fid in _reference_order(document_xml) if fid in by_id]
    # Footnotes referenced only from headers, footers, or text boxes will not
    # appear in document.xml; append them so nothing is silently dropped.
    ordered_ids += [fid for fid in by_id if fid not in ordered_ids]

    footnote_numbers = {fid: n for n, fid in enumerate(ordered_ids, start=1)}
    contexts = _extract_body_contexts(document_xml, footnote_numbers)

    footnotes: list[Footnote] = []
    for n, fid in enumerate(ordered_ids, start=1):
        el = by_id[fid]
        runs: list[Run] = []
        for i, p_el in enumerate(el.findall(q("p"))):
            if i:
                runs.append(Run(text=PARAGRAPH_BREAK))
            runs.extend(_extract_paragraph(p_el, vault))
        footnotes.append(
            Footnote(
                doc_id=fid,
                number=n,
                runs=normalize(runs),
                context_runs=contexts.get(fid, []),
            )
        )

    return footnotes, vault


def _set_toggle(rpr: etree._Element, tag: str, on: bool, val: Optional[str] = None) -> None:
    """Set or clear a run property, respecting schema child order.

    Parameters
    ----------
    rpr : lxml.etree._Element
        Run-properties element to mutate in place.
    tag : str
        Local name of the property.
    on : bool
        Whether the property should be present.
    val : str, optional
        Value for the ``w:val`` attribute. Omitted for bare toggles.
    """
    for existing in rpr.findall(q(tag)):
        rpr.remove(existing)
    if not on:
        return

    el = etree.Element(q(tag))
    if val is not None:
        el.set(q("val"), val)

    rank = RPR_ORDER.index(tag) if tag in RPR_ORDER else len(RPR_ORDER)
    for i, child in enumerate(rpr):
        name = etree.QName(child).localname
        child_rank = RPR_ORDER.index(name) if name in RPR_ORDER else len(RPR_ORDER)
        if child_rank > rank:
            rpr.insert(i, el)
            return
    rpr.append(el)


def _build_run(run: Run, vault: FormatVault) -> etree._Element:
    """Serialize a :class:`Run` back into a ``w:r`` element.

    Parameters
    ----------
    run : Run
        The run to serialize.
    vault : FormatVault
        Supplies the original ``w:rPr`` template.

    Returns
    -------
    lxml.etree._Element
        A fully formed ``w:r`` element.
    """
    r_el = etree.Element(q("r"))
    rpr = vault.fetch(run.rpr_id)

    _set_toggle(rpr, "b", run.bold)
    _set_toggle(rpr, "i", run.italic)
    _set_toggle(rpr, "smallCaps", run.small_caps)
    _set_toggle(rpr, "caps", run.all_caps)
    _set_toggle(rpr, "strike", run.strike)
    _set_toggle(rpr, "u", run.underline, val="single" if run.underline else None)
    _set_toggle(rpr, "highlight", run.highlight, val="yellow" if run.highlight else None)
    _set_toggle(rpr, "vertAlign", run.vert_align is not None, val=run.vert_align)

    if len(rpr):
        r_el.append(rpr)

    # Tabs and breaks must be emitted as discrete elements, not literal text.
    buffer = ""
    for ch in run.text:
        if ch in ("\t", "\n"):
            if buffer:
                t = etree.SubElement(r_el, q("t"))
                t.set(f"{{{XML}}}space", "preserve")
                t.text = buffer
                buffer = ""
            etree.SubElement(r_el, q("tab") if ch == "\t" else q("br"))
        else:
            buffer += ch
    if buffer:
        t = etree.SubElement(r_el, q("t"))
        t.set(f"{{{XML}}}space", "preserve")
        t.text = buffer

    return r_el


def _rewrite_footnote(
    fn_el: etree._Element, runs: list[Run], vault: FormatVault
) -> None:
    """Replace a footnote's paragraphs with newly serialized content.

    The first paragraph's ``w:pPr`` and the automatic reference-mark run are
    carried over verbatim so note styling and numbering remain intact.

    Parameters
    ----------
    fn_el : lxml.etree._Element
        The ``w:footnote`` element to rewrite in place.
    runs : list of Run
        Edited content.
    vault : FormatVault
        Supplies run-properties templates.
    """
    paragraphs = fn_el.findall(q("p"))
    ppr_template = None
    ref_run = None
    if paragraphs:
        found_ppr = paragraphs[0].find(q("pPr"))
        if found_ppr is not None:
            ppr_template = copy.deepcopy(found_ppr)
        for r_el in paragraphs[0].iter(q("r")):
            if r_el.find(q("footnoteRef")) is not None:
                ref_run = copy.deepcopy(r_el)
                break

    for child in list(fn_el):
        fn_el.remove(child)

    groups: list[list[Run]] = [[]]
    for run in runs:
        if run.text == PARAGRAPH_BREAK:
            groups.append([])
        else:
            groups[-1].append(run)

    for i, group in enumerate(groups):
        p_el = etree.SubElement(fn_el, q("p"))
        if ppr_template is not None:
            p_el.append(copy.deepcopy(ppr_template))
        if i == 0 and ref_run is not None:
            p_el.append(ref_run)
        for run in group:
            p_el.append(_build_run(run, vault))


def write_footnotes(
    source: str | Path,
    destination: str | Path,
    footnotes: list[Footnote],
    vault: FormatVault,
) -> None:
    """Write edited footnotes into a copy of the source document.

    Every part of the original container is copied byte-for-byte except
    ``word/footnotes.xml``, so body text, styles, images, and metadata are
    untouched.

    Parameters
    ----------
    source : str or pathlib.Path
        Path to the original .docx.
    destination : str or pathlib.Path
        Path to write. Overwritten if it exists.
    footnotes : list of Footnote
        Edited footnotes, keyed back by ``doc_id``.
    vault : FormatVault
        The vault returned alongside these footnotes by :func:`read_footnotes`.
    """
    source, destination = Path(source), Path(destination)
    if source.resolve() == destination.resolve():
        shutil.copy2(source, source.with_suffix(".bak.docx"))

    with zipfile.ZipFile(source) as z:
        infos = z.infolist()
        payload = {info.filename: z.read(info.filename) for info in infos}

    root = etree.fromstring(payload[FOOTNOTES_PART])
    index = {fn.get(q("id")): fn for fn in root.findall(q("footnote"))}
    for footnote in footnotes:
        el = index.get(footnote.doc_id)
        if el is not None:
            _rewrite_footnote(el, footnote.runs, vault)

    payload[FOOTNOTES_PART] = etree.tostring(
        root, xml_declaration=True, encoding="UTF-8", standalone=True
    )

    with zipfile.ZipFile(destination, "w", zipfile.ZIP_DEFLATED) as out:
        for info in infos:
            out.writestr(info, payload[info.filename])
