"""Detect spaces that should be nonbreaking, and spaces that should not be.

Implements RB 24.8. The patterns live in this module rather than in YAML
because they are regular expressions; toggle them with :data:`RULE_TOGGLES`
at the top of the file.

The linter is deliberately pure -- it takes a string and returns offsets --
so the same rules drive the live editor highlighting, the console report, and
the bulk-fix command without duplication.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional

NBSP = "\u00a0"

#: Whitespace a pattern may match. Patterns are written permissively and
#: :meth:`SpaceLinter.scan` discards spans that are already correct.
_WS = "[ \\t\\u00a0]"

#: Enable or disable individual rules.
#:
#: Every rule here is stated in RB 24.8 except ``pincite_at``, which is not
#: among the enumerated cases and is off for that reason.
RULE_TOGGLES: dict[str, bool] = {
    "symbol_numeral": True,
    "volume_name": True,
    "list_enumerator": True,
    "time_meridiem": True,
    "time_zone": True,
    "date_day": True,
    "date_year": True,
    "case_v": True,
    "ellipsis": True,
    "ellipsis_after": True,
    "numbered_noun": True,
    "note_number": True,
    "pincite_at": False,  # Not enumerated in RB 24.8.
    "single_capitals": True,
    "ordinal_close": True,
    "ordinal_space": True,
    "personal_initials": True,
    "abbrev_space_before": True,
    "abbrev_space_after": True,
}


@dataclass(frozen=True)
class Issue:
    """One flagged span of whitespace.

    Parameters
    ----------
    start : int
        Offset of the span within the scanned text.
    length : int
        Length of the span, in characters.
    rule_id : str
        Key into :data:`RULE_TOGGLES`.
    severity : {'missing', 'spurious'}
        ``'missing'`` where an ordinary space should be nonbreaking;
        ``'spurious'`` where a nonbreaking space should be ordinary.
    message : str
        Human-readable explanation.
    citation : str
        Governing provision.
    """

    start: int
    length: int
    rule_id: str
    severity: str
    message: str
    citation: str
    replacement_text: Optional[str] = None

    @property
    def replacement(self) -> str:
        """Return the text this span should be replaced with.

        Returns
        -------
        str
            An explicit replacement where the rule supplied one; otherwise a
            nonbreaking space for ``'missing'``, an ordinary space for
            ``'spurious'``, and the empty string for ``'remove'``.
        """
        if self.replacement_text is not None:
            return self.replacement_text
        if self.severity == "missing":
            return NBSP
        if self.severity == "remove":
            return ""
        return " "

@dataclass(frozen=True)
class SpaceRule:
    """A pattern identifying misused whitespace.

    Parameters
    ----------
    rule_id : str
        Key into :data:`RULE_TOGGLES`.
    pattern : re.Pattern
        Compiled expression.
    groups : tuple of int
        Indices of the capturing groups holding the offending whitespace.
        Several are permitted so that one match can flag several spans, as an
        ellipsis requires. Groups that did not participate are skipped.
    severity : {'missing', 'spurious'}
        Direction of the required change.
    message : str
        Explanation shown in the console and as a tooltip.
    citation : str
        Governing provision.
    """

    rule_id: str
    pattern: re.Pattern
    groups: tuple[int, ...]
    severity: str
    message: str
    citation: str
    template: Optional[str] = None


#: Month names and Bluebook abbreviations, longest first so that ``June``
#: cannot be consumed as a prefix of a longer alternative.
_MONTH = (
    r"(?:January|February|March|April|August|September|October|November"
    r"|December|Jan\.|Feb\.|Mar\.|Apr\.|May|June|July|Aug\.|Sept\.|Sep\."
    r"|Oct\.|Nov\.|Dec\.)"
)

#: Nouns that take a number or letter, per the Redbook's "Numbered &
#: Lettered Nouns" category. Lowercase forms are listed explicitly rather
#: than using IGNORECASE, which would also loosen the letter lookahead.
_NOUN = (
    r"(?:Parts?|parts?|Sections?|sections?|Chapters?|chapters?"
    r"|Clauses?|clauses?|Articles?|articles?|Titles?|titles?"
    r"|Figures?|figures?|Tables?|tables?|Exhibits?|exhibits?"
    r"|Appendices|Appendix|appendices|appendix|Amendments?|amendments?"
    r"|Propositions?|propositions?|Rules?|rules?"
    r"|Nos?\.|nos?\.|arts?\.|chs?\.|cls?\.|pts?\.|paras?\."
    r"|figs?\.|tbls?\.|amends?\.|apps?\.)"
)

#: What may follow such a noun: a digit, a roman numeral of two or more
#: characters, or a single letter or numeral immediately before punctuation
#: or end of text. The last restriction keeps "Part I argue" from matching
#: while admitting "Part I." and "Exhibit B;".
_NUMBERED = (
    r"(?=(?:\d|[IVXLC]{2,6}\b|[IVXLC](?=[.,;:)\]]|$)"
    r"|[A-Z](?=[.,;:)\]]|$)))"
)

#: A numeral with an ordinal suffix. BB R. 6.1(a) treats these as single
#: capitals for spacing purposes.
_ORDINAL = r"\d+(?:st|nd|rd|th|d)\b"

#: BB R. 6.1(a) closes up adjacent single capitals, but not a single capital
#: against a longer abbreviation. The hard case is a single capital followed
#: by one that introduces a spaced multi-letter abbreviation, as in
#: "B.U. L. Rev." -- the space before "L." is correct and must not be closed.
#:
#: True suppresses those, at the cost of missing a genuinely misspaced
#: "U. S. Const." False catches that, at the cost of wrongly flagging every
#: "N.Y.U. L. Rev." in the volume.
CLOSE_UP_RESPECTS_TRAILING_ABBREVIATION = True

_CAP_TAIL_GUARD = (
    rf"(?!{_WS}+[A-Z][a-z])"
    if CLOSE_UP_RESPECTS_TRAILING_ABBREVIATION
    else ""
)

#: Ordered rule set. Earlier rules win where two flag the same offset.
RULES: tuple[SpaceRule, ...] = (
    SpaceRule(
        rule_id="symbol_numeral",
        pattern=re.compile(rf"[\u00a7\u00b6]{{1,2}}({_WS}+)(?=\d)"),
        groups=(1,),
        severity="missing",
        message="Space between a symbol and its numeral must be nonbreaking.",
        citation="RB 24.8",
    ),
    SpaceRule(
        rule_id="volume_name",
        pattern=re.compile(r"\d(\u00a0+)(?=[A-Za-z])"),
        groups=(1,),
        severity="spurious",
        message="No nonbreaking space between a volume number and the name "
                "of a work.",
        citation="RB 24.8",
    ),
    SpaceRule(
        # Enumerators only: one or two digits, a single letter, or short
        # roman numerals. Four-digit year parentheticals are excluded.
        rule_id="list_enumerator",
        pattern=re.compile(
            rf"\((?:\d{{1,2}}|[A-Za-z]|[ivxlIVXL]{{1,4}})\)({_WS}+)(?=\S)"
        ),
        groups=(1,),
        severity="missing",
        message="Space after a list enumerator must be nonbreaking.",
        citation="RB 24.8 (Lists)",
    ),
    SpaceRule(
        rule_id="time_meridiem",
        pattern=re.compile(rf"\d(?::\d{{2}})?({_WS}+)(?=[AaPp]\.?[Mm]\.?\b)"),
        groups=(1,),
        severity="missing",
        message="Space between a time and its AM/PM designation must be "
                "nonbreaking.",
        citation="RB 24.8 (Time)",
    ),
    SpaceRule(
        rule_id="time_zone",
        pattern=re.compile(r"\b[AaPp]\.?[Mm]\.?(\u00a0+)(?=[A-Z]{2,4}\b)"),
        groups=(1,),
        severity="spurious",
        message="No nonbreaking space between an AM/PM designation and the "
                "time zone.",
        citation="RB 24.8 (Time)",
    ),
    SpaceRule(
        # A one- or two-digit number not followed by a further digit is a
        # day; a four-digit number is a year and is handled by date_year.
        rule_id="date_day",
        pattern=re.compile(rf"\b{_MONTH}({_WS}+)(?=\d{{1,2}}(?!\d))"),
        groups=(1,),
        severity="missing",
        message="Space between a month and a day must be nonbreaking.",
        citation="RB 24.8 (Dates)",
    ),
    SpaceRule(
        rule_id="date_year",
        pattern=re.compile(rf"\b{_MONTH}(\u00a0+)(?=\d{{4}}\b)"),
        groups=(1,),
        severity="spurious",
        message="No nonbreaking space between a month and a year.",
        citation="RB 24.8 (Dates)",
    ),
    SpaceRule(
        # Before the "v." only. RB 24.8 gives "Ygritte#v. Snow", leaving the
        # space after the "v." ordinary. Lowercase "v" is required, since a
        # capital "V." is almost always a middle initial.
        rule_id="case_v",
        pattern=re.compile(rf"[\w.)\]\u2019']({_WS}+)(?=v\.(?:{_WS}|$))"),
        groups=(1,),
        severity="missing",
        message="Space before the 'v.' in a case citation must be "
                "nonbreaking.",
        citation="RB 24.8 (Cases)",
    ),
    SpaceRule(
        # Captures the space before the ellipsis and each space inside it,
        # including the fourth period of a sentence-ending ellipsis. The
        # space after is deliberately excluded.
        rule_id="ellipsis",
        pattern=re.compile(
            rf"({_WS}+)\.({_WS}+)\.({_WS}+)\.(?:({_WS}+)\.)?"
        ),
        groups=(1, 2, 3, 4),
        severity="missing",
        message="Spaces before and inside an ellipsis must be nonbreaking.",
        citation="RB 24.8 (Ellipses)",
    ),
    SpaceRule(
        rule_id="ellipsis_after",
        pattern=re.compile(rf"\.{_WS}+\.{_WS}+\.\.?(\u00a0+)(?!\.)"),
        groups=(1,),
        severity="spurious",
        message="No nonbreaking space after an ellipsis.",
        citation="RB 24.8 (Ellipses)",
    ),
    SpaceRule(
        rule_id="numbered_noun",
        pattern=re.compile(rf"\b{_NOUN}({_WS}+){_NUMBERED}"),
        groups=(1,),
        severity="missing",
        message="Space between a numbered or lettered noun and its number "
                "must be nonbreaking, whether textual or in a citation.",
        citation="RB 24.8 (Numbered & Lettered Nouns)",
    ),
    SpaceRule(
        rule_id="note_number",
        pattern=re.compile(rf"\b[Nn]otes?({_WS}+)(?=\d)"),
        groups=(1,),
        severity="missing",
        message="Space before a footnote number must be nonbreaking.",
        citation="RB 24.8 (Footnote Numbers)",
    ),
    SpaceRule(
        rule_id="pincite_at",
        pattern=re.compile(rf"\bat({_WS}+)(?=\d)"),
        groups=(1,),
        severity="missing",
        message="Space between 'at' and a pincite. Not enumerated in "
                "RB 24.8; off by default.",
        citation="RB 24.8 [not enumerated]",
    ),
    SpaceRule(
        # Both sides must be a lone capital followed by a period. The
        # lookbehind rejects "Supp."; the inner lookahead rejects "Ct." by
        # testing for a following *lowercase* letter. A following uppercase
        # letter means a chain of single capitals -- "N.Y." -- which is
        # precisely what this rule is for.
        rule_id="single_capitals",
        pattern=re.compile(
            rf"(?<![A-Za-z])[A-Z]\.({_WS}+)"
            rf"(?=[A-Z]\.(?![a-z]){_CAP_TAIL_GUARD})"
        ),
        groups=(1,),
        severity="remove",
        message="Adjacent single capitals are closed up.",
        citation="BB R. 6.1(a)",
    ),
    SpaceRule(
        # F. 3d -> F.3d; S.E. 2d -> S.E.2d; A.L.R. 4th -> A.L.R.4th. The
        # lookbehind confines this to single-letter abbreviations, so
        # "So. 2d" and "F. Supp. 2d" are untouched.
        rule_id="ordinal_close",
        pattern=re.compile(rf"(?<![A-Za-z])[A-Z]\.({_WS}+)(?={_ORDINAL})"),
        groups=(1,),
        severity="remove",
        message="A numeral or ordinal counts as a single capital and closes "
                "up against a single-letter abbreviation.",
        citation="BB R. 6.1(a)",
    ),
    SpaceRule(
        # So.2d -> So. 2d. The flagged span is the ordinal itself, since
        # there is no whitespace to flag; the template reinserts it.
        rule_id="ordinal_space",
        pattern=re.compile(rf"(?<![A-Za-z])[A-Za-z]{{2,}}\.({_ORDINAL})"),
        groups=(1,),
        severity="split",
        template=r" \1",
        message="An abbreviation of two or more letters takes a space "
                "before a following ordinal.",
        citation="BB R. 6.1(a)",
    ),
    SpaceRule(
        # W. C. Fields -> W.C. Fields. Distinguished from "B.U. L. Rev." by
        # the trailing period: a following word that is itself an
        # abbreviation marks a periodical, not a personal name.
        rule_id="personal_initials",
        pattern=re.compile(
            rf"(?<![A-Za-z])[A-Z]\.({_WS}+)"
            rf"(?=[A-Z]\.{_WS}+[A-Z][a-z]+(?![a-z]*\.))"
        ),
        groups=(1,),
        severity="remove",
        message="Initials in a personal name are closed up.",
        citation="BB R. 6.1(a)",
    ),
    SpaceRule(
        # F.Supp. -> F. Supp.; Cal.App. -> Cal. App. Any abbreviation
        # abutting a multi-letter one on its right. The flagged span is the
        # multi-letter abbreviation itself, since no whitespace exists to
        # flag; the template reinserts it.
        rule_id="abbrev_space_before",
        pattern=re.compile(r"(?<![A-Za-z/@])[A-Za-z]+\.([A-Z][a-z]+\.)"),
        groups=(1,),
        severity="split",
        template=r" \1",
        message="An abbreviation of two or more letters takes a space "
                "before it.",
        citation="BB R. 6.1(a)",
    ),
    SpaceRule(
        # Stan.L. -> Stan. L. A multi-letter abbreviation abutting a single
        # capital on its right. The converse case is covered above, since
        # that pattern's left side admits a single letter.
        rule_id="abbrev_space_after",
        pattern=re.compile(r"(?<![A-Za-z/@])[A-Za-z]{2,}\.([A-Z]\.)"),
        groups=(1,),
        severity="split",
        template=r" \1",
        message="An abbreviation of two or more letters takes a space "
                "after it.",
        citation="BB R. 6.1(a)",
    ),
)


class SpaceLinter:
    """Scans text for whitespace that violates RB 24.8.

    Parameters
    ----------
    toggles : dict of str to bool, optional
        Overrides for :data:`RULE_TOGGLES`. Rules absent from the mapping
        keep their default state.
    """

    def __init__(self, toggles: Optional[dict[str, bool]] = None) -> None:
        merged = dict(RULE_TOGGLES)
        merged.update(toggles or {})
        self._rules = tuple(r for r in RULES if merged.get(r.rule_id, False))

    def enabled_rules(self) -> list[str]:
        """List the active rule identifiers.

        Returns
        -------
        list of str
            Rule ids currently in force.
        """
        return [rule.rule_id for rule in self._rules]

    def scan(self, text: str) -> list[Issue]:
        """Find every offending whitespace span in a string.

        Parameters
        ----------
        text : str
            Text to examine. Typically one paragraph.

        Returns
        -------
        list of Issue
            Issues in ascending offset order. Spans already in the required
            form are omitted, so a corrected space stops being reported.
            Where two rules flag the same offset, the earlier rule in
            :data:`RULES` wins.
        """
        found: dict[int, Issue] = {}
        for rule in self._rules:
            for match in rule.pattern.finditer(text):
                for group in rule.groups:
                    start, end = match.span(group)
                    if start < 0 or end <= start or start in found:
                        continue
                    if self._already_correct(text[start:end], rule.severity):
                        continue
                    found[start] = Issue(
                        start=start,
                        length=end - start,
                        rule_id=rule.rule_id,
                        severity=rule.severity,
                        message=rule.message,
                        citation=rule.citation,
                        replacement_text=(
                            match.expand(rule.template)
                            if rule.template is not None
                            else None
                        ),
                    )
        return [found[key] for key in sorted(found)]

    @staticmethod
    def _already_correct(span: str, severity: str) -> bool:
        """Report whether a span is already in the form the rule requires.

        Parameters
        ----------
        span : str
            The matched whitespace.
        severity : {'missing', 'spurious'}
            Direction of the rule.

        Returns
        -------
        bool
            True when no change is needed. A run of several characters is
            never correct, since it should collapse to one.
        """
        if severity not in ("missing", "spurious"):
            return False
        
        if len(span) != 1:
            return False
        return span == NBSP if severity == "missing" else span != NBSP


def excerpt(text: str, issue: Issue, width: int = 22) -> str:
    """Render an issue in context, with the offending span marked.

    Parameters
    ----------
    text : str
        The scanned text.
    issue : Issue
        Issue to illustrate.
    width : int, optional
        Characters of context on each side.

    Returns
    -------
    str
        A snippet in which the flagged whitespace appears as a visible
        marker: ``\u00b7`` for an ordinary space, ``\u00b0`` for a
        nonbreaking one. Other nonbreaking spaces in the context are shown
        as ``\u00b0`` so the distinction stays legible.
    """
    marker = {
        "missing": "\u00b7",
        "spurious": "\u00b0",
        "remove": "\u00d7",
        "split": "+",
    }.get(issue.severity, "\u00b7")
    left = text[max(0, issue.start - width):issue.start]
    right = text[issue.start + issue.length:issue.start + issue.length + width]
    lead = "\u2026" if issue.start - width > 0 else ""
    tail = "\u2026" if issue.start + issue.length + width < len(text) else ""
    body = marker * issue.length
    return f"{lead}{left}{body}{right}{tail}".replace("\u00a0", "\u00b0")