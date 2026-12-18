"""Load and render the citation rule set displayed beside each footnote.

Rule content is stored externally in ``rules.yaml`` rather than in this
module, so the guidance can be revised without touching application code.

YAML schema
-----------
The file is a mapping with these top-level keys::

    version: 1

    common:                     # optional; appended to every source type
      heading: "Applies to every source"
      bullets:
        - "Inline markup is permitted here."

    source_types:
      case:                     # key must appear in SOURCE_TYPES
        label: "Case"
        summary: "One-sentence orientation."
        rules:
          - cite: "BB R. 10"
            heading: "Full citation"
            body:
              - "A paragraph of rule text."
            bullets:
              - "A sub-point."
        examples:
          - citation: "{i}Brown v. Bd. of Educ.{/i}, 347 U.S. 483 (1954)."
            note: "Why this example is instructive."
            source: "BB R. 10.2.1"
        pitfalls:
          - "A recurring error to watch for."

Every field except ``label`` is optional. Keys absent from the file fall back
to a placeholder panel, so a partially populated rule set is still usable.

Inline markup
-------------
Text in ``summary``, ``body``, ``bullets``, ``citation``, ``note``, and
``pitfalls`` is HTML-escaped and then scanned for four paired tokens:

===========  ===============================================================
``{i}…{/i}``     italics
``{sc}…{/sc}``   small caps, rendered via ``font-variant`` so the literal
                 character case is preserved on screen
``{b}…{/b}``     bold
``{u}…{/u}``     underline
===========  ===============================================================

Raw HTML in the YAML is escaped and displayed literally; it is never
interpreted.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from html import escape
from pathlib import Path
from typing import Any, Optional

import yaml

logger = logging.getLogger(__name__)

#: Source types offered in the rules panel, as ``(key, label)`` pairs. The
#: first entry is the default for newly loaded footnotes. This list is static
#: because :mod:`~bluebook_app.app` imports it at module scope, before any
#: rule set has been read from disk.
SOURCE_TYPES: list[tuple[str, str]] = [
    ("unassigned", "\u2014 Select source type \u2014"),
    ("journal_article", "Journal / law review article"),
    ("book", "Book"),
    ("statute", "Statute"),
    ("case", "Case"),
    ("website", "Website"),
]

SOURCE_TYPE_KEYS = frozenset(key for key, _ in SOURCE_TYPES)

#: Inline markup tokens, mapped to the HTML emitted for each.
_MARKUP = {
    "{i}": "<i>",
    "{/i}": "</i>",
    "{b}": "<b>",
    "{/b}": "</b>",
    "{u}": "<u>",
    "{/u}": "</u>",
    "{sc}": "<span style=\"font-variant: small-caps;\">",
    "{/sc}": "</span>",
}

_TOKEN_PATTERN = re.compile(r"\{/?[A-Za-z]+\}")

_BASE_STYLE = (
    "font-family: -apple-system, 'Segoe UI', sans-serif; font-size: 10.5pt; "
    "line-height: 145%; color: #1a1a1a;"
)
_SERIF_STYLE = "font-family: 'Times New Roman', serif; font-size: 11pt;"


def render_inline(text: str) -> str:
    """Convert a markup-bearing string into safe HTML.

    Parameters
    ----------
    text : str
        Source text, optionally containing the four paired markup tokens.

    Returns
    -------
    str
        HTML-escaped text with recognized tokens replaced by tags. Tokens that
        are not recognized are left visible and logged, so a typo in the YAML
        surfaces rather than silently dropping content.
    """
    rendered = escape(str(text))
    for token, replacement in _MARKUP.items():
        rendered = rendered.replace(token, replacement)

    for stray in _TOKEN_PATTERN.findall(rendered):
        logger.warning("Unrecognized markup token %s in rule text.", stray)

    return rendered


@dataclass
class Rule:
    """One numbered rule, as presented in the panel.

    Parameters
    ----------
    cite : str
        Short citation to the governing provision, e.g. ``"BB R. 10.2.1"`` or
        ``"RB 1.16"``.
    heading : str
        Brief descriptive title.
    body : list of str
        Paragraphs of rule text.
    bullets : list of str
        Sub-points rendered as a list beneath the body.
    """

    cite: str = ""
    heading: str = ""
    body: list[str] = field(default_factory=list)
    bullets: list[str] = field(default_factory=list)

    @classmethod
    def from_mapping(cls, data: dict[str, Any]) -> "Rule":
        """Build a rule from its YAML mapping.

        Parameters
        ----------
        data : dict
            Mapping with any of the keys ``cite``, ``heading``, ``body``, and
            ``bullets``. Scalar values for the list fields are accepted and
            wrapped.

        Returns
        -------
        Rule
            The parsed rule.
        """
        return cls(
            cite=str(data.get("cite", "")),
            heading=str(data.get("heading", "")),
            body=_as_list(data.get("body")),
            bullets=_as_list(data.get("bullets")),
        )

    def html(self) -> str:
        """Render the rule as an HTML fragment.

        Returns
        -------
        str
            A headed block containing the body paragraphs and any bullets.
        """
        parts: list[str] = ['<div style="margin: 0 0 14px 0;">']

        label = " \u2014 ".join(p for p in (self.cite, self.heading) if p)
        if label:
            parts.append(
                '<div style="font-weight: 600; color: #003262; '
                f'margin-bottom: 3px;">{render_inline(label)}</div>'
            )

        for paragraph in self.body:
            parts.append(
                f'<p style="margin: 0 0 6px 0;">{render_inline(paragraph)}</p>'
            )

        if self.bullets:
            parts.append('<ul style="margin: 2px 0 6px 0; -qt-list-indent: 1;">')
            parts.extend(
                f'<li style="margin-bottom: 3px;">{render_inline(b)}</li>'
                for b in self.bullets
            )
            parts.append("</ul>")

        parts.append("</div>")
        return "".join(parts)


@dataclass
class Example:
    """A model citation illustrating correct form.

    Parameters
    ----------
    citation : str
        The citation itself, with inline markup for italics and small caps.
    note : str
        Optional explanation of what the example demonstrates.
    source : str
        Optional attribution, e.g. ``"BB R. 16.3"``.
    """

    citation: str = ""
    note: str = ""
    source: str = ""

    @classmethod
    def from_mapping(cls, data: dict[str, Any]) -> "Example":
        """Build an example from its YAML mapping.

        Parameters
        ----------
        data : dict
            Mapping with any of the keys ``citation``, ``note``, and
            ``source``.

        Returns
        -------
        Example
            The parsed example.
        """
        return cls(
            citation=str(data.get("citation", "")),
            note=str(data.get("note", "")),
            source=str(data.get("source", "")),
        )

    def html(self) -> str:
        """Render the example as an HTML fragment.

        Returns
        -------
        str
            The citation in a serif face on a tinted ground, followed by the
            note and attribution.
        """
        parts = [
            '<div style="margin: 0 0 10px 0; padding: 7px 9px; '
            'background-color: #f4f6f8; border-left: 3px solid #8c1515;">',
            f'<div style="{_SERIF_STYLE}">{render_inline(self.citation)}</div>',
        ]

        if self.note:
            parts.append(
                '<div style="font-size: 9.5pt; color: #555; margin-top: 5px;">'
                f"{render_inline(self.note)}</div>"
            )

        if self.source:
            parts.append(
                '<div style="font-size: 9pt; color: #888; margin-top: 3px;">'
                f"{escape(self.source)}</div>"
            )

        parts.append("</div>")
        return "".join(parts)


@dataclass
class SourceRules:
    """The complete guidance for one source type.

    Parameters
    ----------
    key : str
        Source-type key, matching an entry in :data:`SOURCE_TYPES`.
    label : str
        Display name.
    summary : str
        One-sentence orientation shown above the rules.
    rules : list of Rule
        Governing provisions, in reading order.
    examples : list of Example
        Model citations.
    pitfalls : list of str
        Recurring errors to watch for.
    """

    key: str
    label: str
    summary: str = ""
    rules: list[Rule] = field(default_factory=list)
    examples: list[Example] = field(default_factory=list)
    pitfalls: list[str] = field(default_factory=list)

    @classmethod
    def from_mapping(cls, key: str, data: dict[str, Any]) -> "SourceRules":
        """Build a source-type entry from its YAML mapping.

        Parameters
        ----------
        key : str
            Source-type key.
        data : dict
            Mapping with a ``label`` and any of ``summary``, ``rules``,
            ``examples``, and ``pitfalls``.

        Returns
        -------
        SourceRules
            The parsed entry.
        """
        return cls(
            key=key,
            label=str(data.get("label", key.replace("_", " ").title())),
            summary=str(data.get("summary", "")),
            rules=[Rule.from_mapping(r) for r in _as_mappings(data.get("rules"))],
            examples=[
                Example.from_mapping(e) for e in _as_mappings(data.get("examples"))
            ],
            pitfalls=_as_list(data.get("pitfalls")),
        )


@dataclass
class CommonNotes:
    """Guidance appended to every source type.

    Parameters
    ----------
    heading : str
        Section title.
    bullets : list of str
        Points applicable regardless of source type.
    """

    heading: str = ""
    bullets: list[str] = field(default_factory=list)

    @classmethod
    def from_mapping(cls, data: Optional[dict[str, Any]]) -> "CommonNotes":
        """Build the common-notes section from its YAML mapping.

        Parameters
        ----------
        data : dict or None
            Mapping with ``heading`` and ``bullets``, or None when the file
            omits the section.

        Returns
        -------
        CommonNotes
            The parsed section, empty when ``data`` is None.
        """
        if not data:
            return cls()
        return cls(
            heading=str(data.get("heading", "")),
            bullets=_as_list(data.get("bullets")),
        )

    def html(self) -> str:
        """Render the section as an HTML fragment.

        Returns
        -------
        str
            A ruled block, or the empty string when no bullets are present.
        """
        if not self.bullets:
            return ""
        parts = [
            '<div style="margin-top: 16px; padding-top: 10px; '
            'border-top: 1px solid #ddd;">'
        ]
        if self.heading:
            parts.append(
                '<div style="font-weight: 600; color: #555; font-size: 9.5pt; '
                'text-transform: uppercase; letter-spacing: 0.5px; '
                f'margin-bottom: 5px;">{render_inline(self.heading)}</div>'
            )
        parts.append(
            '<ul style="margin: 0; -qt-list-indent: 1; font-size: 9.5pt; '
            'color: #555;">'
        )
        parts.extend(
            f'<li style="margin-bottom: 3px;">{render_inline(b)}</li>'
            for b in self.bullets
        )
        parts.append("</ul></div>")
        return "".join(parts)


def _as_list(value: Any) -> list[str]:
    """Coerce a YAML scalar or sequence into a list of strings.

    Parameters
    ----------
    value : Any
        Scalar, sequence, or None.

    Returns
    -------
    list of str
        Empty for None, single-element for a scalar, converted otherwise.
    """
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, (list, tuple)):
        return [str(v) for v in value]
    return [str(value)]


def _as_mappings(value: Any) -> list[dict[str, Any]]:
    """Coerce a YAML value into a list of mappings.

    Parameters
    ----------
    value : Any
        Sequence of mappings, a single mapping, or None.

    Returns
    -------
    list of dict
        Mappings only; non-mapping entries are discarded with a warning.
    """
    if value is None:
        return []
    if isinstance(value, dict):
        return [value]
    if not isinstance(value, (list, tuple)):
        logger.warning("Expected a sequence of mappings, got %r.", type(value))
        return []

    out: list[dict[str, Any]] = []
    for item in value:
        if isinstance(item, dict):
            out.append(item)
        else:
            logger.warning("Skipping non-mapping rule entry: %r", item)
    return out


class RuleSet:
    """A loaded collection of per-source-type citation guidance.

    Parameters
    ----------
    sources : dict of str to SourceRules
        Guidance keyed by source type.
    common : CommonNotes, optional
        Notes appended to every rendered panel.
    """

    def __init__(
        self,
        sources: dict[str, SourceRules],
        common: Optional[CommonNotes] = None,
    ) -> None:
        self._sources = sources
        self._common = common or CommonNotes()
        self._cache: dict[str, str] = {}

    @classmethod
    def load(cls, path: str | Path) -> "RuleSet":
        """Read a rule set from a YAML file.

        Parameters
        ----------
        path : str or pathlib.Path
            Path to ``rules.yaml``.

        Returns
        -------
        RuleSet
            The parsed rule set.

        Raises
        ------
        FileNotFoundError
            If the file does not exist.
        ValueError
            If the file is not a mapping or lacks a ``source_types`` section.
        yaml.YAMLError
            If the file is not well-formed YAML.
        """
        path = Path(path)
        if not path.is_file():
            raise FileNotFoundError(f"Rule set not found: {path}")

        with path.open(encoding="utf-8") as handle:
            data = yaml.safe_load(handle)

        if not isinstance(data, dict):
            raise ValueError(f"{path} must contain a YAML mapping at the top level.")

        raw_sources = data.get("source_types")
        if not isinstance(raw_sources, dict):
            raise ValueError(f"{path} must contain a 'source_types' mapping.")

        sources: dict[str, SourceRules] = {}
        for key, entry in raw_sources.items():
            if key not in SOURCE_TYPE_KEYS:
                logger.warning(
                    "Rule set defines unknown source type %r; it will not be "
                    "reachable from the panel.", key
                )
            if not isinstance(entry, dict):
                logger.warning("Skipping malformed entry for %r.", key)
                continue
            sources[str(key)] = SourceRules.from_mapping(str(key), entry)

        for key, label in SOURCE_TYPES:
            if key != "unassigned" and key not in sources:
                logger.warning("Rule set has no entry for %r (%s).", key, label)

        return cls(sources, CommonNotes.from_mapping(data.get("common")))

    def keys(self) -> list[str]:
        """List the source types defined in the rule set.

        Returns
        -------
        list of str
            Keys present in the loaded file.
        """
        return list(self._sources)

    def get(self, key: str) -> Optional[SourceRules]:
        """Retrieve the guidance for one source type.

        Parameters
        ----------
        key : str
            Source-type key.

        Returns
        -------
        SourceRules or None
            The entry, or None when the file defines none.
        """
        return self._sources.get(key)

    def html(self, key: str) -> str:
        """Render the panel contents for one source type.

        Parameters
        ----------
        key : str
            Source-type key. ``"unassigned"`` yields a short instruction.

        Returns
        -------
        str
            A complete HTML document suitable for ``QTextBrowser.setHtml``.
            Results are memoized, since the panel is re-rendered on every
            footnote selection.
        """
        if key in self._cache:
            return self._cache[key]

        if key == "unassigned":
            rendered = self._document(
                '<p style="color: #666;">Choose a source type above to see the '
                "governing rules and model citations.</p>"
                + self._common.html()
            )
            self._cache[key] = rendered
            return rendered

        source = self._sources.get(key)
        if source is None:
            label = dict(SOURCE_TYPES).get(key, key)
            rendered = self._document(
                f'<p style="color: #a00;">No guidance is defined for '
                f"<b>{escape(str(label))}</b>. Add a <code>{escape(key)}</code> "
                "entry under <code>source_types</code> in <code>rules.yaml</code>.</p>"
            )
            self._cache[key] = rendered
            return rendered

        parts: list[str] = [
            f'<div style="font-size: 13pt; font-weight: 600; color: #8c1515; '
            f'margin-bottom: 4px;">{escape(source.label)}</div>'
        ]

        if source.summary:
            parts.append(
                '<p style="color: #555; margin: 0 0 14px 0;">'
                f"{render_inline(source.summary)}</p>"
            )

        if source.rules:
            parts.append(self._section_heading("Governing rules"))
            parts.extend(rule.html() for rule in source.rules)

        if source.examples:
            parts.append(self._section_heading("Model citations"))
            parts.extend(example.html() for example in source.examples)

        if source.pitfalls:
            parts.append(self._section_heading("Common errors"))
            parts.append('<ul style="margin: 0 0 12px 0; -qt-list-indent: 1;">')
            parts.extend(
                f'<li style="margin-bottom: 4px;">{render_inline(p)}</li>'
                for p in source.pitfalls
            )
            parts.append("</ul>")

        parts.append(self._common.html())

        rendered = self._document("".join(parts))
        self._cache[key] = rendered
        return rendered

    @staticmethod
    def _section_heading(text: str) -> str:
        """Format a section heading.

        Parameters
        ----------
        text : str
            Heading text.

        Returns
        -------
        str
            An HTML fragment.
        """
        return (
            '<div style="font-weight: 600; font-size: 9.5pt; color: #555; '
            'text-transform: uppercase; letter-spacing: 0.5px; '
            f'margin: 14px 0 6px 0;">{escape(text)}</div>'
        )

    @staticmethod
    def _document(body: str) -> str:
        """Wrap a fragment in a styled container.

        Parameters
        ----------
        body : str
            HTML fragment.

        Returns
        -------
        str
            A complete document with the panel's base typography applied.
        """
        return f'<div style="{_BASE_STYLE}">{body}</div>'