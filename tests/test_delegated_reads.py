"""Delegated (read-only) principals: what the library guarantees on its own.

stapel-core admits a delegated token (``token_type: "delegated"``) for GET
and HEAD on the paths a host allowlists, and nothing else. These tests send
REAL delegated tokens through core's admission (``JWTCookieAuthentication``
-> ``delegation.admit``), never a mocked flag, and pin what core cannot see:

* a delegated read leaves no trace (no recents row, no write of any kind);
* ``authorize`` admits a delegated principal by the workspace baseline only
  — whitelist grants and links are never consulted for it;
* only ``text/*`` bodies are served to it, and every service that hands out
  more than text (presigned URLs, thumbnails, archive members, exports,
  revision bodies) refuses inside a delegated read even when a host view
  reaches it.

Each control has its first-party twin in the same test, so a test that is
green because the request was refused for an unrelated reason cannot pass.
"""
import uuid
from datetime import timedelta

import pytest
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import path
from django.utils import timezone

from stapel_docs import archives, services
from stapel_docs.authz import (
    ALLOW,
    DENY,
    Principal,
    authorize,
    check_share_capability,
    delegated_read_active,
    delegated_read_scope,
    granted_level,
)
from stapel_core.testing import delegated_context
from stapel_docs.conftest import DELEGATED_EVERYTHING_RULES
from stapel_docs.exporters import get_exporter
from stapel_docs.models import Document, DocumentAccess, DocumentLink, RecentEntry
from stapel_docs.storage import get_storage
from stapel_docs.views import DocumentDownloadView

pytestmark = pytest.mark.django_db

API = "/docs/api/v1"
WRITE_PREFIXES = ("INSERT", "UPDATE", "DELETE", "REPLACE", "MERGE", "TRUNCATE")


def _writes(captured) -> list:
    return [
        q["sql"]
        for q in captured.captured_queries
        if q["sql"].lstrip().upper().startswith(WRITE_PREFIXES)
    ]


@pytest.fixture(autouse=True)
def _media_root(tmp_path):
    with override_settings(MEDIA_ROOT=str(tmp_path)):
        yield


def _user(name="u"):
    from django.contrib.auth import get_user_model

    return get_user_model().objects.create(username=f"{name}-{uuid.uuid4().hex[:8]}")


@pytest.fixture
def user(db):
    return _user("reader")


@pytest.fixture
def workspace_id():
    return uuid.uuid4()


@pytest.fixture
def actor(api_client, user, grant_capabilities, workspace_id):
    """The same user, first-party (a session the app holds)."""
    api_client.force_authenticate(user=user)
    grant_capabilities(workspace_id, user.pk)
    return api_client


@pytest.fixture
def delegated(delegated_client, user, actor):
    """The same user, through a delegated token (an application reading for
    them). ``actor`` first, so the membership is granted."""
    return delegated_client(user)


def _md(actor, workspace_id, title="Notes", body="# hello\n\nworld"):
    resp = actor.post(
        f"{API}/documents",
        {"workspace_id": str(workspace_id), "type": "md", "title": title, "body": body},
        format="json",
    )
    assert resp.status_code == 201, resp.content
    return resp.json()


def _upload(actor, workspace_id, payload: bytes, mime: str, title: str):
    resp = actor.post(
        f"{API}/uploads",
        {"workspace_id": str(workspace_id), "title": title, "mime_type": mime},
        format="json",
    )
    assert resp.status_code == 201, resp.content
    ticket = resp.json()
    get_storage().put_bytes(ticket["key"], payload, content_type=mime)
    resp = actor.post(f"{API}/uploads/{ticket['upload_id']}/finalize")
    assert resp.status_code == 200, resp.content
    return resp.json()


# ─────────────────────────────────────────────────────────────────────
# K1a — a delegated read leaves no trace
# ─────────────────────────────────────────────────────────────────────


class TestDelegatedReadWritesNothing:
    def test_delegated_content_read_writes_nothing(self, actor, delegated, workspace_id):
        doc = _md(actor, workspace_id)
        RecentEntry.objects.all().delete()

        with CaptureQueriesContext(connection) as captured:
            resp = delegated.get(f"{API}/documents/{doc['id']}/content")
        assert resp.status_code == 200, resp.content
        assert resp.content == b"# hello\n\nworld"
        assert _writes(captured) == []
        assert RecentEntry.objects.count() == 0

        # The first-party twin of the same GET does write: the control is
        # what made the difference, not a refusal or an empty body.
        with CaptureQueriesContext(connection) as captured:
            resp = actor.get(f"{API}/documents/{doc['id']}/content")
        assert resp.status_code == 200
        assert _writes(captured), "the first-party read records a recent"
        assert RecentEntry.objects.count() == 1

    @pytest.mark.parametrize("method", ["get", "head"])
    def test_every_allowlisted_read_writes_nothing(
        self, actor, delegated, workspace_id, method
    ):
        doc = _md(actor, workspace_id, title="Weekly sync")
        folder = actor.post(
            f"{API}/folders",
            {"workspace_id": str(workspace_id), "name": "Meetings"},
            format="json",
        ).json()
        ws = str(workspace_id)
        reads = [
            (f"{API}/documents", {"workspace_id": ws}),
            (f"{API}/documents", {"workspace_id": ws, "limit": 1}),
            (f"{API}/documents/{doc['id']}", {}),
            (f"{API}/documents/{doc['id']}/content", {}),
            (f"{API}/folders", {"workspace_id": ws}),
            (f"{API}/folders", {"workspace_id": ws, "limit": 1}),
            (f"{API}/search", {"workspace_id": ws, "q": "e"}),
        ]
        assert folder["id"]
        for url, params in reads:
            with CaptureQueriesContext(connection) as captured:
                resp = getattr(delegated, method)(url, params)
            assert resp.status_code == 200, (url, resp.status_code, resp.content)
            assert _writes(captured) == [], (url, _writes(captured))
        assert RecentEntry.objects.count() == 0

    def test_stars_are_still_annotated_for_a_delegated_read(
        self, actor, delegated, workspace_id
    ):
        """A star is a read of the user's own bookmark; the envelope keeps it."""
        doc = _md(actor, workspace_id)
        assert actor.post(f"{API}/documents/{doc['id']}/star").status_code == 204
        resp = delegated.get(f"{API}/documents/{doc['id']}")
        assert resp.status_code == 200
        assert resp.json()["is_starred"] is True

    def test_the_scope_is_reset_after_the_request(self, actor, delegated, workspace_id):
        doc = _md(actor, workspace_id)
        assert delegated.get(f"{API}/documents/{doc['id']}/content").status_code == 200
        assert delegated_read_active() is False
        # ...and the next first-party read on this thread records again.
        RecentEntry.objects.all().delete()
        actor.get(f"{API}/documents/{doc['id']}/content")
        assert RecentEntry.objects.count() == 1


# ─────────────────────────────────────────────────────────────────────
# K1b — the workspace baseline only
# ─────────────────────────────────────────────────────────────────────


BOTH_MODES = {"SHARING": {"MODES": ["whitelist", "link"], "LINK": {"ANONYMOUS": False}}}


class TestDelegatedIgnoresGrants:
    @pytest.fixture
    def outsider(self, db):
        """A real account with NO membership of the document's workspace."""
        return _user("outsider")

    def test_delegated_ignores_grants(
        self, actor, user, outsider, workspace_id, delegated_client
    ):
        doc = _md(actor, workspace_id)
        document = Document.objects.get(pk=doc["id"])
        DocumentAccess.objects.create(
            document=document,
            workspace_id=document.workspace_id,
            subject_kind=DocumentAccess.SUBJECT_USER,
            user_id=outsider.pk,
            level="view",
            granted_by=user,
        )
        from rest_framework.test import APIClient

        first_party = APIClient()
        first_party.force_authenticate(user=outsider)
        delegated = delegated_client(outsider)
        with override_settings(STAPEL_DOCS=BOTH_MODES):
            for suffix in ("", "/content"):
                url = f"{API}/documents/{doc['id']}{suffix}"
                assert first_party.get(url).status_code == 200, url
                resp = delegated.get(url)
                assert resp.status_code == 403, (url, resp.content)
                assert resp.json()["localizable_error"] == "error.403.docs_forbidden"

    def test_a_member_is_still_admitted_by_the_baseline(
        self, actor, delegated, workspace_id
    ):
        doc = _md(actor, workspace_id)
        with override_settings(STAPEL_DOCS=BOTH_MODES):
            assert delegated.get(f"{API}/documents/{doc['id']}").status_code == 200

    def test_authorize_skips_every_grant_source(self, actor, user, outsider, workspace_id):
        doc = Document.objects.get(pk=_md(actor, workspace_id)["id"])
        DocumentAccess.objects.create(
            document=doc,
            workspace_id=doc.workspace_id,
            subject_kind=DocumentAccess.SUBJECT_USER,
            user_id=outsider.pk,
            level="edit",
            granted_by=user,
        )
        link = DocumentLink.objects.create(
            document=doc,
            workspace_id=doc.workspace_id,
            token="t-" + uuid.uuid4().hex,
            level="view",
            created_by=user,
            expires_at=timezone.now() + timedelta(days=30),
        )
        with override_settings(STAPEL_DOCS=BOTH_MODES):
            for token in (None, link.token):
                plain = Principal(user_id=outsider.pk, link_token=token)
                delegated = Principal(user_id=outsider.pk, link_token=token, delegated=True)
                assert authorize(
                    workspace_id=doc.workspace_id, principal=plain, action="view", document=doc
                ) == ALLOW
                assert authorize(
                    workspace_id=doc.workspace_id,
                    principal=delegated,
                    action="view",
                    document=doc,
                ) == DENY
                assert granted_level(
                    workspace_id=doc.workspace_id, principal=delegated, document=doc
                ) == (None, False)

    def test_a_delegated_principal_holds_no_share_mandate(self, actor, user, workspace_id):
        plain = Principal(user_id=user.pk)
        delegated = Principal(user_id=user.pk, delegated=True)
        for cap in ("docs.share.whitelist", "docs.share.link"):
            assert check_share_capability(
                workspace_id=workspace_id, principal=plain, capability=cap
            ) == ALLOW
            assert check_share_capability(
                workspace_id=workspace_id, principal=delegated, capability=cap
            ) == DENY

    def test_principal_from_a_real_delegated_request(self, actor, delegated, workspace_id):
        """The flag comes from core's admission, read in Principal.from_request."""
        seen = []
        original = Principal.from_request.__func__

        def _spy(cls, request, **kwargs):
            principal = original(cls, request, **kwargs)
            seen.append(principal.delegated)
            return principal

        doc = _md(actor, workspace_id)
        import unittest.mock as mock

        with mock.patch.object(Principal, "from_request", classmethod(_spy)):
            assert delegated.get(f"{API}/documents/{doc['id']}").status_code == 200
            assert actor.get(f"{API}/documents/{doc['id']}").status_code == 200
        assert seen == [True, False]


# ─────────────────────────────────────────────────────────────────────
# K1c — text bodies only; nothing that outlives the token
# ─────────────────────────────────────────────────────────────────────


class TestDelegatedContent:
    def test_delegated_binary_content_refused(self, actor, delegated, workspace_id):
        pdf = _upload(actor, workspace_id, b"%PDF-1.4\n%binary\n", "application/pdf", "a.pdf")
        md = _md(actor, workspace_id)

        resp = delegated.get(f"{API}/documents/{pdf['id']}/content")
        assert resp.status_code == 403, resp.content
        assert resp.json()["localizable_error"] == "error.403.docs_delegated_content"
        # First-party: the same body is served.
        assert actor.get(f"{API}/documents/{pdf['id']}/content").status_code == 200

        resp = delegated.get(f"{API}/documents/{md['id']}/content")
        assert resp.status_code == 200
        assert resp["Content-Type"] == "text/markdown; charset=utf-8"
        assert resp["ETag"] == f'"{md["head_seq"]}"'

    def test_yjs_state_is_refused(self, actor, delegated, workspace_id):
        """A yjs-codec body is served as application/octet-stream: binary."""
        from stapel_docs.doc_types import get_doc_types

        assert "ymd" in get_doc_types(), "the [crdt] extra is part of the test install"
        resp = actor.post(
            f"{API}/documents",
            {"workspace_id": str(workspace_id), "type": "ymd", "title": "Live"},
            format="json",
        )
        assert resp.status_code == 201, resp.content
        doc_id = resp.json()["id"]
        assert actor.get(f"{API}/documents/{doc_id}/content")["Content-Type"] == (
            "application/octet-stream"
        )
        resp = delegated.get(f"{API}/documents/{doc_id}/content")
        assert resp.status_code == 403
        assert resp.json()["localizable_error"] == "error.403.docs_delegated_content"

    def test_a_text_upload_is_served(self, actor, delegated, workspace_id):
        doc = _upload(actor, workspace_id, b"plain words", "text/plain", "a.txt")
        resp = delegated.get(f"{API}/documents/{doc['id']}/content")
        assert resp.status_code == 200
        assert resp.content == b"plain words"

    def test_range_is_honoured(self, actor, delegated, workspace_id):
        doc = _md(actor, workspace_id, body="0123456789")
        resp = delegated.get(f"{API}/documents/{doc['id']}/content", HTTP_RANGE="bytes=2-5")
        assert resp.status_code == 206
        assert resp.content == b"2345"
        assert resp["Content-Range"] == "bytes 2-5/10"
        resp = delegated.get(f"{API}/documents/{doc['id']}/content", HTTP_RANGE="bytes=50-")
        assert resp.status_code == 416

    def test_the_refusal_is_decided_before_any_byte_is_read(
        self, actor, delegated, workspace_id, monkeypatch
    ):
        pdf = _upload(actor, workspace_id, b"%PDF-1.4\n", "application/pdf", "b.pdf")
        backend = get_storage()

        def _explode(*args, **kwargs):  # pragma: no cover — must not be called
            raise AssertionError("bytes fetched for a refused delegated read")

        monkeypatch.setattr(type(backend), "get_bytes", _explode)
        assert delegated.get(f"{API}/documents/{pdf['id']}/content").status_code == 403


class TestServiceGuardsInsideADelegatedRead:
    """The second wall: services that hand out more than text refuse inside
    a delegated read, whichever view reached them."""

    def _assert_refused(self, call):
        with delegated_context():
            with pytest.raises(services.DocsError) as exc:
                call()
        assert exc.value.status == 403
        assert exc.value.error_key == "error.403.delegation_scope"

    def test_download_url(self, actor, workspace_id):
        doc = Document.objects.get(pk=_md(actor, workspace_id)["id"])
        with override_settings(STAPEL_DOCS={"ALLOW_UNEXPIRING_DOWNLOAD_URLS": True}):
            assert services.download_url(doc.snapshot_key)
            self._assert_refused(lambda: services.download_url(doc.snapshot_key))
            self._assert_refused(lambda: services.document_download_url(doc, user=None))

    def test_thumbnail(self, actor, workspace_id):
        doc = Document.objects.get(pk=_md(actor, workspace_id)["id"])
        self._assert_refused(lambda: services.get_thumbnail(doc, 160))

    def test_revision_content(self, actor, workspace_id):
        doc = Document.objects.get(pk=_md(actor, workspace_id)["id"])
        revision = doc.revisions.first()
        assert services.revision_content(doc, revision)[0] == b"# hello\n\nworld"
        self._assert_refused(lambda: services.revision_content(doc, revision))

    def test_archive(self, actor, workspace_id):
        doc = Document.objects.get(pk=_md(actor, workspace_id)["id"])

        def _open():
            with archives.open_archive(doc):
                pass  # pragma: no cover

        self._assert_refused(_open)

    def test_export(self):
        assert get_exporter("md") is not None
        self._assert_refused(lambda: get_exporter("md"))

    def test_read_content_of_text_is_served_and_leaves_no_recent(
        self, actor, user, workspace_id
    ):
        doc = Document.objects.get(pk=_md(actor, workspace_id)["id"])
        RecentEntry.objects.all().delete()
        with delegated_context(user_id=str(user.pk)):
            body, mime, _ = services.read_content(doc, user=user)
        assert body == b"# hello\n\nworld"
        assert mime.startswith("text/markdown")
        assert RecentEntry.objects.count() == 0


class _HostDownloadView(DocumentDownloadView):
    """A host that opted a presigned-URL view into delegated reads."""

    delegated_reads = True


urlpatterns = [
    path(
        "docs/api/v1/documents/<uuid:document_id>/host-download",
        _HostDownloadView.as_view(),
    ),
]


@pytest.mark.urls(__name__)
def test_a_host_view_opted_in_still_mints_no_url(actor, user, delegated_client, workspace_id):
    """Allowlisted too broadly AND opted in by the host: the service refuses."""
    # This module's urlconf mounts only the host view; create through services.
    doc = services.create_document(
        workspace_id=workspace_id, type="md", title="n", body="# x", user=user
    )
    delegated = delegated_client(user, rules=DELEGATED_EVERYTHING_RULES)
    with override_settings(STAPEL_DOCS={"ALLOW_UNEXPIRING_DOWNLOAD_URLS": True}):
        url = f"{API}/documents/{doc.pk}/host-download"
        assert actor.get(url).status_code == 200
        RecentEntry.objects.all().delete()
        resp = delegated.get(url)
    assert resp.status_code == 403, resp.content
    assert resp.json()["localizable_error"] == "error.403.delegation_scope"
    assert RecentEntry.objects.count() == 0


# ─────────────────────────────────────────────────────────────────────
# The declared content type, parsed strictly
# ─────────────────────────────────────────────────────────────────────

SERVABLE_TYPES = [
    "text/plain",
    "TEXT/PLAIN",
    "text/html",
    "text/csv",
    "text/x-shellscript",
    "text/plain; charset=utf-16",
    " text/plain",
    "\ttext/markdown; charset=utf-8",
]
REFUSED_TYPES = [
    "text/",
    "text/ ",
    "text/;charset=utf-8",
    "text",
    "",
    " ",
    "application/json",
    "application/xml",
    "image/svg+xml",
    "application/pdf",
    "application/octet-stream",
    "text\\plain",
    "message/rfc822",
    "application/x-text",
    "textual/x",
    "text/pl ain",
    "text/plain\r\nX-Injected: 1",
    "text/plain; charset=utf-8\r\nX-Injected: 1",
    "text/plain\x00",
]


@pytest.mark.parametrize("mime", SERVABLE_TYPES)
def test_a_text_type_is_servable(mime):
    from stapel_docs.authz import delegated_body_servable

    assert delegated_body_servable(mime) is True


@pytest.mark.parametrize("mime", REFUSED_TYPES)
def test_anything_else_is_not(mime):
    from stapel_docs.authz import delegated_body_servable

    assert delegated_body_servable(mime) is False


def test_the_declared_type_is_served_without_leading_whitespace(actor, delegated, workspace_id):
    doc = _upload(actor, workspace_id, b"words", "text/plain", "a.txt")
    Document.objects.filter(pk=doc["id"]).update(mime_type="  text/plain")
    resp = delegated.get(f"{API}/documents/{doc['id']}/content")
    assert resp.status_code == 200
    assert resp["Content-Type"] == "text/plain"

    Document.objects.filter(pk=doc["id"]).update(mime_type="text/")
    resp = delegated.get(f"{API}/documents/{doc['id']}/content")
    assert resp.status_code == 403
    assert resp.json()["localizable_error"] == "error.403.docs_delegated_content"


# ─────────────────────────────────────────────────────────────────────
# The guard's own method check, without core in front of it
# ─────────────────────────────────────────────────────────────────────


class _Initial:
    def initial(self, request, *args, **kwargs):
        pass


class TestTheGuardOnItsOwn:
    """Core admits a delegated token for GET/HEAD only; the guard repeats
    the check, so a host that widens core's admission still gets a refusal.
    The request is marked by core's context alone, as a nested in-process
    dispatch inside a delegated request is."""

    def _view(self, *, reads):
        from stapel_docs.views import DelegatedReadGuardMixin

        class _Probe(DelegatedReadGuardMixin, _Initial):
            delegated_reads = reads

        return _Probe()

    @staticmethod
    def _request(method):
        from types import SimpleNamespace

        return SimpleNamespace(method=method, _request=None)

    @pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE", "OPTIONS", "TRACE"])
    def test_an_unsafe_method_is_refused_on_an_opted_in_view(self, method):
        from stapel_core.django.jwt.delegation import DelegationScopeDenied

        view = self._view(reads=True)
        with delegated_context():
            with pytest.raises(DelegationScopeDenied):
                view.initial(self._request(method))
        view.initial(self._request(method))

    @pytest.mark.parametrize("method", ["GET", "HEAD"])
    def test_get_and_head_are_served_on_an_opted_in_view(self, method):
        with delegated_context():
            self._view(reads=True).initial(self._request(method))
            assert delegated_read_active() is True
        assert delegated_read_active() is False

    @pytest.mark.parametrize("method", ["GET", "HEAD"])
    def test_a_view_that_did_not_opt_in_refuses_even_a_get(self, method):
        from stapel_core.django.jwt.delegation import DelegationScopeDenied

        with delegated_context():
            with pytest.raises(DelegationScopeDenied):
                self._view(reads=False).initial(self._request(method))
        self._view(reads=False).initial(self._request(method))


def test_the_deprecated_scope_still_narrows_and_warns(actor, user, workspace_id):
    """``delegated_read_scope()`` is kept for one minor: code that entered it
    to refuse writes is not silently widened."""
    with pytest.warns(DeprecationWarning, match="delegated_context"):
        with delegated_read_scope():
            assert delegated_read_active() is True
            with pytest.raises(services.DocsError) as exc:
                services.create_folder(workspace_id=workspace_id, name="n", user=user)
    assert exc.value.error_key == "error.403.delegation_scope"
    assert delegated_read_active() is False
