"""Delegation is core's request-scoped context, not the view the request hit.

stapel-core admits a delegated token at DRF authentication and marks the
whole request (``stapel_core.django.jwt.delegation.is_delegated()``) for
the rest of its life. The library reads that one answer everywhere, so a
write is refused however it is reached:

* a HOST view that does not carry the library's view mixin, served under a
  delegated token on a path the host allowlisted, calls a writing service
  or the comm surface in-process;
* code that runs inside core's delegation scope with no view at all.

And the workspace switch (``connectors_allowed``) is core's lookup: every
read the library serves to a delegated caller goes through it.

Each control has its first-party twin, so a refusal for an unrelated
reason cannot pass for the guard.
"""
import threading
import uuid

import pytest
from django.test import override_settings
from django.urls import path
from rest_framework.views import APIView
from stapel_core.django.api.errors import StapelErrorResponse, StapelResponse
from stapel_core.testing import delegated_context, reset_delegation_context

from stapel_docs import services
from stapel_docs.authz import Principal, delegated_read_active, request_is_delegated
from stapel_docs.conftest import DELEGATED_EVERYTHING_RULES
from stapel_docs.models import Document, Folder, RecentEntry, Star

pytestmark = pytest.mark.django_db

API = "/docs/api/v1"
HOST = "/docs/host"


def _user(name="u"):
    from django.contrib.auth import get_user_model

    return get_user_model().objects.create(username=f"{name}-{uuid.uuid4().hex[:8]}")


# ─────────────────────────────────────────────────────────────────────
# A host's own GET views, without the library mixin in front of them
# ─────────────────────────────────────────────────────────────────────


def _run(call):
    try:
        return StapelResponse(call() or {})
    except services.DocsError as exc:
        return StapelErrorResponse(exc.status, exc.error_key, exc.params)


def _comm_create(workspace_id, user):
    """``docs.create_document`` in-process; the provider's refusal unwrapped."""
    from stapel_core.comm import call
    from stapel_core.comm.exceptions import FunctionCallError

    try:
        return call("docs.create_document", {
            "workspace_id": workspace_id, "type": "md", "title": "c", "body": "# c",
            "actor_id": str(user.pk),
        })
    except FunctionCallError as exc:
        if isinstance(exc.__cause__, services.DocsError):
            raise exc.__cause__ from None
        raise


class _HostWrite(APIView):
    """A host GET that writes: the write hidden in a read."""

    def get(self, request, action):
        ws = request.query_params["workspace_id"]
        user = request.user
        if action == "folder":
            return _run(lambda: {"id": str(services.create_folder(
                workspace_id=ws, name="n", user=user).pk)})
        if action == "document":
            return _run(lambda: {"id": str(services.create_document(
                workspace_id=ws, type="md", title="t", body=b"# t", user=user).pk)})
        if action == "star":
            document = Document.objects.get(pk=request.query_params["document_id"])
            return _run(lambda: services.set_star(document=document, user=user, starred=True) and None)
        if action == "trash":
            document = Document.objects.get(pk=request.query_params["document_id"])
            return _run(lambda: services.trash_document(document))
        if action == "comm":
            return _run(lambda: _comm_create(ws, user))
        raise AssertionError(action)


class _HostRead(APIView):
    """A host GET that hands a document's body to whoever asked."""

    def get(self, request, document_id):
        document = Document.objects.get(pk=document_id)
        try:
            body, mime, _ = services.read_content(document, user=request.user)
        except services.DocsError as exc:
            return StapelErrorResponse(exc.status, exc.error_key, exc.params)
        return StapelResponse({"body": body.decode(), "mime": mime})


urlpatterns = [
    path("docs/host/write/<str:action>", _HostWrite.as_view()),
    path("docs/host/read/<uuid:document_id>", _HostRead.as_view()),
]


@pytest.fixture(autouse=True)
def _media_root(tmp_path):
    with override_settings(MEDIA_ROOT=str(tmp_path)):
        yield


@pytest.fixture
def user(db):
    return _user("reader")


@pytest.fixture
def workspace_id(user, grant_capabilities):
    ws = uuid.uuid4()
    grant_capabilities(ws, user.pk)
    return ws


@pytest.fixture
def first_party(api_client, user):
    api_client.force_authenticate(user=user)
    return api_client


@pytest.fixture
def delegated(delegated_client, user):
    return delegated_client(user, rules=DELEGATED_EVERYTHING_RULES)


def _counts():
    return (
        Folder.objects.count(),
        Document.objects.count(),
        Star.objects.count(),
        Document.objects.filter(deleted_at__isnull=False).count(),
    )


@pytest.mark.urls(__name__)
@pytest.mark.parametrize("action", ["folder", "document", "star", "trash", "comm"])
def test_a_host_view_without_the_mixin_cannot_write(
    action, user, workspace_id, first_party, delegated
):
    query = {"workspace_id": str(workspace_id)}
    if action in ("star", "trash"):
        doc = services.create_document(
            workspace_id=workspace_id, type="md", title="d", body=b"# d", user=user
        )
        query["document_id"] = str(doc.pk)

    before = _counts()
    resp = delegated.get(f"{HOST}/write/{action}", query)
    assert resp.status_code == 403, resp.content
    assert resp.json()["localizable_error"] == "error.403.delegation_scope"
    assert _counts() == before

    resp = first_party.get(f"{HOST}/write/{action}", query)
    assert resp.status_code == 200, resp.content
    assert _counts() != before, "the first-party twin writes"


@pytest.mark.urls(__name__)
def test_a_host_read_without_the_mixin_is_text_only_and_leaves_no_trace(
    user, workspace_id, first_party, delegated
):
    md = services.create_document(
        workspace_id=workspace_id, type="md", title="d", body=b"# d", user=user
    )
    RecentEntry.objects.all().delete()
    resp = delegated.get(f"{HOST}/read/{md.pk}")
    assert resp.status_code == 200, resp.content
    assert resp.json()["body"] == "# d"
    assert RecentEntry.objects.count() == 0

    binary = services.create_document(
        workspace_id=workspace_id, type="ymd", title="y", user=user
    )
    resp = delegated.get(f"{HOST}/read/{binary.pk}")
    assert resp.status_code == 403
    assert resp.json()["localizable_error"] == "error.403.docs_delegated_content"

    assert first_party.get(f"{HOST}/read/{md.pk}").status_code == 200
    assert first_party.get(f"{HOST}/read/{binary.pk}").status_code == 200
    assert RecentEntry.objects.count() == 2


# ─────────────────────────────────────────────────────────────────────
# Core's context, no request at all
# ─────────────────────────────────────────────────────────────────────


def test_the_library_reads_cores_context(user):
    assert delegated_read_active() is False
    with delegated_context(user_id=str(user.pk)):
        assert delegated_read_active() is True
        with pytest.raises(services.DocsError) as exc:
            services.create_folder(workspace_id=uuid.uuid4(), name="n", user=user)
        assert exc.value.status == 403
        assert exc.value.error_key == "error.403.delegation_scope"
    assert delegated_read_active() is False
    assert services.create_folder(workspace_id=uuid.uuid4(), name="n", user=user).pk


def test_the_recent_is_skipped_inside_cores_context(user):
    doc = services.create_document(
        workspace_id=uuid.uuid4(), type="md", title="d", body=b"# d", user=user
    )
    RecentEntry.objects.all().delete()
    with delegated_context(user_id=str(user.pk)):
        services.touch_recent(doc, user)
    assert RecentEntry.objects.count() == 0
    services.touch_recent(doc, user)
    assert RecentEntry.objects.count() == 1


def test_the_principal_is_delegated_by_the_context_alone(user, rf):
    request = rf.get("/")
    request.user = user
    assert Principal.from_request(request).delegated is False
    with delegated_context(user_id=str(user.pk)):
        assert Principal.from_request(request).delegated is True


def test_the_request_marks_a_principal_built_off_the_requests_context(
    user, workspace_id, delegated
):
    """A thread that did not copy the request's context is first-party to
    core's context reader; the request object still carries the admission."""
    from rest_framework.request import Request
    from stapel_core.django.jwt.authentication import JWTCookieAuthentication

    token = delegated._credentials["HTTP_AUTHORIZATION"]
    from rest_framework.test import APIRequestFactory

    http = APIRequestFactory().get(f"{API}/documents", HTTP_AUTHORIZATION=token)
    request = Request(http, authenticators=[JWTCookieAuthentication()])
    assert request.user.pk == user.pk
    reset_delegation_context()

    seen = []
    thread = threading.Thread(
        target=lambda: seen.append((request_is_delegated(request),
                                    Principal.from_request(request).delegated))
    )
    thread.start()
    thread.join()
    assert seen == [(True, True)]


# ─────────────────────────────────────────────────────────────────────
# The workspace switch: every delegated read goes through core's lookup
# ─────────────────────────────────────────────────────────────────────


def _reads(workspace_id, doc_id):
    ws = str(workspace_id)
    return [
        (f"{API}/documents", {"workspace_id": ws}),
        (f"{API}/documents/{doc_id}", {}),
        (f"{API}/documents/{doc_id}/content", {}),
        (f"{API}/folders", {"workspace_id": ws}),
        (f"{API}/search", {"workspace_id": ws, "q": "d"}),
    ]


@pytest.mark.parametrize(
    "switch,status,key",
    [
        (True, 200, None),
        (False, 403, "error.403.docs_forbidden"),
        (None, 503, "error.503.docs_workspaces_unavailable"),
    ],
    ids=["on", "off", "absent"],
)
def test_connectors_switch_governs_every_delegated_read(
    switch, status, key, user, workspace_id, first_party, delegated, workspace_connectors
):
    doc = services.create_document(
        workspace_id=workspace_id, type="md", title="d", body=b"# d", user=user
    )
    workspace_connectors(workspace_id, switch)
    for url, query in _reads(workspace_id, doc.pk):
        resp = delegated.get(url, query)
        assert resp.status_code == status, (url, resp.content[:200])
        if key is not None:
            assert resp.json()["localizable_error"] == key, url
        # The first-party twin never reads the switch.
        assert first_party.get(url, query).status_code == 200, url


def test_the_comm_read_surface_reads_the_switch(user, workspace_id, workspace_connectors):
    """``docs.usage`` authorizes its actor through the same lookup."""
    from stapel_core.comm import call

    payload = {"workspace_id": str(workspace_id), "actor_id": str(user.pk)}
    workspace_connectors(workspace_id, False)
    assert "bytes_total" in call("docs.usage", payload)
    with delegated_context(user_id=str(user.pk)):
        with pytest.raises(Exception) as exc:
            call("docs.usage", payload)
    assert "error.403.docs_forbidden" in repr(exc.value) or getattr(
        exc.value, "error_key", None
    ) == "error.403.docs_forbidden", repr(exc.value)


def test_a_trusted_service_reads_usage_without_the_switch(user, workspace_id, workspace_connectors):
    """The one workspace-scoped read that does not ask workspaces at all:
    a host-listed internal service. Pinned so a change is a decision."""
    from stapel_core.comm import call

    workspace_connectors(workspace_id, False)
    payload = {"workspace_id": str(workspace_id), "caller_service": "billing"}
    with override_settings(STAPEL_DOCS={"INTERNAL_TRUSTED_SERVICES": ["billing"]}):
        with delegated_context(user_id=str(user.pk)):
            assert "bytes_total" in call("docs.usage", payload)
