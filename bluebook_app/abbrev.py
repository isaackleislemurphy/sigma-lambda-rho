"""Suggest Bluebook abbreviations for a span of selected text.

Table content lives in ``abbreviations.yaml`` rather than in this module, so
entries can be corrected and extended without touching code. The engine
returns both a proposed string and a list of :class:`Trigger` records
explaining every change, which the application logs to its console.

Replacements are returned as *pieces* -- ``(text, source_offset)`` pairs --
so the caller can sample the character format at each piece's point of origin
and preserve small caps, italics, and unmanaged run properties across the
substitution.

:meth:`Abbreviator.analyze` accepts three optional restrictions used by the
case-name pipeline in :mod:`~bluebook_app.caseabbrev`, which must apply a
subset of one table rather than the whole of several.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

import yaml

logger = logging.getLogger(__name__)

#: Tables consulted for each source type, in priority order. The first table
#: to define a phrase wins.
DEFAULT_TABLE_SETS: dict[str, list[str]] = {
    "journal_article": ["T13", "T10", "T6"],
    "book": ["T6", "T10"],
    "case": ["T6", "T10"],
    "statute": ["T6", "T10"],
    "website": ["T13", "T10", "T6"],
    "unassigned": ["T13", "T10", "T6"],
}

TABLE_LABELS: dict[str, str] = {
    "T6": "T6 (case names)",
    "T10": "T10 (geographic terms)",
    "T13": "T13 (periodicals)",
}

NONBREAKING_SPACE = "\u00a0"

#: Word tokens admit any Unicode letter, so accented names lex as single
#: words. Without this, "São" splits into three tokens and the lookahead
#: window measured in word tokens diverges from the word counts used to size
#: it in :meth:`Abbreviator._merge`. Punctuation is tokenized one character
#: at a time; :meth:`Abbreviator._group` recoalesces it.
_TOKEN = re.compile(
    r"(?P<word>[^\W\d_](?:[^\W\d_]|['\u2019])*)"
    r"|(?P<space>\s+)"
    r"|(?P<other>\S)"
)

#: Adjacent single capitals, per BB R. 6.1(a). Applied repeatedly so chains
#: such as ``N. Y. U.`` collapse fully.
_SINGLE_CAPS = re.compile(r"\b([A-Z])\.[ \u00a0]+([A-Z])\.(?![A-Za-z])")


@dataclass
class Token:
    """One lexical unit of the selection.

    Parameters
    ----------
    kind : {'word', 'space', 'other'}
        Token class.
    text : str
        Literal text.
    start : int
        Offset of the token's first character within the selection.
    """

    kind: str
    text: str
    start: int


@dataclass
class Trigger:
    """A single change proposed by the engine.

    Parameters
    ----------
    kind : {'abbreviation', 'omission', 'spacing'}
        What sort of change was made.
    original : str
        The text as it stood.
    replacement : str
        The text as proposed. Empty for omissions.
    table : str
        Table key that supplied the rule, or a citation such as
        ``"BB R. 6.1(a)"`` for rules not drawn from a table.
    """

    kind: str
    original: str
    replacement: str
    table: str

    def describe(self) -> str:
        """Render the trigger as a one-line console message.

        Returns
        -------
        str
            Human-readable summary.
        """
        if self.kind == "omission":
            return f"{self.table}: omit \u201c{self.original}\u201d"
        if self.kind == "spacing":
            return (
                f"{self.table}: close up \u201c{self.original}\u201d "
                f"\u2192 \u201c{self.replacement}\u201d"
            )
        return (
            f"{self.table}: \u201c{self.original}\u201d "
            f"\u2192 \u201c{self.replacement}\u201d"
        )


@dataclass
class Proposal:
    """The engine's output for one selection.

    Parameters
    ----------
    original : str
        Input text, unchanged.
    text : str
        Proposed text.
    pieces : list of tuple of (str, int)
        Proposed text split into spans, each paired with the offset in
        ``original`` from which it derives. Used to sample character formats.
    triggers : list of Trigger
        Every change, in order of application.
    """

    original: str
    text: str
    pieces: list[tuple[str, int]] = field(default_factory=list)
    triggers: list[Trigger] = field(default_factory=list)

    @property
    def changed(self) -> bool:
        """Report whether the proposal differs from the input.

        Returns
        -------
        bool
            True when a substitution would alter the text.
        """
        return self.text != self.original


@dataclass
class Table:
    """One abbreviation table.

    Parameters
    ----------
    key : str
        Short identifier, e.g. ``"T13"``.
    label : str
        Display name for console messages.
    entries : dict of str to str
        Lowercased phrase mapped to its abbreviation.
    omit : set of str
        Lowercased words dropped entirely when this table is active.
    """

    key: str
    label: str
    entries: dict[str, str] = field(default_factory=dict)
    omit: set[str] = field(default_factory=set)

    @classmethod
    def from_mapping(cls, key: str, data: dict[str, Any]) -> "Table":
        """Build a table from its YAML mapping.

        Parameters
        ----------
        key : str
            Table identifier.
        data : dict
            Mapping with ``label``, ``entries``, and ``omit``.

        Returns
        -------
        Table
            The parsed table, with all keys lowercased and whitespace in
            multi-word keys normalized.
        """
        raw = data.get("entries") or {}
        entries = {
            " ".join(str(k).lower().split()): str(v) for k, v in raw.items()
        }
        omit = {str(w).lower() for w in (data.get("omit") or [])}
        return cls(
            key=key,
            label=str(data.get("label", TABLE_LABELS.get(key, key))),
            entries=entries,
            omit=omit,
        )


def tokenize(text: str) -> list[Token]:
    """Split text into word, whitespace, and punctuation tokens.

    Parameters
    ----------
    text : str
        Selection text.

    Returns
    -------
    list of Token
        Tokens in order, each carrying its offset within ``text``.
    """
    tokens: list[Token] = []
    for match in _TOKEN.finditer(text):
        kind = match.lastgroup or "other"
        tokens.append(Token(kind=kind, text=match.group(), start=match.start()))
    return tokens


class Abbreviator:
    """Applies abbreviation tables to a span of text.

    Parameters
    ----------
    tables : dict of str to Table
        Loaded tables, keyed by identifier.
    tighten : bool, optional
        Close up adjacent single capitals per BB R. 6.1(a).
    nonbreaking : bool, optional
        Emit U+00A0 rather than U+0020 inside multi-part abbreviations.
    """

    def __init__(
        self,
        tables: dict[str, Table],
        tighten: bool = True,
        nonbreaking: bool = False,
    ) -> None:
        self._tables = tables
        self._tighten = tighten
        self._nonbreaking = nonbreaking

    @classmethod
    def load(cls, path: str | Path) -> "Abbreviator":
        """Read tables from a YAML file.

        Parameters
        ----------
        path : str or pathlib.Path
            Path to ``abbreviations.yaml``.

        Returns
        -------
        Abbreviator
            The configured engine.

        Raises
        ------
        FileNotFoundError
            If the file does not exist.
        ValueError
            If the file lacks a ``tables`` mapping.
        """
        path = Path(path)
        if not path.is_file():
            raise FileNotFoundError(f"Abbreviation tables not found: {path}")

        with path.open(encoding="utf-8") as handle:
            data = yaml.safe_load(handle)

        if not isinstance(data, dict) or not isinstance(data.get("tables"), dict):
            raise ValueError(f"{path} must contain a 'tables' mapping.")

        tables = {
            str(key): Table.from_mapping(str(key), entry)
            for key, entry in data["tables"].items()
            if isinstance(entry, dict)
        }
        settings = data.get("settings") or {}
        return cls(
            tables=tables,
            tighten=bool(settings.get("tighten_single_capitals", True)),
            nonbreaking=bool(settings.get("nonbreaking_space", False)),
        )

    def available(self) -> list[str]:
        """List the table identifiers that were loaded.

        Returns
        -------
        list of str
            Keys present in the file.
        """
        return list(self._tables)
    

    def phrases(self, table_keys: list[str]) -> set[str]:
        """List every phrase defined across a set of tables.

        Parameters
        ----------
        table_keys : list of str
            Tables to merge.

        Returns
        -------
        set of str
            Lowercased phrases. Used by the case pipeline to recognize a
            party name consisting solely of a geographic unit.
        """
        lookup, _, _ = self._merge(table_keys)
        return set(lookup)


    def label(self, key: str) -> str:
        """Return a table's display label.

        Parameters
        ----------
        key : str
            Table identifier.

        Returns
        -------
        str
            The label, falling back to the key itself.
        """
        table = self._tables.get(key)
        return table.label if table else TABLE_LABELS.get(key, key)

    def analyze(
        self,
        text: str,
        table_keys: list[str],
        restrict: Optional[set[str]] = None,
        suppress: Optional[set[str]] = None,
        apply_omissions: bool = True,
        protected_offsets: Optional[set[int]] = None,
    ) -> Proposal:
        """Propose abbreviations for a span of text.

        Parameters
        ----------
        text : str
            Selection text.
        table_keys : list of str
            Tables to consult, in priority order. Earlier tables win where
            two define the same phrase.
        restrict : set of str, optional
            When given, only these lowercased phrases may be abbreviated.
            Used by the case pipeline to enforce BB R. 10.2.1(c), which
            permits only eight abbreviations in textual sentences.
        suppress : set of str, optional
            Lowercased phrases excluded from abbreviation even where a table
            defines them. Used by the case pipeline to hold "United States"
            unabbreviated as a party name.
        apply_omissions : bool, optional
            Honor each table's ``omit`` list. Off for case names, where
            dropping articles and prepositions is not permitted.
        protected_offsets : set of int, optional
            Offsets at which phrase matching is suppressed. Used to protect
            the first word of a party's name, which BB R. 10.2.1(c) exempts
            from abbreviation.

        Returns
        -------
        Proposal
            Proposed text, format-preserving pieces, and the triggers that
            produced them.
        """
        lookup, omit, longest = self._merge(table_keys)

        if restrict is not None:
            lookup = {k: v for k, v in lookup.items() if k in restrict}
            longest = max((len(k.split()) for k in lookup), default=1)
        
        if suppress:
            lookup = {k: v for k, v in lookup.items() if k not in suppress}
            longest = max((len(k.split()) for k in lookup), default=1)
        
        if not apply_omissions:
            omit = {}
        
        protected = protected_offsets or set()

        tokens = tokenize(text)
        triggers: list[Trigger] = []

        # Each entry is (character, originating offset in `text`).
        chars: list[tuple[str, int]] = []
        emitted_word = False
        index = 0

        while index < len(tokens):
            token = tokens[index]

            if token.kind != "word":
                chars.extend((ch, token.start + n) for n, ch in enumerate(token.text))
                index += 1
                continue

            if token.start in protected:
                span, phrase = 0, ""
            else:
                span, phrase = self._longest_phrase(
                    text, tokens, index, longest, lookup
                )

            if span:
                abbrev, table_key = lookup[phrase]
                original = "".join(t.text for t in tokens[index:index + span])
                for ch in abbrev:
                    chars.append((ch, token.start))
                # A table entry may map a word to itself -- "Iowa", "Ohio",
                # "Congo" -- which is a substantive instruction not to
                # abbreviate, but not a change worth logging.
                if abbrev != original:
                    triggers.append(
                        Trigger(
                            "abbreviation", original, abbrev, self.label(table_key)
                        )
                    )
                emitted_word = True
                index += span
                continue

            lowered = token.text.lower()
            if emitted_word and lowered in omit:
                triggers.append(
                    Trigger("omission", token.text, "", self.label(omit[lowered]))
                )
                index += 1
                # Swallow one following space so the omission leaves no gap.
                if index < len(tokens) and tokens[index].kind == "space":
                    index += 1
                continue

            chars.extend((ch, token.start + n) for n, ch in enumerate(token.text))
            emitted_word = True
            index += 1

        if self._tighten:
            chars = self._close_single_capitals(chars, triggers)

        if self._nonbreaking:
            chars = [
                (NONBREAKING_SPACE if ch == " " else ch, offset)
                for ch, offset in chars
            ]

        return Proposal(
            original=text,
            text="".join(ch for ch, _ in chars),
            pieces=self._group(chars),
            triggers=triggers,
        )

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _merge(
        self, table_keys: list[str]
    ) -> tuple[dict[str, tuple[str, str]], dict[str, str], int]:
        """Combine several tables into one lookup, honoring priority.

        Parameters
        ----------
        table_keys : list of str
            Tables to merge, highest priority first.

        Returns
        -------
        lookup : dict of str to tuple of (str, str)
            Phrase mapped to its abbreviation and originating table key.
        omit : dict of str to str
            Omitted word mapped to its originating table key.
        longest : int
            Word count of the longest phrase in the lookup.
        """
        lookup: dict[str, tuple[str, str]] = {}
        omit: dict[str, str] = {}
        longest = 1

        for key in table_keys:
            table = self._tables.get(key)
            if table is None:
                continue
            for phrase, abbrev in table.entries.items():
                if phrase not in lookup:
                    lookup[phrase] = (abbrev, key)
                    longest = max(longest, len(phrase.split()))
            for word in table.omit:
                omit.setdefault(word, key)

        return lookup, omit, longest

    @staticmethod
    def _longest_phrase(
        text: str,
        tokens: list[Token],
        index: int,
        longest: int,
        lookup: dict[str, tuple[str, str]],
    ) -> tuple[int, str]:
        """Find the longest table phrase starting at a token.

        Candidates are sliced from the source text rather than rebuilt from
        tokens, so internal punctuation -- the ampersand in ``Washington &
        Lee``, the comma in ``University of California, Los Angeles`` -- is
        preserved and can be matched. Whitespace is collapsed to match the
        normalization applied to table keys on load.

        Parameters
        ----------
        text : str
            The full selection text.
        tokens : list of Token
            Full token sequence.
        index : int
            Index of the leading word token.
        longest : int
            Maximum phrase length to attempt, in words.
        lookup : dict of str to tuple of (str, str)
            Merged phrase lookup.

        Returns
        -------
        span : int
            Number of tokens consumed, or 0 when nothing matched.
        phrase : str
            The matched lookup key, or the empty string.
        """
        # Each candidate ends at a word token; record how many tokens that
        # spans and where it ends in the source text.
        ends: list[tuple[int, int]] = []
        cursor = index
        while cursor < len(tokens) and len(ends) < longest:
            token = tokens[cursor]
            if token.kind == "word":
                ends.append((cursor - index + 1, token.start + len(token.text)))
            cursor += 1

        start = tokens[index].start
        for span, stop in reversed(ends):
            candidate = " ".join(text[start:stop].lower().split())
            if candidate in lookup:
                return span, candidate

        return 0, ""

    @staticmethod
    def _close_single_capitals(
        chars: list[tuple[str, int]], triggers: list[Trigger]
    ) -> list[tuple[str, int]]:
        """Remove spaces between adjacent single capitals.

        Parameters
        ----------
        chars : list of tuple of (str, int)
            Character and origin-offset pairs.
        triggers : list of Trigger
            Appended to when a space is removed.

        Returns
        -------
        list of tuple of (str, int)
            Pairs with the offending spaces dropped.
        """
        while True:
            text = "".join(ch for ch, _ in chars)
            match = _SINGLE_CAPS.search(text)
            if match is None:
                return chars
            start, end = match.span()
            triggers.append(
                Trigger(
                    "spacing",
                    match.group(),
                    f"{match.group(1)}.{match.group(2)}.",
                    "BB R. 6.1(a)",
                )
            )
            # Drop the whitespace, which sits between the two period marks.
            gap_start = start + 2
            gap_end = end - 2
            chars = chars[:gap_start] + chars[gap_end:]

    @staticmethod
    def _group(chars: list[tuple[str, int]]) -> list[tuple[str, int]]:
        """Coalesce characters sharing an origin offset into spans.

        Parameters
        ----------
        chars : list of tuple of (str, int)
            Character and origin-offset pairs.

        Returns
        -------
        list of tuple of (str, int)
            Contiguous spans, each paired with its origin offset.
        """
        pieces: list[tuple[str, int]] = []
        for ch, offset in chars:
            if pieces and pieces[-1][1] == offset:
                pieces[-1] = (pieces[-1][0] + ch, offset)
            else:
                pieces.append((ch, offset))
        return pieces