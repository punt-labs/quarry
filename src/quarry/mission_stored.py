"""What the daemon already holds for one mission round's memory."""

from __future__ import annotations

from typing import TYPE_CHECKING, Self, final

from quarry.api import ShowRequest
from quarry.client import HttpError
from quarry.scrub import scrub

if TYPE_CHECKING:
    from quarry.api import RememberRequest
    from quarry.client import QuarryClient

_NOT_FOUND = 404


@final
class StoredRound:
    """A filed round's stored text, read back page by page.

    The daemon splits markdown into one page per heading and scrubs the body
    on write, so the stored text is never byte-equal to the request. Both
    sides are compared with whitespace collapsed, and the request is scrubbed
    the same way the daemon scrubbed it, so an unchanged round reads as
    current and a re-run files nothing.
    """

    __slots__ = ("_text",)

    _text: str

    def __new__(cls, text: str) -> Self:
        """Hold the stored pages joined in page order."""
        self = super().__new__(cls)
        self._text = text
        return self

    @classmethod
    def read(
        cls, client: QuarryClient, name: str, collection: str
    ) -> Self | None:  # None: not filed yet (404) — the documented "file it" case
        """Return what *collection* holds under *name*, or ``None`` if nothing.

        The lookup is scoped to *collection* — the same one the remember names —
        so only this worker's memory of the round counts as filed. Any failure
        other than a 404 propagates so the caller records it instead of
        treating the round as filed.
        """
        try:
            info = client.show_document(
                ShowRequest(document=name, collection=collection)
            )
        except HttpError as exc:
            if exc.status == _NOT_FOUND:
                return None
            raise
        pages = (
            client.show_page(
                ShowRequest(document=name, collection=collection, page=number)
            ).text
            for number in range(1, info.total_pages + 1)
        )
        return cls("\n".join(pages))

    @property
    def header(self) -> str:
        """Return the stored first line — the round's identity."""
        lines = self._text.lstrip().splitlines()
        return lines[0].strip() if lines else ""

    def holds(self, request: RememberRequest) -> bool:
        """Return whether the stored body is what *request* would file now."""
        scrubbed, _counts = scrub(request.content)
        return self._collapsed(self._text) == self._collapsed(scrubbed)

    @staticmethod
    def _collapsed(text: str) -> str:
        return " ".join(text.split())
