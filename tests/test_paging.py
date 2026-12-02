"""Listing pages: ``limit`` + ``anchor`` on ``GET /documents`` and ``GET /folders``.

Both listings were silently capped at 200 rows. Pinned here:

* without ``limit`` the answer is the bare array it always was, still capped
  at 200, and the truncation is now visible (``X-Docs-Has-More``);
* with ``limit`` (1-200) the answer is stapel-core's anchor envelope
  (``items``, ``next_anchor``, ``prev_anchor``, ``has_next``, ``has_prev``,
  ``count``), keyset-paged on ``(created_at, id)`` newest first for
  documents and ``(name, id)`` for folders, tie-safe: rows sharing one
  timestamp are neither skipped nor repeated at a page boundary, and an
  insert between two page reads does not shift the next page;
* a hostile ``limit``/``anchor``/``direction`` is a 400, never a 500.
"""
import uuid
from datetime import datetime, timedelta, timezone as dt_timezone

import pytest
from django.test import override_settings

from stapel_docs.models import Document, Folder

pytestmark = pytest.mark.django_db

API = "/docs/api/v1"
HAS_MORE = "X-Docs-Has-More"


@pytest.fixture(autouse=True)
def _media_root(tmp_path):
    with override_settings(MEDIA_ROOT=str(tmp_path)):
        yield


@pytest.fixture
def user(db):
    from django.contrib.auth import get_user_model

    return get_user_model().objects.create(username=f"p-{uuid.uuid4().hex[:8]}")


@pytest.fixture
def workspace_id():
    return uuid.uuid4()


@pytest.fixture
def actor(api_client, user, grant_capabilities, workspace_id):
    api_client.force_authenticate(user=user)
    grant_capabilities(workspace_id, user.pk)
    return api_client


BASE = datetime(2026, 11, 1, 12, 0, 0, tzinfo=dt_timezone.utc)


def _documents(workspace_id, n, *, same_timestamp_every=1):
    """*n* documents; every *same_timestamp_every* consecutive rows share one
    created_at. ``auto_now_add`` overwrites the value on insert, so the
    timestamps are set by an UPDATE afterwards."""
    rows = Document.objects.bulk_create(
        Document(workspace_id=workspace_id, type="md", title=f"doc {i:04d}")
        for i in range(n)
    )
    for i, row in enumerate(rows):
        row.created_at = BASE + timedelta(seconds=i // same_timestamp_every)
        Document.objects.filter(pk=row.pk).update(created_at=row.created_at)
    assert Document.objects.filter(workspace_id=workspace_id).values("created_at").distinct().count() == (
        (n + same_timestamp_every - 1) // same_timestamp_every
    )
    return rows


def _walk(actor, url, params, limit):
    ids, pages, anchor = [], 0, None
    while True:
        query = dict(params, limit=limit)
        if anchor is not None:
            query["anchor"] = anchor
        resp = actor.get(url, query)
        assert resp.status_code == 200, resp.content
        body = resp.json()
        assert set(body) == {"items", "next_anchor", "prev_anchor", "has_next", "has_prev", "count"}
        assert body["count"] == len(body["items"])
        pages += 1
        ids.extend(item["id"] for item in body["items"])
        if not body["has_next"]:
            assert body["next_anchor"] is None
            return ids, pages
        assert isinstance(body["next_anchor"], str) and body["next_anchor"]
        anchor = body["next_anchor"]
        assert pages < 100, "paging does not terminate"


class TestDocumentsPaging:
    def test_documents_paging(self, actor, workspace_id):
        _documents(workspace_id, 205)
        ids, pages = _walk(actor, f"{API}/documents", {"workspace_id": str(workspace_id)}, 100)
        assert pages == 3
        assert len(ids) == len(set(ids)) == 205
        expected = list(
            Document.objects.filter(workspace_id=workspace_id)
            .order_by("-created_at", "-id")
            .values_list("id", flat=True)
        )
        assert ids == [str(i) for i in expected]

    def test_equal_timestamps_across_a_page_boundary(self, actor, workspace_id):
        """Ten rows on one timestamp, pages of three: the boundary falls
        inside the tie every time."""
        _documents(workspace_id, 10, same_timestamp_every=10)
        ids, pages = _walk(actor, f"{API}/documents", {"workspace_id": str(workspace_id)}, 3)
        assert pages == 4
        assert sorted(ids) == sorted(
            str(i) for i in Document.objects.filter(workspace_id=workspace_id).values_list("id", flat=True)
        )
        assert len(ids) == len(set(ids)) == 10

    def test_the_bare_array_is_in_the_paged_order_across_a_tie(self, actor, workspace_id):
        """One timestamp for every row: only the id tiebreak orders them,
        and the bare array must agree with the pages row for row."""
        _documents(workspace_id, 12, same_timestamp_every=12)
        bare = actor.get(f"{API}/documents", {"workspace_id": str(workspace_id)}).json()
        paged, _ = _walk(actor, f"{API}/documents", {"workspace_id": str(workspace_id)}, 5)
        assert [d["id"] for d in bare] == paged

    def test_an_insert_between_pages_does_not_shift_the_next_page(self, actor, workspace_id):
        _documents(workspace_id, 6)
        first = actor.get(
            f"{API}/documents", {"workspace_id": str(workspace_id), "limit": 3}
        ).json()
        expected_second = actor.get(
            f"{API}/documents",
            {"workspace_id": str(workspace_id), "limit": 3, "anchor": first["next_anchor"]},
        ).json()["items"]
        # A newer document lands at the head of the list between two reads.
        Document.objects.create(workspace_id=workspace_id, type="md", title="late")
        second = actor.get(
            f"{API}/documents",
            {"workspace_id": str(workspace_id), "limit": 3, "anchor": first["next_anchor"]},
        ).json()
        assert [d["id"] for d in second["items"]] == [d["id"] for d in expected_second]
        assert second["has_prev"] is True

    def test_filters_apply_to_pages(self, actor, workspace_id):
        _documents(workspace_id, 4)
        Document.objects.filter(title="doc 0001").update(title="special one")
        body = actor.get(
            f"{API}/documents", {"workspace_id": str(workspace_id), "limit": 10, "q": "special"}
        ).json()
        assert [d["title"] for d in body["items"]] == ["special one"]
        assert body["has_next"] is False

    def test_trashed_and_pending_rows_are_not_paged(self, actor, workspace_id):
        rows = _documents(workspace_id, 3)
        Document.objects.filter(pk=rows[0].pk).update(deleted_at=BASE)
        Document.objects.filter(pk=rows[1].pk).update(metadata={"upload_pending": True})
        ids, _ = _walk(actor, f"{API}/documents", {"workspace_id": str(workspace_id)}, 1)
        assert ids == [str(rows[2].pk)]

    def test_without_limit_the_bare_array_is_unchanged_and_truncation_is_visible(
        self, actor, workspace_id
    ):
        _documents(workspace_id, 201)
        resp = actor.get(f"{API}/documents", {"workspace_id": str(workspace_id)})
        assert resp.status_code == 200
        body = resp.json()
        assert isinstance(body, list) and len(body) == 200
        assert resp[HAS_MORE] == "true"
        # Newest first, the order the app always got.
        assert body[0]["title"] == "doc 0200"

        Document.objects.filter(title="doc 0000").delete()
        resp = actor.get(f"{API}/documents", {"workspace_id": str(workspace_id)})
        assert len(resp.json()) == 200
        assert resp[HAS_MORE] == "false"


class TestFoldersPaging:
    def test_folders_paging_by_name(self, actor, workspace_id):
        names = [f"f{i:03d}" for i in range(7)]
        for name in reversed(names):
            Folder.objects.create(workspace_id=workspace_id, name=name)
        ids, pages = _walk(actor, f"{API}/folders", {"workspace_id": str(workspace_id)}, 3)
        assert pages == 3
        got = [Folder.objects.get(pk=i).name for i in ids]
        assert got == names

    def test_equal_names_in_different_parents_across_a_boundary(self, actor, workspace_id):
        parents = [Folder.objects.create(workspace_id=workspace_id, name=f"p{i}") for i in range(5)]
        for parent in parents:
            Folder.objects.create(workspace_id=workspace_id, name="same", parent=parent)
        ids, _ = _walk(actor, f"{API}/folders", {"workspace_id": str(workspace_id)}, 2)
        assert len(ids) == len(set(ids)) == 10

    def test_parent_filter_applies(self, actor, workspace_id):
        parent = Folder.objects.create(workspace_id=workspace_id, name="root")
        child = Folder.objects.create(workspace_id=workspace_id, name="child", parent=parent)
        body = actor.get(
            f"{API}/folders",
            {"workspace_id": str(workspace_id), "parent_id": str(parent.pk), "limit": 5},
        ).json()
        assert [f["id"] for f in body["items"]] == [str(child.pk)]

    def test_the_bare_array_is_in_the_paged_order_across_a_tie(self, actor, workspace_id):
        for _ in range(7):
            Folder.objects.create(workspace_id=workspace_id, name="same", parent=Folder.objects.create(
                workspace_id=workspace_id, name=f"p-{uuid.uuid4().hex[:6]}"
            ))
        bare = actor.get(f"{API}/folders", {"workspace_id": str(workspace_id)}).json()
        paged, _ = _walk(actor, f"{API}/folders", {"workspace_id": str(workspace_id)}, 3)
        assert [f["id"] for f in bare] == paged

    def test_without_limit_the_bare_array_and_the_header(self, actor, workspace_id):
        Folder.objects.create(workspace_id=workspace_id, name="only")
        resp = actor.get(f"{API}/folders", {"workspace_id": str(workspace_id)})
        assert isinstance(resp.json(), list) and len(resp.json()) == 1
        assert resp[HAS_MORE] == "false"


HOSTILE_LIMITS = ["0", "-1", "201", "abc", "1.5", "5.0", "1e2", " ", "9" * 40, "0x10"]
#: Malformed for a timestamp anchor: 400 on every database.
MALFORMED_ANCHORS = [
    "not-a-date",
    "~",
    "~" + str(uuid.uuid4()),
    "2026-11-01T12:00:00+00:00~not-a-uuid",
    "2026-13-45T99:00:00",
    "99999-01-01T00:00:00",
    "\x00",
    "a\x00b~" + str(uuid.uuid4()),
    "x" * 600,
]
#: Well-formed timestamps at the edge of Python's datetime range. Moving
#: them to UTC overflows in Python (SQLite's adapter does that: 400);
#: PostgreSQL's adapter sends the offset as is and the server compares
#: them (200, an empty or full page). Never a 500 on either.
EDGE_ANCHORS = [
    "0001-01-01T00:00:00+14:00",
    "0001-01-01T00:00:00+14:00~" + str(uuid.uuid4()),
    "9999-12-31T23:59:59-14:00",
    "9999-12-31T23:59:59-14:00~" + str(uuid.uuid4()),
]
HOSTILE_ANCHORS = MALFORMED_ANCHORS + EDGE_ANCHORS


@pytest.mark.parametrize("url", [f"{API}/documents", f"{API}/folders"])
class TestHostileParameters:
    def test_hostile_limit_is_400(self, actor, workspace_id, url):
        _documents(workspace_id, 2)
        for limit in HOSTILE_LIMITS:
            resp = actor.get(url, {"workspace_id": str(workspace_id), "limit": limit})
            assert resp.status_code == 400, (limit, resp.status_code, resp.content[:200])

    def test_hostile_anchor_is_400_never_500(self, actor, workspace_id, url):
        _documents(workspace_id, 2)
        Folder.objects.create(workspace_id=workspace_id, name="f")
        for anchor in HOSTILE_ANCHORS:
            resp = actor.get(
                url, {"workspace_id": str(workspace_id), "limit": 5, "anchor": anchor}
            )
            assert resp.status_code in (200, 400), (anchor, resp.status_code, resp.content[:200])
            if url.endswith("documents") and anchor in MALFORMED_ANCHORS:
                assert resp.status_code == 400, (anchor, resp.content[:200])

    def test_anchor_without_limit_is_400(self, actor, workspace_id, url):
        resp = actor.get(url, {"workspace_id": str(workspace_id), "anchor": "x"})
        assert resp.status_code == 400
        assert resp.json()["localizable_error"] == "error.400.field.required"
        assert resp.json()["params"]["field"] == "limit"

    def test_the_limit_range_is_exactly_one_to_the_maximum(self, actor, workspace_id, url):
        from stapel_docs.pagination import LIST_MAX_LIMIT

        assert LIST_MAX_LIMIT == 200
        for limit in ("1", "9", "10", "99", "100", "199", "200"):
            resp = actor.get(url, {"workspace_id": str(workspace_id), "limit": limit})
            assert resp.status_code == 200, limit
            assert set(resp.json()) >= {"items", "has_next"}

    def test_an_empty_parameter_is_absent(self, actor, workspace_id, url):
        """DRF's query-parameter convention, same as every other optional
        parameter here: ``limit=`` is no limit (the bare array)."""
        resp = actor.get(url, {"workspace_id": str(workspace_id), "limit": "", "direction": ""})
        assert resp.status_code == 200
        assert isinstance(resp.json(), list)

    def test_direction_other_than_next_or_prev_is_400(self, actor, workspace_id, url):
        for direction in ("center", "sideways"):
            resp = actor.get(
                url, {"workspace_id": str(workspace_id), "limit": 5, "direction": direction}
            )
            assert resp.status_code == 400, direction


def test_the_listing_orders_are_indexed():
    """Each paged ordering has a composite index led by the workspace."""
    def fields(model):
        return {tuple(index.fields) for index in model._meta.indexes}

    assert ("workspace_id", "-created_at", "-id") in fields(Document)
    assert ("workspace_id", "name", "id") in fields(Folder)


def test_the_models_and_the_migrations_agree():
    from django.apps import apps
    from django.db.migrations.autodetector import MigrationAutodetector
    from django.db.migrations.loader import MigrationLoader
    from django.db.migrations.state import ProjectState
    from django.test import override_settings

    with override_settings(MIGRATION_MODULES={}):
        loader = MigrationLoader(None, ignore_no_migrations=True)
        changes = MigrationAutodetector(
            loader.project_state(), ProjectState.from_apps(apps)
        ).changes(graph=loader.graph, trim_to_apps={"docs"})
    assert "docs" not in changes, [op for m in changes.get("docs", []) for op in m.operations]


def test_the_bare_listings_order_with_the_id_tiebreak():
    """The tie test above cannot see a dropped tiebreak once the database
    reads ties in index order (the listing index ends with the id), so the
    ordering itself is pinned: the same key the paginator pages on."""
    from stapel_docs import services

    workspace_id = uuid.uuid4()
    assert services.list_documents(workspace_id).query.order_by == ("-created_at", "-pk")
    assert services.list_documents(workspace_id, limit=None).query.order_by == (
        "-created_at", "-pk",
    )
    assert services.list_folders(workspace_id).query.order_by == ("name", "pk")
