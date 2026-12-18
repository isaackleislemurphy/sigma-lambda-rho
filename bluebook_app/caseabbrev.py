"""Abbreviate case names under BB R. 10.2.

Kept separate from the periodical pipeline because case names are governed
by a different rule with a different shape. Periodical abbreviation is a
single table lookup; case names require a preliminary pass that deletes
material outright (BB 10.2.1(a), (d), (e), (f)) and then a table pass whose
scope depends on whether the name sits in a citation or in a textual
sentence.

Two modes are offered:

``citation``
    BB 10.2.2. Full T6 abbreviation.

``textual``
    BB 10.2.1(c). Only the eight permitted words, and not where one of them
    begins a party's name.

Acronyms are deliberately not substituted. BB 10.2.1(c) permits them but
does not require them, and the choice between ``NAACP`` and the spelled-out
name is editorial. RB 6.2's list is the governing authority when you do
make that call.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional

from .abbrev import Abbreviator, Proposal, Trigger

#: Tables consulted for case names in citation mode.
#:
#: T10 is omitted by default. Including it abbreviates geographic units
#: inside longer party names -- BB 10.2.1(d)'s own example gives
#: "Mia. Herald v. Sercus" -- but also risks abbreviating a state standing
#: alone as a party, which BB 10.2.2 forbids. :func:`sole_party_offsets`
#: guards against the latter, so ``["T6", "T10"]`` is defensible; it is off
#: here because the guard cannot cover every shape a party name takes.
CASE_TABLES: list[str] = ["T6", "T10"]

#: Phrases never abbreviated in a case name, even where a table defines
#: them. "United States" as a party is written out in full.
SUPPRESSED_IN_CASE_NAMES: set[str] = {"united states"}

#: Tables searched when deciding whether a party consists solely of a
#: geographic unit. Consulted regardless of :data:`CASE_TABLES`.
GEOGRAPHIC_TABLES: list[str] = ["T10"]

#: The eight words BB 10.2.1(c) permits in textual sentences, keyed by the
#: lowercased full form. Values use U+2019, matching T6.
MAGIC_WORDS: dict[str, str] = {
    "and": "&",
    "association": "Ass\u2019n",
    "brothers": "Bros.",
    "company": "Co.",
    "corporation": "Corp.",
    "incorporated": "Inc.",
    "limited": "Ltd.",
    "number": "No.",
}

#: Terms describing a party already named, omitted under BB 10.2.1(e).
DESCRIPTIVE_TERMS: tuple[str, ...] = (
    "administrator",
    "administratrix",
    "appellant",
    "appellee",
    "executor",
    "executrix",
    "guardian",
    "licensee",
    "licensor",
    "petitioner",
    "plaintiff",
    "defendant",
    "respondent",
    "trustee",
)

#: Preliminary transforms, individually toggleable.
CASE_TOGGLES: dict[str, bool] = {
    "omit_et_al": True,            # BB 10.2.1(a)
    "omit_leading_the": True,      # BB 10.2.1(d)
    "omit_descriptive": True,      # BB 10.2.1(e)
    "omit_of_america": True,       # BB 10.2.1(f)
    "omit_state_of": True,         # BB 10.2.1(f)
    "omit_geographic_unit": True,  # BB 10.2.1(f)
}

#: Party names begin at the start of the text and after a procedural
#: phrase or the "v." separator.
_PARTY_START = re.compile(
    r"(?:^|\bv\.\s+|\bex\s+rel\.\s+|\bIn\s+re\s+|\bEx\s+parte\s+)"
)

_ET_AL = re.compile(r"\s*,?\s*\bet\s+al\.", re.IGNORECASE)

#: "The" is dropped at the start of a party's name, but not before "King" or
#: "Queen" (BB 10.2.1(d)). The in rem exception needs no guard here: those
#: names are preceded by "In re", so the "The" is not party-initial.
_LEADING_THE = re.compile(
    r"(?:(?<=^)|(?<=\bv\.\s))The\s+(?!King\b|Queen\b)"
)

_DESCRIPTIVE = re.compile(
    r",\s*(?:" + "|".join(DESCRIPTIVE_TERMS) + r")\b\.?",
    re.IGNORECASE,
)

#: "United States of America" is shortened to "United States", and no
#: further: BB writes out the sovereign's name as a party.
_OF_AMERICA = re.compile(r"\bUnited\s+States(?P<cut>\s+of\s+America)\b")

#: Default treatment of BB 10.2.1(f): "State of", "Commonwealth of", and
#: "People of" come out entirely, leaving the geographic name behind.
_STATE_OF_OMIT = re.compile(
    r"(?P<cut>\b(?:[Tt]he\s+)?(?:State|Commonwealth|People)\s+of\s+)"
)

#: The exception, when citing decisions of that state's own courts: the
#: geographic name comes out instead, leaving "State", "Commonwealth", or
#: "People" standing alone.
_STATE_OF_KEEP = re.compile(
    r"\b(?:State|Commonwealth|People)"
    r"(?P<cut>\s+of\s+(?:the\s+)?[A-Z][\w.]*(?:\s+[A-Z][\w.]*)*)"
)

#: Municipal expressions, omitted unless they begin a party's name.
#: "District" is deliberately absent, so that "District of Columbia"
#: survives intact.
_GEOGRAPHIC_UNIT = re.compile(
    r"(?P<cut>\b(?:[Tt]he\s+)?"
    r"(?:City|County|Village|Township|Town|Borough|Parish)"
    r"\s+of\s+)"
)


@dataclass(frozen=True)
class _CutRule:
    """A preliminary transform that deletes a span of the case name.

    Parameters
    ----------
    key : str
        Key into :data:`CASE_TOGGLES`.
    pattern : re.Pattern
        Compiled expression. A named group ``cut`` marks the span to delete;
        absent that group, the whole match is deleted.
    citation : str
        Governing provision.
    party_initial_exempt : bool
        When True, a match beginning a party's name is left in place. Used
        for BB 10.2.1(f)'s municipal expressions, which survive at the head
        of a party name but not elsewhere.
    """

    key: str
    pattern: re.Pattern
    citation: str
    party_initial_exempt: bool = False


def compose_pieces(
    first: list[tuple[str, int]], second: list[tuple[str, int]]
) -> list[tuple[str, int]]:
    """Chain two piece lists so offsets refer to the original text.

    Parameters
    ----------
    first : list of tuple of (str, int)
        Pieces from the first pass, whose offsets index the original text.
    second : list of tuple of (str, int)
        Pieces from the second pass, whose offsets index the first pass's
        output.

    Returns
    -------
    list of tuple of (str, int)
        Second-pass text paired with original-text offsets.
    """
    index: list[int] = []
    for text, offset in first:
        index.extend([offset] * len(text))

    out: list[tuple[str, int]] = []
    for text, offset in second:
        if not index:
            out.append((text, 0))
            continue
        position = min(offset, len(index) - 1)
        out.append((text, index[position]))
    return out


def party_spans(text: str) -> list[tuple[int, int]]:
    """Locate each party's name within a case name.

    Parameters
    ----------
    text : str
        Case name.

    Returns
    -------
    list of tuple of (int, int)
        Half-open ``(start, stop)`` spans, in order.
    """
    starts = [match.end() for match in _PARTY_START.finditer(text)]
    stops = [match.start() for match in _PARTY_START.finditer(text)][1:]
    stops.append(len(text))
    return [(a, b) for a, b in zip(starts, stops) if b > a]


def sole_party_offsets(text: str, geographic: set[str]) -> set[int]:
    """Find parties whose entire name is a geographic unit.

    BB 10.2.2 abbreviates geographic units inside a longer party name but
    not where the unit is the whole of it, which is why ``Trump v. Hawaii``
    stands as written while ``Miami Herald`` becomes ``Mia. Herald``.

    Parameters
    ----------
    text : str
        Case name.
    geographic : set of str
        Lowercased phrases drawn from the geographic tables.

    Returns
    -------
    set of int
        Offsets at which such a party begins, suitable for passing to
        :meth:`Abbreviator.analyze` as ``protected_offsets``.
    """
    protected: set[int] = set()
    for start, stop in party_spans(text):
        # A party name ends at the first comma; what follows is the reporter
        # citation, which the selection often includes.
        candidate = text[start:stop].split(",")[0]
        name = " ".join(candidate.strip(" .;:").lower().split())
        if name in geographic:
            protected.add(start)
    return protected


@dataclass
class CasePipeline:
    """Applies BB R. 10.2 to a selected case name.

    Parameters
    ----------
    abbreviator : Abbreviator
        Supplies the loaded tables.
    toggles : dict of str to bool, optional
        Overrides for :data:`CASE_TOGGLES`.
    """

    abbreviator: Abbreviator
    toggles: Optional[dict[str, bool]] = None

    def __post_init__(self) -> None:
        merged = dict(CASE_TOGGLES)
        merged.update(self.toggles or {})
        self._on = merged

    def analyze(
        self, text: str, mode: str = "citation", state_court: bool = False
    ) -> Proposal:
        """Propose a corrected case name.

        Parameters
        ----------
        text : str
            Selection text.
        mode : {'citation', 'textual'}
            ``'citation'`` applies :data:`CASE_TABLES` in full (BB 10.2.2).
            ``'textual'`` applies only the eight words permitted by
            BB 10.2.1(c), and not where one begins a party's name.
        state_court : bool, optional
            True when the citation is to a decision of the courts of the
            state named in the case. Under BB 10.2.1(f) this inverts the
            treatment of "State of", "Commonwealth of", and "People of":
            the geographic name is dropped and the bare term retained,
            giving ``Commonwealth v. Ferrone`` rather than
            ``Blystone v. Pennsylvania``.

        Returns
        -------
        Proposal
            Proposed text, format-preserving pieces, and triggers.
        """
        stripped, pieces, triggers = self._prepass(text, state_court)

        if mode == "textual":
            table = self.abbreviator.analyze(
                stripped,
                ["T6"],
                restrict=set(MAGIC_WORDS),
                apply_omissions=False,
                protected_offsets=self._party_starts(stripped),
            )
        else:
            geographic = self.abbreviator.phrases(GEOGRAPHIC_TABLES)
            table = self.abbreviator.analyze(
                stripped,
                CASE_TABLES,
                suppress=SUPPRESSED_IN_CASE_NAMES,
                apply_omissions=False,
                protected_offsets=sole_party_offsets(stripped, geographic),
            )

        return Proposal(
            original=text,
            text=table.text,
            pieces=compose_pieces(pieces, table.pieces),
            triggers=triggers + table.triggers,
        )

    def flags_state_exception(self, text: str) -> bool:
        """Report whether BB 10.2.1(f)'s state-court exception may apply.

        Parameters
        ----------
        text : str
            Selection text.

        Returns
        -------
        bool
            True when the name contains "State of", "Commonwealth of", or
            "People of", so the caller can advise that the treatment turns
            on which court decided the case.
        """
        return _STATE_OF_OMIT.search(text) is not None

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _rules(self, state_court: bool) -> tuple[_CutRule, ...]:
        """Assemble the preliminary transforms for one run.

        Parameters
        ----------
        state_court : bool
            Selects between the two readings of BB 10.2.1(f).

        Returns
        -------
        tuple of _CutRule
            Enabled rules, in application order.
        """
        candidates = (
            _CutRule("omit_et_al", _ET_AL, "BB 10.2.1(a)"),
            _CutRule("omit_leading_the", _LEADING_THE, "BB 10.2.1(d)"),
            _CutRule("omit_descriptive", _DESCRIPTIVE, "BB 10.2.1(e)"),
            _CutRule("omit_of_america", _OF_AMERICA, "BB 10.2.1(f)"),
            _CutRule(
                "omit_state_of",
                _STATE_OF_KEEP if state_court else _STATE_OF_OMIT,
                "BB 10.2.1(f)",
            ),
            _CutRule(
                "omit_geographic_unit",
                _GEOGRAPHIC_UNIT,
                "BB 10.2.1(f)",
                party_initial_exempt=True,
            ),
        )
        return tuple(r for r in candidates if self._on.get(r.key, False))

    def _prepass(
        self, text: str, state_court: bool
    ) -> tuple[str, list[tuple[str, int]], list[Trigger]]:
        """Delete material BB 10.2.1 omits from every case name.

        Parameters
        ----------
        text : str
            Selection text.
        state_court : bool
            Selects between the two readings of BB 10.2.1(f).

        Returns
        -------
        stripped : str
            Text with omitted material removed.
        pieces : list of tuple of (str, int)
            Surviving spans paired with their offsets in ``text``.
        triggers : list of Trigger
            One per deletion.
        """
        starts = self._party_starts(text)
        cuts: list[tuple[int, int]] = []
        triggers: list[Trigger] = []

        for rule in self._rules(state_court):
            named = "cut" in rule.pattern.groupindex
            for match in rule.pattern.finditer(text):
                if rule.party_initial_exempt and match.start() in starts:
                    continue
                start, end = match.span("cut") if named else match.span()
                if end <= start:
                    continue
                if any(start < e and s < end for s, e in cuts):
                    continue
                cuts.append((start, end))
                triggers.append(
                    Trigger("omission", text[start:end].strip(), "", rule.citation)
                )

        removed: set[int] = set()
        for start, end in cuts:
            removed.update(range(start, end))

        chars = [(ch, i) for i, ch in enumerate(text) if i not in removed]

        pieces: list[tuple[str, int]] = []
        for ch, offset in chars:
            if pieces and pieces[-1][1] + len(pieces[-1][0]) == offset:
                pieces[-1] = (pieces[-1][0] + ch, pieces[-1][1])
            else:
                pieces.append((ch, offset))

        return "".join(ch for ch, _ in chars), pieces, triggers

    @staticmethod
    def _party_starts(text: str) -> set[int]:
        """Locate the first word of each party's name.

        BB 10.2.1(c) exempts these from abbreviation, so that
        ``Number Nine Corp.`` keeps its leading word while
        ``Philadelphia Electric Co.`` does not become ``PECO``. The same
        offsets mark where BB 10.2.1(f)'s municipal expressions survive.

        Parameters
        ----------
        text : str
            Text to scan.

        Returns
        -------
        set of int
            Offsets at which a party name begins.
        """
        return {match.end() for match in _PARTY_START.finditer(text)}