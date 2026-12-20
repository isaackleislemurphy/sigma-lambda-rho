"""Persist review progress and notes between runs.

The editor's state divides into content, which lives in the .docx, and
annotation -- which footnotes have been reviewed, what source type each was
assigned, and whatever the reviewer wrote down while working. The latter has
nowhere to go in the container, so it is kept here in a JSON file under the
user's home directory.

Documents are keyed by resolved path. Because :func:`write_footnotes` rewrites
the container on every save, a hash of the file's bytes would be invalidated
immediately; the footnote ``w:id`` values survive that round trip, so a
fingerprint built from them serves as a fallback key when the path has changed
-- after a "Save As", or after the file was moved.
"""

from __future__ import annotations

import json
import logging
import tempfile
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha1
from pathlib import Path
from typing import Any, Optional

from .model import Footnote
from .rules import SOURCE_TYPE_KEYS

logger = logging.getLogger(__name__)

#: Where the session file lives. Changing this to a path beside the package
#: makes the store portable with the application directory.
SESSION_FILE = Path.home() / ".bluebook_app" / "sessions.json"

SCHEMA_VERSION = 1


@dataclass(frozen=True)
class RestoreResult:
    """Outcome of restoring one document's saved state.

    Parameters
    ----------
    restored : int
        Number of footnotes whose state was recovered.
    document_note : str
        The document-wide note, empty when none was stored.
    matched_by : {'path', 'fingerprint', 'none'}
        How the stored entry was located. ``'fingerprint'`` indicates the
        document was found under a different path than it now has.
    """

    restored: int
    document_note: str
    matched_by: str


class SessionStore:
    """Reads and writes per-document review state.

    Parameters
    ----------
    path : str or pathlib.Path, optional
        Location of the JSON file. Created on first write; a missing or
        malformed file is treated as an empty store rather than an error,
        so a corrupted session never blocks the application from opening.
    """

    def __init__(self, path: str | Path = SESSION_FILE) -> None:
        self._path = Path(path)
        self._data = self._read()

    # ------------------------------------------------------------------
    # Persistence
    # ------------------------------------------------------------------

    def _read(self) -> dict[str, Any]:
        """Load the session file.

        Returns
        -------
        dict
            The parsed store, or an empty one when the file is absent or
            cannot be read.
        """
        empty: dict[str, Any] = {"version": SCHEMA_VERSION, "documents": {}}
        if not self._path.is_file():
            return empty
        try:
            with self._path.open(encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("Could not read session file %s: %s", self._path, exc)
            return empty
        if not isinstance(data, dict) or not isinstance(data.get("documents"), dict):
            logger.warning("Session file %s is malformed; ignoring.", self._path)
            return empty
        data.setdefault("version", SCHEMA_VERSION)
        return data

    def save(self) -> None:
        """Write the store to disk.

        Notes
        -----
        The file is written to a temporary neighbor and moved into place, so
        an interrupted write cannot leave a half-serialized session behind.
        Failures are logged rather than raised: losing a progress marker is
        not a reason to interrupt an editing session.
        """
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                "w",
                encoding="utf-8",
                dir=self._path.parent,
                prefix=self._path.name,
                suffix=".tmp",
                delete=False,
            ) as handle:
                json.dump(self._data, handle, indent=2, ensure_ascii=False)
                temporary = Path(handle.name)
            temporary.replace(self._path)
        except OSError as exc:
            logger.warning("Could not write session file %s: %s", self._path, exc)

    @property
    def location(self) -> Path:
        """Return the path of the backing file.

        Returns
        -------
        pathlib.Path
            Where state is read from and written to.
        """
        return self._path

    # ------------------------------------------------------------------
    # Document state
    # ------------------------------------------------------------------

    @staticmethod
    def fingerprint(footnotes: list[Footnote]) -> str:
        """Derive a key from a document's footnote identifiers.

        Parameters
        ----------
        footnotes : list of Footnote
            Footnotes as loaded, in document reference order.

        Returns
        -------
        str
            Hex digest over the ordered ``w:id`` values. Stable across saves,
            since the ids are carried through verbatim, and across renames.
        """
        joined = "|".join(fn.doc_id for fn in footnotes)
        return sha1(joined.encode("utf-8")).hexdigest()

    def capture(
        self,
        path: str | Path,
        footnotes: list[Footnote],
        document_note: str = "",
    ) -> None:
        """Record the current state of one document.

        Parameters
        ----------
        path : str or pathlib.Path
            Path the document was opened from.
        footnotes : list of Footnote
            Footnotes whose review flags, source types, and notes are stored.
        document_note : str, optional
            Free text applying to the document as a whole.

        Notes
        -----
        Footnotes in their default state are omitted, so the file stays
        proportional to the work actually done rather than to the length of
        the article.
        """
        stored = {
            fn.doc_id: {
                "number": fn.number,
                "reviewed": fn.reviewed,
                "source_type": fn.source_type,
                "note": fn.note,
            }
            for fn in footnotes
            if fn.reviewed or fn.note or fn.source_type != "unassigned"
        }
        self._data["documents"][str(Path(path).resolve())] = {
            "name": Path(path).name,
            "fingerprint": self.fingerprint(footnotes),
            "updated": datetime.now().isoformat(timespec="seconds"),
            "document_note": document_note,
            "footnotes": stored,
        }

    def restore(self, path: str | Path, footnotes: list[Footnote]) -> RestoreResult:
        """Apply saved state to a freshly loaded document.

        Parameters
        ----------
        path : str or pathlib.Path
            Path the document was opened from.
        footnotes : list of Footnote
            Footnotes to annotate in place.

        Returns
        -------
        RestoreResult
            How many footnotes were matched, the document-wide note, and how
            the entry was found.
        """
        key = str(Path(path).resolve())
        entry = self._data["documents"].get(key)
        matched = "path"

        if not isinstance(entry, dict):
            entry = self._match_by_fingerprint(footnotes)
            matched = "fingerprint" if entry is not None else "none"

        if entry is None:
            return RestoreResult(0, "", "none")

        stored = entry.get("footnotes")
        if not isinstance(stored, dict):
            stored = {}

        count = 0
        for footnote in footnotes:
            state = stored.get(footnote.doc_id)
            if not isinstance(state, dict):
                continue
            footnote.reviewed = bool(state.get("reviewed", False))
            footnote.note = str(state.get("note", ""))
            source = str(state.get("source_type", "unassigned"))
            footnote.source_type = (
                source if source in SOURCE_TYPE_KEYS else "unassigned"
            )
            count += 1

        return RestoreResult(count, str(entry.get("document_note", "")), matched)

    def forget(self, path: str | Path) -> bool:
        """Discard the stored state for one document.

        Parameters
        ----------
        path : str or pathlib.Path
            Path the document was opened from.

        Returns
        -------
        bool
            True when an entry was removed. The caller must call
            :meth:`save` to make the removal durable.
        """
        return self._data["documents"].pop(str(Path(path).resolve()), None) is not None

    def _match_by_fingerprint(
        self, footnotes: list[Footnote]
    ) -> Optional[dict[str, Any]]:
        """Find a stored entry for a document that has moved or been copied.

        Parameters
        ----------
        footnotes : list of Footnote
            Footnotes as loaded.

        Returns
        -------
        dict or None
            The most recently updated entry whose fingerprint matches.
        """
        wanted = self.fingerprint(footnotes)
        candidates = [
            entry
            for entry in self._data["documents"].values()
            if isinstance(entry, dict) and entry.get("fingerprint") == wanted
        ]
        if not candidates:
            return None
        return max(candidates, key=lambda e: str(e.get("updated", "")))