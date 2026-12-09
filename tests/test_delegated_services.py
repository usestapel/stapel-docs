"""Service roster: every public function of ``services`` inside a delegated request.

The views refuse a delegated request on every route but the five reads; this
is the wall behind them, for a host view (or an over-broad allowlist) that
reaches the service layer directly. "Inside" is stapel-core's delegation
context (``stapel_core.testing.delegated_context()`` here), the same answer a
real delegated request sets at authentication. Every public function of the module is
classified, so a new one fails ``test_every_service_is_classified`` until
someone decides what it does inside a delegated read:

* ``read``    — reads rows the five read routes are entitled to;
* ``text``    — ``read_content``: serves ``text/*`` only, leaves no recent;
* ``skip``    — ``touch_recent``: a silent no-op inside the context;
* ``refused`` — writes, or hands out more than text: its first statement
  is ``refuse_if_delegated()``, so it answers 403
  ``error.403.delegation_scope`` before any argument is looked at.

A first statement rather than a wrapping decorator: stapel-core's contract
tracer follows a service's own body to the error codes it can raise, and a
shared wrapper would hide that body.
"""
import ast
import inspect
import textwrap
from unittest import mock

import pytest

from stapel_docs import services
from stapel_core.testing import delegated_context

pytestmark = pytest.mark.django_db

READ = {
    "assert_body_mutable", "assert_body_size", "assert_crdt_body", "assert_quota",
    "attach_star", "content_mime", "effective_spec", "get_access", "get_link",
    "get_link_by_token", "get_live_document", "get_live_folder", "get_revision",
    "get_trashed_document", "get_trashed_folder", "get_upload_session",
    "link_expiry", "list_access", "list_documents", "list_folders", "list_links",
    "mark_sharing_suspended", "pending_uploads", "recent_documents",
    "refuse_if_delegated", "resource_limit", "search",
    "starred_listing",
    "storage_transaction", "thumbnail_key", "trash_listing",
    "upload_intake_signer", "with_stars", "workspace_usage",
    "workspace_usage_bytes",
}
TEXT = {"read_content"}
SKIP = {"touch_recent"}
REFUSED = {
    # writers
    "append_updates", "assemble_crdt_snapshot", "create_document",
    "create_folder", "create_link", "create_named_revision", "create_upload",
    "empty_trash", "finalize_upload", "grant_access", "move_document",
    "move_folder", "purge_document", "purge_expired", "purge_folder",
    "receive_upload_bytes", "redeem_link", "rename_folder", "restore_document",
    "restore_folder", "restore_revision", "revoke_access", "revoke_link",
    "save_content", "set_star", "trash_document", "trash_folder",
    "update_document",
    # more than text: a bearer URL, a rendered image, an old or binary body
    "document_download_url", "download_url", "get_thumbnail", "read_updates",
    "revision_content",
}


def _public_functions() -> dict:
    return {
        name: fn
        for name, fn in vars(services).items()
        if not name.startswith("_")
        and inspect.isfunction(fn)
        and fn.__module__ == services.__name__
    }


def test_every_service_is_classified():
    names = set(_public_functions())
    classified = READ | TEXT | SKIP | REFUSED
    assert not (READ & REFUSED)
    assert names == classified, (
        f"unclassified: {sorted(names - classified)}; "
        f"stale: {sorted(classified - names)}"
    )


def _first_statement_refuses(fn) -> bool:
    node = ast.parse(textwrap.dedent(inspect.getsource(fn))).body[0]
    body = node.body
    if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
        body = body[1:]  # the docstring
    first = body[0] if body else None
    return (
        isinstance(first, ast.Expr)
        and isinstance(first.value, ast.Call)
        and isinstance(first.value.func, ast.Name)
        and first.value.func.id == "refuse_if_delegated"
        and not first.value.args
    )


def _stub_arguments(fn) -> dict:
    """A mock for every required parameter: the refusal must come before
    any of them is touched."""
    kwargs = {}
    for name, param in inspect.signature(fn).parameters.items():
        if param.kind in (param.VAR_POSITIONAL, param.VAR_KEYWORD):
            continue
        if param.default is param.empty:
            kwargs[name] = mock.MagicMock(name=name)
    return kwargs


@pytest.mark.parametrize("name", sorted(REFUSED))
def test_a_refused_service_refuses_first(name):
    fn = getattr(services, name)
    assert _first_statement_refuses(fn), f"{name}: first statement is not refuse_if_delegated()"
    arguments = _stub_arguments(fn)
    with delegated_context():
        with pytest.raises(services.DocsError) as exc:
            fn(**arguments)
    assert exc.value.status == 403
    assert exc.value.error_key == "error.403.delegation_scope"
    for value in arguments.values():
        assert value.mock_calls == [], f"{name} touched an argument before refusing"


@pytest.mark.parametrize("name", sorted(READ | TEXT | SKIP))
def test_no_other_service_starts_with_the_refusal(name):
    fn = getattr(services, name)
    assert not _first_statement_refuses(getattr(fn, "__wrapped__", fn)), name


def test_read_updates_of_a_crdt_document_is_refused_and_served_first_party(django_user_model):
    import uuid

    user = django_user_model.objects.create(username=f"u-{uuid.uuid4().hex[:8]}")
    doc = services.create_document(
        workspace_id=uuid.uuid4(), type="ymd", title="Live", user=user
    )
    assert services.read_updates(doc, 0)[0] in ("updates", "resync")
    with delegated_context():
        with pytest.raises(services.DocsError) as exc:
            services.read_updates(doc, 0)
    assert exc.value.error_key == "error.403.delegation_scope"


def test_a_refused_writer_still_works_first_party(django_user_model):
    import uuid

    user = django_user_model.objects.create(username=f"u-{uuid.uuid4().hex[:8]}")
    folder = services.create_folder(workspace_id=uuid.uuid4(), name="a", user=user)
    assert services.rename_folder(folder, "b").name == "b"
    assert inspect.signature(services.rename_folder).parameters.keys() == {"folder", "name"}
