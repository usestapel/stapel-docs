"""Keyset pages for the two workspace listings (``GET /documents``,
``GET /folders``).

Both ride stapel-core's :class:`AnchorPagination` with its tie-safe anchor
(``<value>~<id>``): a page boundary that falls inside a run of rows sharing
one timestamp (a bulk import) or one name (the same folder name under two
parents) neither skips nor repeats a row, and a row inserted between two
page reads does not shift the next page.

Paging is opt-in per request: the listing answers its envelope only when
``limit`` is present. Without it the answer stays the bare array of the
first :data:`LIST_DEFAULT_LIMIT` rows that existing clients read, and the
``X-Docs-Has-More`` header says whether rows were left out.
"""
from stapel_core.django.api.pagination import AnchorPagination, CreatedAtAnchorPagination

#: Rows in the bare (unpaged) answer, and the largest page ``limit`` may ask.
LIST_DEFAULT_LIMIT = 200
LIST_MAX_LIMIT = 200

#: Response header on the bare answer: ``true`` when rows past
#: :data:`LIST_DEFAULT_LIMIT` exist and were left out, else ``false``.
HAS_MORE_HEADER = "X-Docs-Has-More"


class DocumentPagination(CreatedAtAnchorPagination):
    """Documents newest first on ``(created_at, id)``."""

    page_size = LIST_DEFAULT_LIMIT
    max_page_size = LIST_MAX_LIMIT


class FolderPagination(AnchorPagination):
    """Folders by name on ``(name, id)``, the order the bare listing uses."""

    anchor_field = "name"
    ordering = "name"
    tie_safe = True
    page_size = LIST_DEFAULT_LIMIT
    max_page_size = LIST_MAX_LIMIT


__all__ = [
    "LIST_DEFAULT_LIMIT",
    "LIST_MAX_LIMIT",
    "HAS_MORE_HEADER",
    "DocumentPagination",
    "FolderPagination",
]
