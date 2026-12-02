"""Roster sweep: every route of the library, under a delegated token.

The host decides which paths core admits a delegated token on; the library
decides what its own views do with one. This sweep plays the worst host —
one that allowlisted everything under the mount — and asserts, for EVERY
URL pattern and every method:

* the five read routes (``ROSTER == "read"``) answer GET and HEAD with 200
  and every other method with 403;
* every other route answers 403 (or, for the one signature-authenticated
  route that never looks at a bearer token, a non-2xx) — never a 2xx;
* nothing is written: no INSERT/UPDATE/DELETE reaches the database during
  any of these requests.

The roster is exhaustive by construction: the URL resolver of the library's
root URLconf (and of the contract-emission URLconf) is walked recursively,
through every ``include()``, ``path`` and ``re_path``. A route added anywhere
under them, named or not, fails ``test_every_route_is_classified`` until
someone decides what a delegated request may do with it, and a route whose
view is not a guarded class fails the guard test.
"""
import uuid
from datetime import timedelta

import pytest
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import URLResolver, get_resolver
from django.utils import timezone

from stapel_docs import services
from stapel_docs.conftest import DELEGATED_EVERYTHING_RULES, DELEGATED_READ_RULES
from stapel_docs.models import (
    Document,
    DocumentAccess,
    DocumentLink,
    UploadSession,
)
from stapel_docs.views import DelegatedReadGuardMixin

pytestmark = pytest.mark.django_db

API = "/docs/api/v1"
METHODS = ("get", "head", "post", "put", "patch", "delete", "options")
WRITE_PREFIXES = ("INSERT", "UPDATE", "DELETE", "REPLACE", "MERGE", "TRUNCATE")

#: The URLconfs whose every route is classified: the root a host mounts and
#: the one the contract is emitted from.
URLCONFS = ("stapel_docs.urls", "stapel_docs.codegen_urls")

#: What a delegated request may do on each route, by URL name (a nameless
#: route is keyed by its full route string, so it can only be classified
#: by being written down here).
#:   read    — served for GET/HEAD (the five routes a host may allowlist)
#:   refused — 403 for every method, whatever the host allowlisted
#:   signed  — authenticated by a signature in the URL, not by a bearer
#:             token: the delegated token is never examined and confers
#:             nothing; it answers exactly what an anonymous caller gets
ROSTER = {
    "docs-folders": "read",
    "docs-folder-detail": "refused",
    "docs-folder-restore": "refused",
    "docs-folder-star": "refused",
    "docs-documents": "read",
    "docs-document-detail": "read",
    "docs-document-restore": "refused",
    "docs-document-content": "read",
    "docs-document-download": "refused",
    "docs-document-export": "refused",
    "docs-document-star": "refused",
    "docs-document-archive": "refused",
    "docs-document-archive-entry": "refused",
    "docs-document-thumbnail": "refused",
    "docs-document-access": "refused",
    "docs-document-access-detail": "refused",
    "docs-document-links": "refused",
    "docs-document-link-detail": "refused",
    "docs-document-updates": "refused",
    "docs-revisions": "refused",
    "docs-revision-content": "refused",
    "docs-revision-download": "refused",
    "docs-revision-restore": "refused",
    "docs-shared-document": "refused",
    "docs-shared-content": "refused",
    "docs-shared-download": "refused",
    "docs-shared-archive": "refused",
    "docs-shared-archive-entry": "refused",
    "docs-starred": "refused",
    "docs-recents": "refused",
    "docs-search": "read",
    "docs-trash": "refused",
    "docs-trash-empty": "refused",
    "docs-uploads": "refused",
    "docs-upload-content": "signed",
    "docs-upload-finalize": "refused",
}


def _walk(entries, prefix=""):
    for entry in entries:
        route = prefix + str(entry.pattern)
        if isinstance(entry, URLResolver):
            yield from _walk(entry.url_patterns, route)
        else:
            yield route, entry


def _routes(urlconf="stapel_docs.urls"):
    """(full route, URLPattern) for every leaf under *urlconf*."""
    return list(_walk(get_resolver(urlconf).url_patterns))


def _key(route, pattern) -> str:
    return pattern.name or route


@pytest.mark.parametrize("urlconf", URLCONFS)
def test_every_route_is_classified(urlconf):
    keys = [_key(route, pattern) for route, pattern in _routes(urlconf)]
    assert len(keys) == len(set(keys)), f"duplicate route keys: {sorted(keys)}"
    assert set(keys) == set(ROSTER), (
        "unclassified routes: "
        f"{sorted(set(keys) - set(ROSTER))}; stale roster entries: "
        f"{sorted(set(ROSTER) - set(keys))}"
    )


@pytest.mark.parametrize("urlconf", URLCONFS)
def test_every_view_carries_the_guard_and_opts_in_exactly_the_read_routes(urlconf):
    for route, pattern in _routes(urlconf):
        key = _key(route, pattern)
        view = getattr(pattern.callback, "view_class", None)
        assert view is not None, f"{key}: not a class-based view, so it carries no guard"
        assert issubclass(view, DelegatedReadGuardMixin), key
        expected = ROSTER.get(key) == "read"
        assert view.delegated_reads is expected, (key, view.delegated_reads)


def test_the_read_routes_are_the_five_a_host_allowlists():
    reads = sorted(n for n, kind in ROSTER.items() if kind == "read")
    assert reads == [
        "docs-document-content",
        "docs-document-detail",
        "docs-documents",
        "docs-folders",
        "docs-search",
    ]
    assert len(DELEGATED_READ_RULES) == len(reads)


# ── the sweep ────────────────────────────────────────────────────────


@pytest.fixture(autouse=True)
def _media_root(tmp_path):
    with override_settings(MEDIA_ROOT=str(tmp_path)):
        yield


@pytest.fixture
def world(api_client, grant_capabilities):
    """One of everything a path parameter can name, owned by a member."""
    from django.contrib.auth import get_user_model

    user = get_user_model().objects.create(username=f"m-{uuid.uuid4().hex[:8]}")
    workspace_id = uuid.uuid4()
    grant_capabilities(workspace_id, user.pk)
    folder = services.create_folder(workspace_id=workspace_id, name="Meetings", user=user)
    document = services.create_document(
        workspace_id=workspace_id, type="md", title="Notes", body="# hi",
        folder_id=folder.pk, user=user,
    )
    revision = document.revisions.first()
    access = DocumentAccess.objects.create(
        document=document,
        workspace_id=workspace_id,
        subject_kind=DocumentAccess.SUBJECT_USER,
        user_id=user.pk,
        level="view",
        granted_by=user,
    )
    link = DocumentLink.objects.create(
        document=document,
        workspace_id=workspace_id,
        token="tok-" + uuid.uuid4().hex,
        level="view",
        created_by=user,
        expires_at=timezone.now() + timedelta(days=30),
    )
    api_client.force_authenticate(user=user)
    ticket = api_client.post(
        f"{API}/uploads",
        {"workspace_id": str(workspace_id), "title": "a.txt", "mime_type": "text/plain"},
        format="json",
    )
    assert ticket.status_code == 201, ticket.content
    upload = UploadSession.objects.get(pk=ticket.json()["upload_id"])
    return {
        "user": user,
        "workspace_id": workspace_id,
        "kwargs": {
            "folder_id": folder.pk,
            "document_id": document.pk,
            "revision_id": revision.pk,
            "access_id": access.pk,
            "link_id": link.pk,
            "token": link.token,
            "upload_id": upload.pk,
        },
    }


def _url(route, kwargs) -> str:
    for name, value in kwargs.items():
        for converter in ("uuid", "str"):
            route = route.replace(f"<{converter}:{name}>", str(value))
    assert "<" not in route, f"unfilled path parameter in {route}"
    return f"/docs/{route}"


def _query(name, workspace_id) -> dict:
    query = {"workspace_id": str(workspace_id)}
    if name == "docs-search":
        query["q"] = "n"
    return query


def _row_counts():
    from stapel_docs import models

    return {
        model.__name__: model.objects.count()
        for model in (
            models.Folder,
            models.Document,
            models.DocumentUpdate,
            models.Revision,
            models.Star,
            models.RecentEntry,
            models.Thumbnail,
            models.UploadSession,
            models.DocumentAccess,
            models.DocumentLink,
        )
    }


@pytest.mark.parametrize("route,pattern", _routes(), ids=lambda v: getattr(v, "name", None) or "")
def test_delegated_sweep(route, pattern, world, delegated_client):
    """A host that allowlisted every path: the library still serves only the
    five reads and writes nothing anywhere."""
    client = delegated_client(world["user"], rules=DELEGATED_EVERYTHING_RULES)
    key = _key(route, pattern)
    url = _url(route, world["kwargs"])
    query = _query(key, world["workspace_id"])
    kind = ROSTER[key]
    before = _row_counts()
    link = DocumentLink.objects.get(token=world["kwargs"]["token"])
    for method in METHODS:
        call = getattr(client, method)
        with CaptureQueriesContext(connection) as captured:
            if method in ("get", "head"):
                resp = call(url, query)
            else:
                resp = call(url, {"workspace_id": str(world["workspace_id"])}, format="json")
        writes = [
            q["sql"] for q in captured.captured_queries
            if q["sql"].lstrip().upper().startswith(WRITE_PREFIXES)
        ]
        assert writes == [], (key, method, writes)
        status = resp.status_code
        if kind == "read" and method in ("get", "head"):
            assert status == 200, (key, method, status, resp.content[:200])
        elif kind == "signed":
            # The bearer token is never examined here: whatever it answers is
            # what an anonymous caller gets, and only OPTIONS is not a refusal.
            from rest_framework.test import APIClient

            anonymous = getattr(APIClient(), method)(url)
            assert status == anonymous.status_code, (key, method, status)
            assert status >= 400 or method == "options", (key, method, status)
        else:
            assert status == 403, (key, method, status, resp.content[:200])
            if method != "head":
                assert resp.json()["localizable_error"] == "error.403.delegation_scope", (
                    key, method, resp.content[:200],
                )
    assert _row_counts() == before
    link.refresh_from_db()
    assert link.first_redeemed_at is None


@pytest.mark.parametrize(
    "name", sorted(n for n, kind in ROSTER.items() if kind == "read")
)
def test_the_reads_are_served_under_the_documented_rules(name, world, delegated_client):
    """The five rules MODULE.md tells a host to configure admit exactly the
    five reads (core matches the paths; this pins that the rules fit)."""
    route = next(r for r, p in _routes() if p.name == name)
    client = delegated_client(world["user"], rules=DELEGATED_READ_RULES)
    resp = client.get(_url(route, world["kwargs"]), _query(name, world["workspace_id"]))
    assert resp.status_code == 200, (name, resp.content[:200])


def test_the_documented_rules_refuse_a_neighbour(world, delegated_client):
    client = delegated_client(world["user"], rules=DELEGATED_READ_RULES)
    document_id = world["kwargs"]["document_id"]
    for url in (
        f"{API}/documents/{document_id}/download",
        f"{API}/documents/{document_id}/export",
        f"{API}/documents/{document_id}/revisions",
        f"{API}/documents/{document_id}/access",
        f"{API}/recents",
        f"{API}/shared/x",
    ):
        resp = client.get(url, {"workspace_id": str(world["workspace_id"])})
        assert resp.status_code == 403, url
    assert Document.objects.filter(pk=document_id).exists()
