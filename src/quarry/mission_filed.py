"""The round memories one sync finds filed, read once per collection."""

from __future__ import annotations

from typing import TYPE_CHECKING, Self, final

from quarry.api import ShowRequest
from quarry.client import HttpError
from quarry.mission_stored import StoredRound

if TYPE_CHECKING:
    from quarry.api import DocumentInfo
    from quarry.client import QuarryClient

_NOT_FOUND = 404


@final
class FiledRounds:
    """The round memories one sync finds filed, listed once per collection.

    A metadata show rescans the whole catalog, so asking per round costs a
    catalog scan per round. One listing of the collection answers every
    round's "is it filed, and is it whole" at once; only a filed round's
    first page is then read. Listings are kept for the life of one sync and
    only after they succeed, so a failed listing is retried by the next round.
    """

    __slots__ = ("_client", "_listings")

    _client: QuarryClient
    _listings: dict[str, dict[str, DocumentInfo]]

    def __new__(cls, client: QuarryClient) -> Self:
        """Start a sync's view of the daemon with nothing listed yet."""
        self = super().__new__(cls)
        self._client = client
        self._listings = {}
        return self

    def lookup(
        self, name: str, collection: str
    ) -> StoredRound | None:  # None: not filed yet — the documented "file it" case
        """Return what *collection* holds under *name*, or ``None`` if nothing.

        The lookup is scoped to *collection* — the same one the remember
        names — so only this worker's memory of the round counts as filed.
        Any daemon failure propagates so the caller records it instead of
        treating the round as filed — except a missing first page of a filing
        the listing reports incomplete: that filing exists under exactly this
        name and lost its first page, so it is returned for repair rather than
        erroring on every sync.
        """
        if (info := self._listing(collection).get(name)) is None:
            return None
        complete = info.indexed_pages >= info.total_pages
        return self._first_page(self._client, name, collection, complete=complete)

    @staticmethod
    def _first_page(
        client: QuarryClient, name: str, collection: str, *, complete: bool
    ) -> StoredRound:
        """Read the first page of a filing the listing names."""
        try:
            page = client.show_page(
                ShowRequest(document=name, collection=collection, page=1)
            )
        except HttpError as exc:
            if complete or exc.status != _NOT_FOUND:
                raise
            return StoredRound.lost()
        return StoredRound(page.text, complete=complete)

    def _listing(self, collection: str) -> dict[str, DocumentInfo]:
        if (listing := self._listings.get(collection)) is None:
            documents = self._client.list_documents(collection).documents
            listing = {
                doc.document_name: doc
                for doc in documents
                if doc.collection == collection
            }
            self._listings[collection] = listing
        return listing
