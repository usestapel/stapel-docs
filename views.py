"""DRF views for stapel-docs.

Presenter-canonical from birth (§55): a view resolves its presenter through
``get_presenter`` (see ``presenters.py``) and returns
``StapelResponse(Serializer(presenter.present(...)))`` — it never
instantiates a ``dto.py`` dataclass itself (SWAP002) and never imports the
concrete presenter class (SWAP001).

Authorization: every view routes its decision through
``stapel_docs.authz.authorize`` — the single choke point (sharing-axis §7).
``deny`` -> 403, ``unavailable`` -> 503, never 403-on-outage. Trashed
objects are 404 on normal endpoints; only trash/restore/purge see them.
"""
from __future__ import annotations

import functools
import uuid as uuid_module
from contextlib import ExitStack

from django.core.signing import BadSignature, SignatureExpired
from django.http import HttpResponse
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import serializers as drf_serializers
from rest_framework.negotiation import DefaultContentNegotiation
from rest_framework.parsers import BaseParser
from rest_framework.views import APIView
from stapel_core.django.api.errors import (
    ERR_400_BAD_REQUEST,
    StapelErrorResponse,
    StapelResponse,
    StapelValidationError,
)
from stapel_core.django.api.permissions import IsNotAnonymousUser
from stapel_core.django.jwt.delegation import (
    DELEGATION_SAFE_METHODS,
    DelegationScopeDenied,
)

from . import archives, services
from .pagination import (
    HAS_MORE_HEADER,
    LIST_DEFAULT_LIMIT,
    LIST_MAX_LIMIT,
    DocumentPagination,
    FolderPagination,
)
from .authz import (
    ALLOW,
    CAP_SHARE_LINK,
    CAP_SHARE_WHITELIST,
    DENY,
    LEVEL_VIEW,
    UNAVAILABLE,
    Principal,
    authorize,
    check_share_capability,
    delegated_read_scope,
    granted_level,
    link_settings,
    request_is_delegated,
)
from .errors import (
    ERR_400_BAD_SINCE,
    ERR_400_EXPORT_FORMAT,
    ERR_400_THUMBNAIL_TIER,
    ERR_400_TYPE_NOT_EDITABLE,
    ERR_400_UPLOAD_EXPIRED,
    ERR_401_SHARE_AUTH,
    ERR_403_FORBIDDEN,
    ERR_403_UPLOAD_OWNER,
    ERR_404_DOCUMENT,
    ERR_412_MISSING_IF_MATCH,
    ERR_413_EXPORT_TOO_LARGE,
    ERR_503_EXPORTER,
    ERR_503_WORKSPACES,
)
from .exporters import (
    ExporterUnavailable,
    ExportFormatUnknown,
    ExportUnsupportedType,
    get_exporter,
)
from .presenters import (
    get_access_presenter,
    get_document_presenter,
    get_folder_presenter,
    get_link_presenter,
    get_revision_presenter,
    present_append_result,
    present_archive_listing,
    present_download_url,
    present_listing_page,
    present_purge_result,
    present_resync,
    present_save_result,
    present_search_hits,
    present_shared_document,
    present_updates_feed,
    present_upload_ticket,
)
from .thumbnails import THUMBNAIL_MIME, THUMBNAIL_TIERS
from .serializers import (
    AccessGrantSerializer,
    AppendResultSerializer,
    ArchiveEntryQuerySerializer,
    ArchiveListingSerializer,
    DocumentAccessSerializer,
    DocumentCreateSerializer,
    DocumentListQuerySerializer,
    DocumentLinkSerializer,
    DocumentPatchSerializer,
    DocumentSerializer,
    DownloadUrlSerializer,
    FolderCreateSerializer,
    FolderListQuerySerializer,
    FolderPatchSerializer,
    FolderSerializer,
    LinkCreateSerializer,
    ListingPageSerializer,
    NamedRevisionSerializer,
    ResyncSerializer,
    RevisionSerializer,
    SaveResultSerializer,
    SearchHitSerializer,
    SearchQuerySerializer,
    SharedDocumentSerializer,
    ThumbnailQuerySerializer,
    TrashEmptySerializer,
    TrashPurgeResultSerializer,
    WorkspaceListingSerializer,
    UpdatesAppendSerializer,
    UpdatesFeedSerializer,
    UploadCreateSerializer,
    UploadTicketSerializer,
    WorkspaceQuerySerializer,
)


class DelegatedReadGuardMixin:
    """Deny-by-default for requests served under a delegated token.

    stapel-core admits a delegated (read-only, scope-limited) token for GET
    and HEAD on the paths a host allowlists. What it cannot see is whether a
    GET on an allowlisted path hands out more than a read: a presigned URL
    that outlives the token, a binary body, a share link, a write hidden in
    a read. So the library answers that question itself, per view class: a
    view serves a delegated request only when it declares
    ``delegated_reads = True`` (and then for GET/HEAD only, the same pair
    core admits); every other view answers 403
    ``error.403.delegation_scope`` before its handler runs, whatever the
    host allowlisted. A view that does serve one runs inside
    :func:`~stapel_docs.authz.delegated_read_scope`, which the service layer
    reads (no recents row, no presigned URL, text bodies only).
    """

    #: Does this view serve delegated (read-only) requests? Opt-in per class.
    delegated_reads = False

    def dispatch(self, request, *args, **kwargs):
        with ExitStack() as stack:
            self._delegation_stack = stack
            return super().dispatch(request, *args, **kwargs)

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        if not request_is_delegated(request):
            return
        stack = getattr(self, "_delegation_stack", None)
        if (
            not self.delegated_reads
            or request.method not in DELEGATION_SAFE_METHODS
            or stack is None
        ):
            raise DelegationScopeDenied()
        stack.enter_context(delegated_read_scope())


class SerializerSeamMixin(DelegatedReadGuardMixin):
    """Overridable serializer seam for every stapel-docs APIView.

    Host projects can swap the request/response serializer of any view by
    subclassing and setting ``request_serializer_class`` /
    ``response_serializer_class`` (or overriding the getters for
    per-request decisions) — no need to rewrite the HTTP method bodies.
    """

    request_serializer_class = None
    response_serializer_class = None

    def get_request_serializer_class(self):
        return self.request_serializer_class

    def get_response_serializer_class(self):
        return self.response_serializer_class


class IgnoreFormatSuffixNegotiation(DefaultContentNegotiation):
    """The export endpoint's ``?format=`` names the EXPORT format (fixed by
    the endpoint contract), not DRF's renderer suffix — without this an
    unknown value would 404 in content negotiation before the view runs.
    Success responses are raw ``HttpResponse`` bytes; only the JSON error
    envelope ever renders through DRF, so the first renderer is the one."""

    def select_renderer(self, request, renderers, format_suffix=None):
        return renderers[0], renderers[0].media_type


class RawBodyParser(BaseParser):
    """Raw request-body bytes for the content PUT — the body is opaque
    document content of any mime type, never a parsed structure."""

    media_type = "*/*"

    def parse(self, stream, media_type=None, parser_context=None):
        return stream.read()


def _access_error(request, workspace_id, *actions, document=None):
    """authorize() each required action; an error response or None.
    deny -> 403, unavailable -> 503 (never 403-on-outage).

    **Pass ``document`` on every endpoint that has one.** A grant is a row
    about one object, so the whitelist and link sources are only consulted
    when the choke point is told which object is being asked about: a call
    without it is a workspace-baseline-only question, which is right for a
    listing and silently wrong for a document. 0.6.0 shipped the mechanism
    and left every standard endpoint asking the workspace-only question,
    so a whitelist grantee was authorized correctly by ``authorize()`` and
    refused by every URL that reached it — the mechanism existed and the
    HTTP layer never consulted it.

    The row is loaded BEFORE this call at every call site (``get_live_document``
    raises the 404-mapped refusal first), which is what keeps a nonexistent
    id a 404 and an existing-but-forbidden one a 403, unchanged by this fix.

    ``Principal.from_request`` here never carries a link token, and that is
    load-bearing rather than incidental: the bearer surface is
    ``/shared/<token>`` and nothing else (axis §6), so presenting a token at
    a standard document URL grants nothing — no tree, no revision history,
    no workspace.
    """
    principal = Principal.from_request(request)
    for action in actions:
        verdict = authorize(
            workspace_id=workspace_id,
            principal=principal,
            action=action,
            document=document,
        )
        if verdict == DENY:
            return StapelErrorResponse(403, ERR_403_FORBIDDEN)
        if verdict == UNAVAILABLE:
            return StapelErrorResponse(503, ERR_503_WORKSPACES)
    return None


def _acting_user(request):
    user = getattr(request, "user", None)
    return user if user is not None and user.is_authenticated else None



def _parse_byte_range(header, size: int):
    """One ``Range: bytes=`` spec -> ``(start, end)``, ``"unsatisfiable"``
    or ``None`` (absent/malformed/multi-range -> serve the full body).

    Media viewers seek; on the DjangoStorage dev profile this stream is
    the only byte path, so it speaks single-range 206 itself. Multi-range
    responses (multipart/byteranges) buy nothing a player needs and are
    deliberately not spoken — degrading them to 200 is the behavior RFC
    9110 allows an origin that ignores Range.
    """
    if not header or not header.startswith("bytes=") or size <= 0:
        return None
    spec = header[len("bytes="):].strip()
    if "," in spec or "-" not in spec:
        return None
    start_raw, _, end_raw = spec.partition("-")
    start_raw, end_raw = start_raw.strip(), end_raw.strip()
    try:
        if not start_raw:
            suffix = int(end_raw)
            if suffix <= 0:
                return None
            return max(0, size - suffix), size - 1
        start = int(start_raw)
        end = int(end_raw) if end_raw else size - 1
    except ValueError:
        return None
    if start < 0 or (end_raw and end < start):
        return None
    if start >= size:
        return "unsatisfiable"
    return start, min(end, size - 1)


#: A body served as bytes whose media type varies per document.
_BYTES = {(200, "application/octet-stream"): OpenApiTypes.BINARY}
#: The same body from :func:`_content_stream_response`: 206 answers a Range.
_RANGED_BYTES = {
    (200, "application/octet-stream"): OpenApiTypes.BINARY,
    (206, "application/octet-stream"): OpenApiTypes.BINARY,
}


def _content_stream_response(request, body: bytes, mime: str) -> HttpResponse:
    """The body as a Range-aware stream (Accept-Ranges everywhere,
    206/416 when the request asked for a slice)."""
    size = len(body)
    byte_range = _parse_byte_range(request.headers.get("Range"), size)
    if byte_range == "unsatisfiable":
        response = HttpResponse(status=416)
        response["Content-Range"] = f"bytes */{size}"
    elif byte_range is None:
        response = HttpResponse(body, content_type=mime)
    else:
        start, end = byte_range
        response = HttpResponse(
            body[start:end + 1], content_type=mime, status=206
        )
        response["Content-Range"] = f"bytes {start}-{end}/{size}"
        response["Content-Length"] = str(end - start + 1)
    response["Accept-Ranges"] = "bytes"
    return response


def _maps_docs_errors(method):
    """Translate service refusals into the unified error envelope."""

    @functools.wraps(method)
    def wrapper(self, request, *args, **kwargs):
        try:
            return method(self, request, *args, **kwargs)
        except services.DocsError as exc:
            return StapelErrorResponse(exc.status, exc.error_key, exc.params)

    return wrapper


_WORKSPACE_PARAM = OpenApiParameter(
    name="workspace_id", type=str, location=OpenApiParameter.QUERY, required=True
)

_PAGE_ENVELOPE = (
    "With `limit` the answer is stapel-core's anchor envelope instead of "
    "the array: `{items, next_anchor, prev_anchor, has_next, has_prev, "
    "count}`; pass `next_anchor` back as `anchor` for the next page."
)

#: The paging pair on the two listings. Without ``limit`` the answer is
#: the bare array (first 200 rows) and ``X-Docs-Has-More`` says whether
#: rows were left out.
_PAGE_PARAMS = [
    OpenApiParameter(
        name="limit",
        type=int,
        location=OpenApiParameter.QUERY,
        required=False,
        description=f"Page size, 1-{LIST_MAX_LIMIT}. Present = the paged "
        "envelope (see the operation description); absent = the array.",
    ),
    OpenApiParameter(
        name="anchor",
        type=str,
        location=OpenApiParameter.QUERY,
        required=False,
        description="Opaque `next_anchor`/`prev_anchor` of a previous page "
        "(exclusive), percent-encoded in the query string (a timestamp "
        "anchor holds `+`, which reads as a space unencoded). Requires "
        "`limit`; a malformed anchor is a 400.",
    ),
    OpenApiParameter(
        name="direction",
        type=str,
        location=OpenApiParameter.QUERY,
        required=False,
        enum=["next", "prev"],
        description="Page after (`next`, default) or before (`prev`) the anchor. "
        "Requires `limit`.",
    ),
    OpenApiParameter(
        name=HAS_MORE_HEADER,
        type=str,
        location=OpenApiParameter.HEADER,
        response=True,
        enum=["true", "false"],
        description=f"On the unpaged array only: `true` when rows past the "
        f"first {LIST_DEFAULT_LIMIT} exist and were left out.",
    ),
]


def _listing_response(view, request, data, queryset_for, paginator_class, presenter):
    """The bare array (no ``limit``) or one keyset page (``limit``).

    ``queryset_for(limit)`` returns the listing sliced to *limit*, or
    unsliced for ``None``.
    """
    serializer_class = view.get_response_serializer_class()
    if "limit" not in data:
        rows = list(queryset_for(LIST_DEFAULT_LIMIT + 1))
        has_more = len(rows) > LIST_DEFAULT_LIMIT
        response = StapelResponse(
            serializer_class(presenter.present_many(rows[:LIST_DEFAULT_LIMIT]), many=True)
        )
        response[HAS_MORE_HEADER] = "true" if has_more else "false"
        return response
    paginator = paginator_class()
    try:
        page = paginator.paginate_queryset(queryset_for(None), request, view=view)
    except OverflowError:
        # A well-formed timestamp the database cannot represent once moved
        # to UTC (year 1 at +14:00): the caller's anchor, not our fault.
        raise StapelValidationError("error.400.field.invalid", {"field": "anchor"})
    items = serializer_class(presenter.present_many(page), many=True).data
    return StapelResponse(
        ListingPageSerializer(present_listing_page(items, paginator.page_state()))
    )


# ─────────────────────────────────────────────────────────────────────
# Folders
# ─────────────────────────────────────────────────────────────────────


@extend_schema(tags=["Docs / folders"])
class FolderListCreateView(SerializerSeamMixin, APIView):
    """List live folders of a workspace, or create one."""

    permission_classes = [IsNotAnonymousUser]
    delegated_reads = True
    request_serializer_class = FolderCreateSerializer
    response_serializer_class = FolderSerializer

    @extend_schema(
        parameters=[
            _WORKSPACE_PARAM,
            OpenApiParameter(
                name="parent_id",
                type=str,
                location=OpenApiParameter.QUERY,
                required=False,
                description="Restrict to children of this folder; pass empty "
                "for workspace roots. Absent = the whole tree.",
            ),
            *_PAGE_PARAMS,
        ],
        responses={200: FolderSerializer(many=True)},
        description="Live folders by name. " + _PAGE_ENVELOPE,
    )
    @_maps_docs_errors
    def get(self, request):
        query = FolderListQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        workspace_id = query.validated_data["workspace_id"]
        denied = _access_error(request, workspace_id, "view")
        if denied:
            return denied
        parent_id = ...
        if "parent_id" in request.query_params:
            raw = request.query_params["parent_id"]
            if raw == "":
                parent_id = None
            else:
                try:
                    parent_id = uuid_module.UUID(raw)
                except ValueError:
                    raise drf_serializers.ValidationError({"parent_id": "invalid uuid"})
        user = _acting_user(request)
        return _listing_response(
            self,
            request,
            query.validated_data,
            lambda limit: services.list_folders(
                workspace_id, parent_id=parent_id, limit=limit, user=user
            ),
            FolderPagination,
            get_folder_presenter(),
        )

    @extend_schema(request=FolderCreateSerializer, responses={201: FolderSerializer})
    @_maps_docs_errors
    def post(self, request):
        req = self.get_request_serializer_class()(data=request.data)
        req.is_valid(raise_exception=True)
        data = req.validated_data
        denied = _access_error(request, data["workspace_id"], "edit")
        if denied:
            return denied
        folder = services.create_folder(
            workspace_id=data["workspace_id"],
            name=data["name"],
            parent_id=data.get("parent_id"),
            user=_acting_user(request),
        )
        services.attach_star(folder, _acting_user(request), target="folder")
        presenter = get_folder_presenter()
        return StapelResponse(
            self.get_response_serializer_class()(presenter.present(folder)), status=201
        )


@extend_schema(tags=["Docs / folders"])
class FolderDetailView(SerializerSeamMixin, APIView):
    """Fetch, rename/move (rename=edit, move=manage) or trash a folder.
    Trashing soft-deletes the whole live subtree, documents included."""

    permission_classes = [IsNotAnonymousUser]
    request_serializer_class = FolderPatchSerializer
    response_serializer_class = FolderSerializer

    @extend_schema(responses={200: FolderSerializer})
    @_maps_docs_errors
    def get(self, request, folder_id):
        folder = services.get_live_folder(folder_id)
        denied = _access_error(request, folder.workspace_id, "view")
        if denied:
            return denied
        services.attach_star(folder, _acting_user(request), target="folder")
        presenter = get_folder_presenter()
        return StapelResponse(
            self.get_response_serializer_class()(presenter.present(folder))
        )

    @extend_schema(request=FolderPatchSerializer, responses={200: FolderSerializer})
    @_maps_docs_errors
    def patch(self, request, folder_id):
        folder = services.get_live_folder(folder_id)
        req = self.get_request_serializer_class()(data=request.data)
        req.is_valid(raise_exception=True)
        data = req.validated_data
        actions = []
        if "name" in data:
            actions.append("edit")
        if "parent_id" in data:
            actions.append("manage")
        denied = _access_error(request, folder.workspace_id, *actions)
        if denied:
            return denied
        if "name" in data:
            folder = services.rename_folder(folder, data["name"])
        if "parent_id" in data:
            folder = services.move_folder(folder, data["parent_id"])
        services.attach_star(folder, _acting_user(request), target="folder")
        presenter = get_folder_presenter()
        return StapelResponse(
            self.get_response_serializer_class()(presenter.present(folder))
        )

    @extend_schema(responses={204: None})
    @_maps_docs_errors
    def delete(self, request, folder_id):
        folder = services.get_live_folder(folder_id)
        denied = _access_error(request, folder.workspace_id, "manage")
        if denied:
            return denied
        services.trash_folder(folder)
        return StapelResponse(status=204)


@extend_schema(tags=["Docs / folders"])
class FolderRestoreView(SerializerSeamMixin, APIView):
    """Untrash a folder subtree."""

    permission_classes = [IsNotAnonymousUser]
    response_serializer_class = FolderSerializer

    @extend_schema(request=None, responses={200: FolderSerializer})
    @_maps_docs_errors
    def post(self, request, folder_id):
        folder = services.get_trashed_folder(folder_id)
        denied = _access_error(request, folder.workspace_id, "manage")
        if denied:
            return denied
        folder = services.restore_folder(folder)
        services.attach_star(folder, _acting_user(request), target="folder")
        presenter = get_folder_presenter()
        return StapelResponse(
            self.get_response_serializer_class()(presenter.present(folder))
        )


# ─────────────────────────────────────────────────────────────────────
# Documents
# ─────────────────────────────────────────────────────────────────────


@extend_schema(tags=["Docs / documents"])
class DocumentListCreateView(SerializerSeamMixin, APIView):
    """List live documents of a workspace (pending uploads excluded), or
    create one (unknown type -> 400; absent body -> the type's empty body)."""

    permission_classes = [IsNotAnonymousUser]
    delegated_reads = True
    request_serializer_class = DocumentCreateSerializer
    response_serializer_class = DocumentSerializer

    @extend_schema(
        parameters=[
            _WORKSPACE_PARAM,
            OpenApiParameter(name="folder_id", type=str, location=OpenApiParameter.QUERY, required=False),
            OpenApiParameter(name="type", type=str, location=OpenApiParameter.QUERY, required=False),
            OpenApiParameter(
                name="q", type=str, location=OpenApiParameter.QUERY, required=False,
                description="Case-insensitive title substring.",
            ),
            *_PAGE_PARAMS,
        ],
        responses={200: DocumentSerializer(many=True)},
        description="Live documents, newest first. " + _PAGE_ENVELOPE,
    )
    @_maps_docs_errors
    def get(self, request):
        query = DocumentListQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        data = query.validated_data
        denied = _access_error(request, data["workspace_id"], "view")
        if denied:
            return denied
        user = _acting_user(request)
        return _listing_response(
            self,
            request,
            data,
            lambda limit: services.list_documents(
                data["workspace_id"],
                folder_id=data.get("folder_id"),
                type=data.get("type"),
                q=data.get("q"),
                limit=limit,
                user=user,
            ),
            DocumentPagination,
            get_document_presenter(),
        )

    @extend_schema(request=DocumentCreateSerializer, responses={201: DocumentSerializer})
    @_maps_docs_errors
    def post(self, request):
        req = self.get_request_serializer_class()(data=request.data)
        req.is_valid(raise_exception=True)
        data = req.validated_data
        denied = _access_error(request, data["workspace_id"], "edit")
        if denied:
            return denied
        document = services.create_document(
            workspace_id=data["workspace_id"],
            type=data["type"],
            title=data["title"],
            folder_id=data.get("folder_id"),
            metadata=data.get("metadata"),
            body=data.get("body"),
            user=_acting_user(request),
        )
        services.attach_star(document, _acting_user(request), target="document")
        presenter = get_document_presenter()
        return StapelResponse(
            self.get_response_serializer_class()(presenter.present(document)), status=201
        )


@extend_schema(tags=["Docs / documents"])
class DocumentDetailView(SerializerSeamMixin, APIView):
    """Fetch the envelope, patch (title/metadata=edit, folder move=manage)
    or trash a document."""

    permission_classes = [IsNotAnonymousUser]
    delegated_reads = True
    request_serializer_class = DocumentPatchSerializer
    response_serializer_class = DocumentSerializer

    @extend_schema(responses={200: DocumentSerializer})
    @_maps_docs_errors
    def get(self, request, document_id):
        document = services.get_live_document(document_id)
        denied = _access_error(request, document.workspace_id, "view", document=document)
        if denied:
            return denied
        services.attach_star(document, _acting_user(request), target="document")
        presenter = get_document_presenter()
        return StapelResponse(
            self.get_response_serializer_class()(presenter.present(document))
        )

    @extend_schema(request=DocumentPatchSerializer, responses={200: DocumentSerializer})
    @_maps_docs_errors
    def patch(self, request, document_id):
        document = services.get_live_document(document_id)
        req = self.get_request_serializer_class()(data=request.data)
        req.is_valid(raise_exception=True)
        data = req.validated_data
        actions = []
        if "title" in data or "metadata" in data:
            actions.append("edit")
        if "folder_id" in data:
            actions.append("manage")
        denied = _access_error(request, document.workspace_id, *actions, document=document)
        if denied:
            return denied
        if "title" in data or "metadata" in data:
            document = services.update_document(
                document, title=data.get("title"), metadata=data.get("metadata")
            )
        if "folder_id" in data:
            document = services.move_document(document, data["folder_id"])
        services.attach_star(document, _acting_user(request), target="document")
        presenter = get_document_presenter()
        return StapelResponse(
            self.get_response_serializer_class()(presenter.present(document))
        )

    @extend_schema(responses={204: None})
    @_maps_docs_errors
    def delete(self, request, document_id):
        document = services.get_live_document(document_id)
        denied = _access_error(request, document.workspace_id, "manage", document=document)
        if denied:
            return denied
        services.trash_document(document)
        return StapelResponse(status=204)


@extend_schema(tags=["Docs / documents"])
class DocumentRestoreView(SerializerSeamMixin, APIView):
    """Untrash a document (re-announced via document.created)."""

    permission_classes = [IsNotAnonymousUser]
    response_serializer_class = DocumentSerializer

    @extend_schema(request=None, responses={200: DocumentSerializer})
    @_maps_docs_errors
    def post(self, request, document_id):
        document = services.get_trashed_document(document_id)
        denied = _access_error(request, document.workspace_id, "manage", document=document)
        if denied:
            return denied
        document = services.restore_document(document)
        services.attach_star(document, _acting_user(request), target="document")
        presenter = get_document_presenter()
        return StapelResponse(
            self.get_response_serializer_class()(presenter.present(document))
        )


# ─────────────────────────────────────────────────────────────────────
# Content
# ─────────────────────────────────────────────────────────────────────


@extend_schema(tags=["Docs / content"])
class DocumentContentView(SerializerSeamMixin, APIView):
    """The versioning heart: GET raw body bytes / PUT a whole-state save
    under optimistic lock (If-Match carries the client's head_seq)."""

    permission_classes = [IsNotAnonymousUser]
    delegated_reads = True
    parser_classes = [RawBodyParser]
    response_serializer_class = SaveResultSerializer

    @extend_schema(responses=_RANGED_BYTES)
    @_maps_docs_errors
    def get(self, request, document_id):
        document = services.get_live_document(document_id)
        denied = _access_error(request, document.workspace_id, "view", document=document)
        if denied:
            return denied
        body, mime, head_seq = services.read_content(
            document, user=_acting_user(request)
        )
        response = _content_stream_response(request, body, mime)
        response["ETag"] = f'"{head_seq}"'
        response["X-Docs-Head-Seq"] = str(head_seq)
        return response

    @extend_schema(request=None, responses={200: SaveResultSerializer})
    @_maps_docs_errors
    def put(self, request, document_id):
        document = services.get_live_document(document_id)
        denied = _access_error(request, document.workspace_id, "edit", document=document)
        if denied:
            return denied
        raw = request.headers.get("If-Match")
        expected_seq = None
        if raw is not None:
            try:
                expected_seq = int(raw.strip().strip('"'))
            except ValueError:
                expected_seq = None
        if expected_seq is None:
            return StapelErrorResponse(412, ERR_412_MISSING_IF_MATCH)
        body = request.data if isinstance(request.data, bytes) else request.body
        document, revision = services.save_content(
            document.pk, body, expected_seq=expected_seq, user=_acting_user(request)
        )
        return StapelResponse(
            self.get_response_serializer_class()(
                present_save_result(document.head_seq, revision)
            )
        )


@extend_schema(tags=["Docs / content"])
class DocumentDownloadView(SerializerSeamMixin, APIView):
    """Presigned GET URL for the current body — opaque, never assume shape."""

    permission_classes = [IsNotAnonymousUser]
    response_serializer_class = DownloadUrlSerializer

    @extend_schema(responses={200: DownloadUrlSerializer})
    @_maps_docs_errors
    def get(self, request, document_id):
        document = services.get_live_document(document_id)
        denied = _access_error(request, document.workspace_id, "view", document=document)
        if denied:
            return denied
        url = services.document_download_url(document, user=_acting_user(request))
        return StapelResponse(
            self.get_response_serializer_class()(present_download_url(url))
        )


@extend_schema(tags=["Docs / content"])
class DocumentExportView(SerializerSeamMixin, APIView):
    """Render the body through the exporter registry (?format=pdf)."""

    permission_classes = [IsNotAnonymousUser]
    content_negotiation_class = IgnoreFormatSuffixNegotiation

    @extend_schema(
        parameters=[
            OpenApiParameter(name="format", type=str, location=OpenApiParameter.QUERY, required=True),
        ],
        responses=_BYTES,
    )
    @_maps_docs_errors
    def get(self, request, document_id):
        document = services.get_live_document(document_id)
        denied = _access_error(request, document.workspace_id, "view", document=document)
        if denied:
            return denied
        fmt = request.query_params.get("format", "")
        try:
            exporter = get_exporter(fmt)
        except ExportFormatUnknown:
            return StapelErrorResponse(400, ERR_400_EXPORT_FORMAT)
        body, _, _ = services.read_content(document)
        # Exporters parse the body in-process (fpdf2 for pdf): an unbounded
        # input is unbounded CPU and memory on a request thread.
        export_limit = services.resource_limit("MAX_EXPORT_BYTES")
        if export_limit and len(body) > export_limit:
            return StapelErrorResponse(
                413, ERR_413_EXPORT_TOO_LARGE, {"limit_bytes": export_limit}
            )
        spec = services.effective_spec(document)
        try:
            rendered, mime = exporter.export(document, body, spec)
        except ExportUnsupportedType:
            return StapelErrorResponse(400, ERR_400_TYPE_NOT_EDITABLE)
        except ExporterUnavailable:
            return StapelErrorResponse(503, ERR_503_EXPORTER)
        return HttpResponse(rendered, content_type=mime)


# ─────────────────────────────────────────────────────────────────────
# Update journal
# ─────────────────────────────────────────────────────────────────────


@extend_schema(tags=["Docs / updates"])
class DocumentUpdatesView(SerializerSeamMixin, APIView):
    """Append opaque commutative updates (crdt types only) / replay the
    journal from ``?since=`` with chat-pattern resync semantics."""

    permission_classes = [IsNotAnonymousUser]
    request_serializer_class = UpdatesAppendSerializer
    response_serializer_class = UpdatesFeedSerializer

    @extend_schema(
        parameters=[
            OpenApiParameter(name="since", type=int, location=OpenApiParameter.QUERY, required=False),
        ],
        responses={200: UpdatesFeedSerializer},
    )
    @_maps_docs_errors
    def get(self, request, document_id):
        document = services.get_live_document(document_id)
        denied = _access_error(request, document.workspace_id, "view", document=document)
        if denied:
            return denied
        raw = request.query_params.get("since", "0")
        try:
            since = int(raw)
            if since < 0:
                raise ValueError
        except ValueError:
            return StapelErrorResponse(400, ERR_400_BAD_SINCE)
        kind, rows = services.read_updates(document, since)
        if kind == "resync":
            return StapelResponse(ResyncSerializer(present_resync(document)))
        return StapelResponse(
            self.get_response_serializer_class()(
                present_updates_feed(rows, document.head_seq)
            )
        )

    @extend_schema(request=UpdatesAppendSerializer, responses={200: AppendResultSerializer})
    @_maps_docs_errors
    def post(self, request, document_id):
        document = services.get_live_document(document_id)
        denied = _access_error(request, document.workspace_id, "edit", document=document)
        if denied:
            return denied
        req = self.get_request_serializer_class()(data=request.data)
        req.is_valid(raise_exception=True)
        data = req.validated_data
        head_seq = services.append_updates(
            document.pk,
            data["updates"],
            client_id=data.get("client_id", ""),
            client_seq=data.get("client_seq"),
            principal=Principal.from_request(request),
        )
        return StapelResponse(AppendResultSerializer(present_append_result(head_seq)))


# ─────────────────────────────────────────────────────────────────────
# Revisions
# ─────────────────────────────────────────────────────────────────────


@extend_schema(tags=["Docs / revisions"])
class RevisionListCreateView(SerializerSeamMixin, APIView):
    """List the version history / name the current head snapshot."""

    permission_classes = [IsNotAnonymousUser]
    request_serializer_class = NamedRevisionSerializer
    response_serializer_class = RevisionSerializer

    @extend_schema(responses={200: RevisionSerializer(many=True)})
    @_maps_docs_errors
    def get(self, request, document_id):
        document = services.get_live_document(document_id)
        denied = _access_error(request, document.workspace_id, "view", document=document)
        if denied:
            return denied
        presenter = get_revision_presenter()
        return StapelResponse(
            self.get_response_serializer_class()(
                presenter.present_many(document.revisions.all()), many=True
            )
        )

    @extend_schema(request=NamedRevisionSerializer, responses={201: RevisionSerializer})
    @_maps_docs_errors
    def post(self, request, document_id):
        document = services.get_live_document(document_id)
        denied = _access_error(request, document.workspace_id, "manage", document=document)
        if denied:
            return denied
        req = self.get_request_serializer_class()(data=request.data)
        req.is_valid(raise_exception=True)
        revision = services.create_named_revision(
            document, req.validated_data["name"], user=_acting_user(request)
        )
        presenter = get_revision_presenter()
        return StapelResponse(
            self.get_response_serializer_class()(presenter.present(revision)), status=201
        )


@extend_schema(tags=["Docs / revisions"])
class RevisionContentView(SerializerSeamMixin, APIView):
    """The revision's full bytes — a self-contained snapshot (I1)."""

    permission_classes = [IsNotAnonymousUser]

    @extend_schema(responses=_RANGED_BYTES)
    @_maps_docs_errors
    def get(self, request, document_id, revision_id):
        document = services.get_live_document(document_id)
        denied = _access_error(request, document.workspace_id, "view", document=document)
        if denied:
            return denied
        revision = services.get_revision(document, revision_id)
        body, mime = services.revision_content(document, revision)
        return _content_stream_response(request, body, mime)


@extend_schema(tags=["Docs / revisions"])
class RevisionDownloadView(SerializerSeamMixin, APIView):
    """Presigned GET URL for a revision's snapshot."""

    permission_classes = [IsNotAnonymousUser]
    response_serializer_class = DownloadUrlSerializer

    @extend_schema(responses={200: DownloadUrlSerializer})
    @_maps_docs_errors
    def get(self, request, document_id, revision_id):
        document = services.get_live_document(document_id)
        denied = _access_error(request, document.workspace_id, "view", document=document)
        if denied:
            return denied
        revision = services.get_revision(document, revision_id)
        url = services.download_url(revision.storage_key)
        return StapelResponse(
            self.get_response_serializer_class()(present_download_url(url))
        )


@extend_schema(tags=["Docs / revisions"])
class RevisionRestoreView(SerializerSeamMixin, APIView):
    """Restore-as-new-head: history is never rewritten."""

    permission_classes = [IsNotAnonymousUser]
    response_serializer_class = SaveResultSerializer

    @extend_schema(request=None, responses={200: SaveResultSerializer})
    @_maps_docs_errors
    def post(self, request, document_id, revision_id):
        document = services.get_live_document(document_id)
        denied = _access_error(request, document.workspace_id, "edit", document=document)
        if denied:
            return denied
        revision = services.get_revision(document, revision_id)
        document, minted = services.restore_revision(
            document, revision, user=_acting_user(request)
        )
        return StapelResponse(
            self.get_response_serializer_class()(
                present_save_result(document.head_seq, minted)
            )
        )


# ─────────────────────────────────────────────────────────────────────
# Drive surfaces: starred, recents, search, thumbnails
# ─────────────────────────────────────────────────────────────────────
#
# All four are per-user views over the corpus the workspace baseline
# already shows. A star is a bookmark, so starring takes `docs.view` and
# not `docs.edit`: a member who may read a document may remember it, and
# requiring edit would make "keep this handy" an act of authorship.


class _StarViewBase(SerializerSeamMixin, APIView):
    """POST = star, DELETE = unstar. Both answer 204 whatever the previous
    state was: an idempotent verb that reports "already done" as a failure
    forces every client to read before writing."""

    permission_classes = [IsNotAnonymousUser]
    #: "document" | "folder"
    target = ""

    def _fetch(self, target_id):
        raise NotImplementedError

    def _apply(self, request, target_id, starred: bool):
        row = self._fetch(target_id)
        # A document star is document-scoped, so a whitelist grantee may
        # bookmark what they may read — a star is a bookmark, and the level
        # that lets somebody read is the level that lets them remember.
        # Folders carry no grants in v1, so the folder twin stays baseline.
        denied = _access_error(
            request,
            row.workspace_id,
            "view",
            document=row if self.target == "document" else None,
        )
        if denied:
            return denied
        services.set_star(
            **{self.target: row}, user=_acting_user(request), starred=starred
        )
        return StapelResponse(status=204)

    @extend_schema(request=None, responses={204: None})
    @_maps_docs_errors
    def post(self, request, **kwargs):
        return self._apply(request, next(iter(kwargs.values())), True)

    @extend_schema(responses={204: None})
    @_maps_docs_errors
    def delete(self, request, **kwargs):
        return self._apply(request, next(iter(kwargs.values())), False)


@extend_schema(tags=["Docs / starred"])
class DocumentStarView(_StarViewBase):
    """Star or unstar one document for the requesting user."""

    target = "document"

    def _fetch(self, target_id):
        return services.get_live_document(target_id)


@extend_schema(tags=["Docs / starred"])
class FolderStarView(_StarViewBase):
    """Star or unstar one folder for the requesting user."""

    target = "folder"

    def _fetch(self, target_id):
        return services.get_live_folder(target_id)


@extend_schema(tags=["Docs / starred"])
class StarredView(SerializerSeamMixin, APIView):
    """Everything the requesting user starred in one workspace.

    Live rows only. A trashed item drops out of the listing but keeps its
    star until purge, so restoring it brings the bookmark back."""

    permission_classes = [IsNotAnonymousUser]

    @extend_schema(parameters=[_WORKSPACE_PARAM], responses={200: WorkspaceListingSerializer})
    @_maps_docs_errors
    def get(self, request):
        query = WorkspaceQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        workspace_id = query.validated_data["workspace_id"]
        denied = _access_error(request, workspace_id, "view")
        if denied:
            return denied
        folders, documents = services.starred_listing(
            workspace_id, _acting_user(request)
        )
        folder_presenter = get_folder_presenter()
        document_presenter = get_document_presenter()
        return StapelResponse(
            {
                "folders": FolderSerializer(
                    folder_presenter.present_many(folders), many=True
                ).data,
                "documents": DocumentSerializer(
                    document_presenter.present_many(documents), many=True
                ).data,
            }
        )


@extend_schema(tags=["Docs / recents"])
class RecentsView(SerializerSeamMixin, APIView):
    """Documents the requesting user reached most recently (newest first).

    Written by the service layer on content read, download-URL issuance and
    accepted save — never by this endpoint, which only reads."""

    permission_classes = [IsNotAnonymousUser]
    response_serializer_class = DocumentSerializer

    @extend_schema(
        parameters=[_WORKSPACE_PARAM], responses={200: DocumentSerializer(many=True)}
    )
    @_maps_docs_errors
    def get(self, request):
        query = WorkspaceQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        workspace_id = query.validated_data["workspace_id"]
        denied = _access_error(request, workspace_id, "view")
        if denied:
            return denied
        rows = services.recent_documents(workspace_id, _acting_user(request))
        presenter = get_document_presenter()
        return StapelResponse(
            self.get_response_serializer_class()(presenter.present_many(rows), many=True)
        )


@extend_schema(tags=["Docs / search"])
class SearchView(SerializerSeamMixin, APIView):
    """Workspace-scoped name search over live folders and documents."""

    permission_classes = [IsNotAnonymousUser]
    delegated_reads = True
    response_serializer_class = SearchHitSerializer

    @extend_schema(
        parameters=[
            _WORKSPACE_PARAM,
            OpenApiParameter(
                name="q", type=str, location=OpenApiParameter.QUERY, required=True,
                description="Case-insensitive substring of a folder name or "
                "document title. Mandatory: an absent query is a 400, never "
                "the whole workspace.",
            ),
            OpenApiParameter(
                name="limit", type=int, location=OpenApiParameter.QUERY, required=False,
                description="Ceiling on returned hits (default SEARCH_MAX_RESULTS).",
            ),
        ],
        responses={200: SearchHitSerializer(many=True)},
    )
    @_maps_docs_errors
    def get(self, request):
        query = SearchQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        data = query.validated_data
        denied = _access_error(request, data["workspace_id"], "view")
        if denied:
            return denied
        hits = services.search(
            data["workspace_id"],
            data["q"],
            user=_acting_user(request),
            limit=data.get("limit") or 0,
        )
        return StapelResponse(
            self.get_response_serializer_class()(present_search_hits(hits), many=True)
        )


@extend_schema(tags=["Docs / content"])
class DocumentThumbnailView(SerializerSeamMixin, APIView):
    """Serve a cached image thumbnail of a ``type=file`` image document.

    Same authorization and the same storage seam as the content endpoint —
    a preview is the document, smaller. Missing Pillow answers 503 (the
    ExporterUnavailable convention: a frontend falls back to a type icon);
    a non-image, a non-file or an unknown tier answers 400."""

    permission_classes = [IsNotAnonymousUser]

    @extend_schema(
        parameters=[
            OpenApiParameter(
                name="tier", type=int, location=OpenApiParameter.QUERY, required=True,
                description="Longest-edge pixel tier; the ladder is fixed (160, 480).",
            )
        ],
        responses={(200, THUMBNAIL_MIME): OpenApiTypes.BINARY},
    )
    @_maps_docs_errors
    def get(self, request, document_id):
        document = services.get_live_document(document_id)
        denied = _access_error(request, document.workspace_id, "view", document=document)
        if denied:
            return denied
        query = ThumbnailQuerySerializer(data=request.query_params)
        if not query.is_valid():
            return StapelErrorResponse(
                400, ERR_400_THUMBNAIL_TIER, {"tiers": list(THUMBNAIL_TIERS)}
            )
        image, mime = services.get_thumbnail(document, query.validated_data["tier"])
        response = HttpResponse(image, content_type=mime)
        # Cheap and correct: the key already carries head_seq, so a saved
        # document addresses a different image instead of a stale cache.
        response["ETag"] = f'"{document.head_seq}-{query.validated_data["tier"]}"'
        return response


# ─────────────────────────────────────────────────────────────────────
# Archives — a zip document browsed as a compressed folder (0.8.0)
# ─────────────────────────────────────────────────────────────────────

#: Per-request password for encrypted members (ZipCrypto). A capability
#: presented, never stored: it exists for the life of one extraction.
ARCHIVE_PASSWORD_HEADER = "X-Docs-Archive-Password"


def _archive_entry_response(request, document, path: str) -> HttpResponse:
    """Serve one extracted member. The guessed type re-enters the upload
    allowlist: a type the deployment would refuse to store is served as an
    opaque attachment, so the container cannot smuggle active content into
    the API origin."""
    from urllib.parse import quote

    password = request.headers.get(ARCHIVE_PASSWORD_HEADER) or None
    data, mime, inline = archives.read_member(document, path, password=password)
    response = HttpResponse(
        data, content_type=mime if inline else "application/octet-stream"
    )
    filename = path.rsplit("/", 1)[-1] or "entry"
    disposition = "inline" if inline else "attachment"
    response["Content-Disposition"] = (
        f"{disposition}; filename*=UTF-8''{quote(filename)}"
    )
    response["X-Content-Type-Options"] = "nosniff"
    return response


@extend_schema(tags=["Docs / archive"])
class DocumentArchiveView(SerializerSeamMixin, APIView):
    """List a zip document's entries like a folder.

    The central directory is read through ranged storage reads — the
    archive is never downloaded whole to answer a listing. Complete or
    refused (413), never truncated."""

    permission_classes = [IsNotAnonymousUser]
    response_serializer_class = ArchiveListingSerializer

    @extend_schema(responses={200: ArchiveListingSerializer})
    @_maps_docs_errors
    def get(self, request, document_id):
        document = services.get_live_document(document_id)
        denied = _access_error(request, document.workspace_id, "view", document=document)
        if denied:
            return denied
        listing = archives.list_entries(document)
        return StapelResponse(
            self.get_response_serializer_class()(present_archive_listing(listing))
        )


@extend_schema(tags=["Docs / archive"])
class DocumentArchiveEntryView(SerializerSeamMixin, APIView):
    """One member of a zip document, extracted server-side under the
    archive ceilings. ``?path=`` names the member; the optional
    ``X-Docs-Archive-Password`` header unlocks ZipCrypto members."""

    permission_classes = [IsNotAnonymousUser]

    @extend_schema(
        parameters=[
            OpenApiParameter(
                name="path", type=str, location=OpenApiParameter.QUERY, required=True,
                description="Member path inside the archive, exactly as listed.",
            )
        ],
        responses=_BYTES,
    )
    @_maps_docs_errors
    def get(self, request, document_id):
        document = services.get_live_document(document_id)
        denied = _access_error(request, document.workspace_id, "view", document=document)
        if denied:
            return denied
        query = ArchiveEntryQuerySerializer(data=request.query_params)
        if not query.is_valid():
            return StapelErrorResponse(400, ERR_400_BAD_REQUEST)
        return _archive_entry_response(
            request, document, query.validated_data["path"]
        )


# ─────────────────────────────────────────────────────────────────────
# Trash
# ─────────────────────────────────────────────────────────────────────


@extend_schema(tags=["Docs / trash"])
class TrashView(SerializerSeamMixin, APIView):
    """Everything soft-deleted in the workspace."""

    permission_classes = [IsNotAnonymousUser]

    @extend_schema(parameters=[_WORKSPACE_PARAM], responses={200: WorkspaceListingSerializer})
    @_maps_docs_errors
    def get(self, request):
        query = WorkspaceQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        workspace_id = query.validated_data["workspace_id"]
        denied = _access_error(request, workspace_id, "manage")
        if denied:
            return denied
        folders, documents = services.trash_listing(
            workspace_id, user=_acting_user(request)
        )
        folder_presenter = get_folder_presenter()
        document_presenter = get_document_presenter()
        return StapelResponse(
            {
                "folders": FolderSerializer(
                    folder_presenter.present_many(folders), many=True
                ).data,
                "documents": DocumentSerializer(
                    document_presenter.present_many(documents), many=True
                ).data,
            }
        )


@extend_schema(tags=["Docs / trash"])
class TrashEmptyView(SerializerSeamMixin, APIView):
    """Irreversibly purge listed trashed items — or the whole trash."""

    permission_classes = [IsNotAnonymousUser]
    request_serializer_class = TrashEmptySerializer
    response_serializer_class = TrashPurgeResultSerializer

    @extend_schema(request=TrashEmptySerializer, responses={200: TrashPurgeResultSerializer})
    @_maps_docs_errors
    def post(self, request):
        req = self.get_request_serializer_class()(data=request.data)
        req.is_valid(raise_exception=True)
        data = req.validated_data
        denied = _access_error(request, data["workspace_id"], "manage")
        if denied:
            return denied
        folders, documents = services.empty_trash(
            data["workspace_id"], ids=data.get("ids")
        )
        return StapelResponse(
            self.get_response_serializer_class()(
                present_purge_result(folders, documents)
            )
        )


# ─────────────────────────────────────────────────────────────────────
# Uploads
# ─────────────────────────────────────────────────────────────────────


@extend_schema(tags=["Docs / uploads"])
class UploadCreateView(SerializerSeamMixin, APIView):
    """Open a presigned direct-to-storage upload (type=file). The document
    row exists immediately but stays hidden from listings until finalize."""

    permission_classes = [IsNotAnonymousUser]
    request_serializer_class = UploadCreateSerializer
    response_serializer_class = UploadTicketSerializer

    @extend_schema(request=UploadCreateSerializer, responses={201: UploadTicketSerializer})
    @_maps_docs_errors
    def post(self, request):
        req = self.get_request_serializer_class()(data=request.data)
        req.is_valid(raise_exception=True)
        data = req.validated_data
        denied = _access_error(request, data["workspace_id"], "edit")
        if denied:
            return denied
        session, put_url = services.create_upload(
            workspace_id=data["workspace_id"],
            title=data["title"],
            folder_id=data.get("folder_id"),
            mime_type=data.get("mime_type", ""),
            size_bytes=data.get("size_bytes", 0),
            checksum=data.get("checksum", ""),
            user=_acting_user(request),
        )
        return StapelResponse(
            self.get_response_serializer_class()(
                present_upload_ticket(session, put_url)
            ),
            status=201,
        )


@extend_schema(tags=["Docs / uploads"])
class UploadContentPutView(SerializerSeamMixin, APIView):
    """Module-intake PUT of the upload body — the direct-to-storage leg for
    backends that cannot accept one (``accepts_direct_put`` False).

    AllowAny on purpose, and no authenticators at all: the SIGNATURE is the
    auth, exactly like the S3 presigned URL this endpoint stands in for —
    the client contract (drive-react) is a URL it PUTs raw bytes to with no
    Authorization header attached. A leaked URL is bounded the same way a
    leaked presigned URL is: by the ticket's TTL and its single pending
    session — the signature opens exactly one intake, spendable until
    finalize consumes the session. Empty ``authentication_classes`` is also
    what makes CSRF structurally impossible here: DRF enforces CSRF only
    inside ``SessionAuthentication.enforce_csrf``, and with no
    authenticator a cookie-mode browser (the live 0.7.0 repro host) can
    never be 403'd for a token this presigned-style flow has no way to
    carry.

    Size ceiling aside, the body is NOT judged here: finalize measures the
    stored object (``head_object``) and owns the declared-size/checksum
    verdicts. This view's whole job is to store bytes for the right key.
    """

    authentication_classes = []
    permission_classes = []
    parser_classes = [RawBodyParser]

    @extend_schema(request=None, responses={204: None})
    @_maps_docs_errors
    def put(self, request, upload_id):
        signature = request.query_params.get("signature", "")
        if not signature:
            return StapelErrorResponse(403, ERR_403_FORBIDDEN)
        ttl = services.resource_limit("UPLOAD_SESSION_TTL_SECONDS")
        try:
            signed_for = services.upload_intake_signer().unsign(
                signature, max_age=ttl or None
            )
        except SignatureExpired:
            # The signature ages exactly like the session it opens
            # (UPLOAD_SESSION_TTL_SECONDS) — same refusal as an expired
            # ticket at finalize.
            return StapelErrorResponse(400, ERR_400_UPLOAD_EXPIRED)
        except BadSignature:
            return StapelErrorResponse(403, ERR_403_FORBIDDEN)
        if signed_for != str(upload_id):
            return StapelErrorResponse(403, ERR_403_FORBIDDEN)
        session = services.get_upload_session(upload_id)
        body = request.data if isinstance(request.data, bytes) else request.body
        services.receive_upload_bytes(session, body)
        return StapelResponse(status=204)


@extend_schema(tags=["Docs / uploads"])
class UploadFinalizeView(SerializerSeamMixin, APIView):
    """Promote the uploaded object to the document's first version."""

    permission_classes = [IsNotAnonymousUser]
    response_serializer_class = DocumentSerializer

    @extend_schema(request=None, responses={200: DocumentSerializer})
    @_maps_docs_errors
    def post(self, request, upload_id):
        session = services.get_upload_session(upload_id)
        denied = _access_error(request, session.workspace_id, "edit")
        if denied:
            return denied
        # Owner binding: a ticket is spendable by the user who opened it.
        # Anyone else needs workspace `manage` — a leaked upload_id must not
        # be enough for another member to plant a document in the tree. A
        # ticket with no owner left (GDPR anonymize nulls created_by) has
        # nobody who satisfies the binding, so it takes the same escalation
        # as somebody else's ticket rather than falling open to every
        # editor.
        user = _acting_user(request)
        if user is None or user.pk != session.created_by_id:
            verdict = authorize(
                workspace_id=session.workspace_id,
                principal=Principal.from_request(request),
                action="manage",
            )
            if verdict == UNAVAILABLE:
                return StapelErrorResponse(503, ERR_503_WORKSPACES)
            if verdict == DENY:
                return StapelErrorResponse(403, ERR_403_UPLOAD_OWNER)
        document = services.finalize_upload(session)
        services.attach_star(document, _acting_user(request), target="document")
        presenter = get_document_presenter()
        return StapelResponse(
            self.get_response_serializer_class()(presenter.present(document))
        )


# ─────────────────────────────────────────────────────────────────────
# Sharing — the share sheet (sharing-axis-design §4) and the bearer path
# ─────────────────────────────────────────────────────────────────────


def _share_error(request, workspace_id, capability):
    """Gate a share-administration action on its workspace capability.

    Who may GIVE access is a mandate question, not a level on the document
    (axis §4): a person shared into a document holds ``view``/``edit`` on
    it and no power to widen the circle, which is the anti-escalation
    invariant the whole axis rests on. Outage answers 503 here too.
    """
    verdict = check_share_capability(
        workspace_id=workspace_id,
        principal=Principal.from_request(request),
        capability=capability,
    )
    if verdict == DENY:
        return StapelErrorResponse(403, ERR_403_FORBIDDEN)
    if verdict == UNAVAILABLE:
        return StapelErrorResponse(503, ERR_503_WORKSPACES)
    return None


def _revoke_error(request, workspace_id, capability):
    """Revocation is open to the sharer OR to ``docs.manage`` (axis §6).

    Deliberately wider than minting: taking access away must never be the
    thing nobody in the room is allowed to do — the admin who finds a link
    they did not mint is exactly the person who should be able to kill it.
    """
    principal = Principal.from_request(request)
    outage = False
    for verdict in (
        check_share_capability(
            workspace_id=workspace_id, principal=principal, capability=capability
        ),
        authorize(workspace_id=workspace_id, principal=principal, action="manage"),
    ):
        if verdict == ALLOW:
            return None
        outage = outage or verdict == UNAVAILABLE
    if outage:
        return StapelErrorResponse(503, ERR_503_WORKSPACES)
    return StapelErrorResponse(403, ERR_403_FORBIDDEN)


@extend_schema(tags=["Docs / sharing"])
class DocumentAccessView(SerializerSeamMixin, APIView):
    """The whitelist half of the share sheet: who has access, and grant one.

    Both methods are gated on ``docs.share.whitelist`` — the sheet lists
    other people, so seeing it is itself a sharing-administration act, not
    a document read.
    """

    permission_classes = [IsNotAnonymousUser]
    request_serializer_class = AccessGrantSerializer
    response_serializer_class = DocumentAccessSerializer

    @extend_schema(responses={200: DocumentAccessSerializer(many=True)})
    @_maps_docs_errors
    def get(self, request, document_id):
        document = services.get_live_document(document_id)
        denied = _share_error(request, document.workspace_id, CAP_SHARE_WHITELIST)
        if denied:
            return denied
        rows = services.list_access(document)
        presenter = get_access_presenter()
        return StapelResponse(
            self.get_response_serializer_class()(presenter.present_many(rows), many=True)
        )

    @extend_schema(request=AccessGrantSerializer, responses={201: DocumentAccessSerializer})
    @_maps_docs_errors
    def post(self, request, document_id):
        document = services.get_live_document(document_id)
        req = self.get_request_serializer_class()(data=request.data)
        req.is_valid(raise_exception=True)
        data = req.validated_data
        denied = _share_error(request, document.workspace_id, CAP_SHARE_WHITELIST)
        if denied:
            return denied
        if data["level"] != LEVEL_VIEW:
            # Never grant above your own level (axis §2.1). Asked through
            # the choke point rather than re-derived, so the answer is the
            # same one the guest's own request will get.
            #
            # Deliberately WITHOUT `document=`: the level a mint may hand
            # out is the level the MANDATE gives, never one the sharer was
            # themselves granted. Otherwise an edit grant on one document
            # would become a lever on the grant-making machinery, and "no
            # grant widens the circle of access" (§2.2) would hold for
            # every action except the one that widens it.
            denied = _access_error(request, document.workspace_id, data["level"])
            if denied:
                return denied
        row = services.grant_access(
            document,
            subject_kind=data["subject_kind"],
            user_id=data.get("user_id"),
            ref=data.get("ref") or "",
            level=data["level"],
            granted_by=_acting_user(request),
        )
        services.mark_sharing_suspended([row], "whitelist", document.workspace_id)
        presenter = get_access_presenter()
        return StapelResponse(
            self.get_response_serializer_class()(presenter.present(row)), status=201
        )


@extend_schema(tags=["Docs / sharing"])
class DocumentAccessDetailView(SerializerSeamMixin, APIView):
    """Revoke one whitelist grant."""

    permission_classes = [IsNotAnonymousUser]

    @extend_schema(responses={204: None})
    @_maps_docs_errors
    def delete(self, request, document_id, access_id):
        document = services.get_live_document(document_id)
        denied = _revoke_error(request, document.workspace_id, CAP_SHARE_WHITELIST)
        if denied:
            return denied
        services.revoke_access(document, access_id)
        return StapelResponse(status=204)


@extend_schema(tags=["Docs / sharing"])
class DocumentLinkView(SerializerSeamMixin, APIView):
    """The bearer-link half of the share sheet: list links, mint one.

    The listing carries live tokens (a sheet that cannot re-show the link it
    minted makes people mint a second one), which is precisely why GET is
    gated on ``docs.share.link`` and not on document view.
    """

    permission_classes = [IsNotAnonymousUser]
    request_serializer_class = LinkCreateSerializer
    response_serializer_class = DocumentLinkSerializer

    @extend_schema(responses={200: DocumentLinkSerializer(many=True)})
    @_maps_docs_errors
    def get(self, request, document_id):
        document = services.get_live_document(document_id)
        denied = _share_error(request, document.workspace_id, CAP_SHARE_LINK)
        if denied:
            return denied
        rows = services.list_links(document)
        presenter = get_link_presenter()
        return StapelResponse(
            self.get_response_serializer_class()(presenter.present_many(rows), many=True)
        )

    @extend_schema(request=LinkCreateSerializer, responses={201: DocumentLinkSerializer})
    @_maps_docs_errors
    def post(self, request, document_id):
        document = services.get_live_document(document_id)
        req = self.get_request_serializer_class()(data=request.data)
        req.is_valid(raise_exception=True)
        data = req.validated_data
        denied = _share_error(request, document.workspace_id, CAP_SHARE_LINK)
        if denied:
            return denied
        if data["level"] != LEVEL_VIEW:
            # Never mint above your own level, and mandate-only (§2.1/§2.2):
            # see the identical cap on the whitelist mint for why the
            # document is deliberately not passed here.
            denied = _access_error(request, document.workspace_id, data["level"])
            if denied:
                return denied
        link = services.create_link(
            document, level=data["level"], created_by=_acting_user(request)
        )
        services.mark_sharing_suspended([link], "link", document.workspace_id)
        presenter = get_link_presenter()
        return StapelResponse(
            self.get_response_serializer_class()(presenter.present(link)), status=201
        )


@extend_schema(tags=["Docs / sharing"])
class DocumentLinkDetailView(SerializerSeamMixin, APIView):
    """Revoke one bearer link (terminal — a revoked link never revives)."""

    permission_classes = [IsNotAnonymousUser]

    @extend_schema(responses={204: None})
    @_maps_docs_errors
    def delete(self, request, document_id, link_id):
        document = services.get_live_document(document_id)
        denied = _revoke_error(request, document.workspace_id, CAP_SHARE_LINK)
        if denied:
            return denied
        services.revoke_link(document, link_id)
        return StapelResponse(status=204)


class _BearerViewBase(SerializerSeamMixin, APIView):
    """Shared machinery of the ``/shared/<token>`` read path.

    No DRF permission class: the anonymity axis is a per-request decision
    (``LINK["ANONYMOUS"]``), and a class attribute cannot read settings at
    request time. With anonymous redemption off — the shipped default — an
    unauthenticated presenter is answered 401 ("sign in"), which is a
    different fact from 403 ("this is not yours") and the only one that
    tells the holder of a good link what to do next.

    Every refusal AFTER that is 404, never 403: a dead token that answers
    differently from a nonexistent one is an oracle a guesser can grind.
    """

    permission_classes = []

    def _resolve(self, request, token):
        """``((document, link, level), None)`` or ``(None, error_response)``."""
        user = getattr(request, "user", None)
        authenticated = bool(user is not None and getattr(user, "is_authenticated", False))
        if not authenticated and not link_settings().get("ANONYMOUS"):
            return None, StapelErrorResponse(401, ERR_401_SHARE_AUTH)

        document, link = services.get_link_by_token(token)
        principal = Principal.from_request(request, link_token=token)
        verdict = authorize(
            workspace_id=document.workspace_id,
            principal=principal,
            action="view",
            document=document,
        )
        if verdict == UNAVAILABLE:
            return None, StapelErrorResponse(503, ERR_503_WORKSPACES)
        if verdict != ALLOW:
            return None, StapelErrorResponse(404, ERR_404_DOCUMENT)

        level, _ = granted_level(
            workspace_id=document.workspace_id, principal=principal, document=document
        )
        if link.is_live:
            # Stamped only for a live link: a member who happens to open a
            # revoked one was let in by their membership, not by the link,
            # and recording that as a redemption would forge the audit.
            services.redeem_link(link)
        return (document, link, level or LEVEL_VIEW), None


@extend_schema(tags=["Docs / sharing"])
class SharedDocumentView(_BearerViewBase):
    """The bearer's view of a document — stripped (axis §6).

    Title, type and shape; no tree, no workspace, no owner, no revisions. A
    link grants a document, not a seat, and history is withheld besides:
    an old revision can hold text that was deleted on purpose since.
    """

    response_serializer_class = SharedDocumentSerializer

    @extend_schema(responses={200: SharedDocumentSerializer})
    @_maps_docs_errors
    def get(self, request, token):
        resolved, denied = self._resolve(request, token)
        if denied:
            return denied
        document, _link, level = resolved
        return StapelResponse(
            self.get_response_serializer_class()(present_shared_document(document, level))
        )


@extend_schema(tags=["Docs / sharing"])
class SharedContentView(_BearerViewBase):
    """The bearer's read of the current body. Read-only by construction:
    there is no PUT here, and an anonymous presenter could not write through
    one anyway (axis §6)."""

    @extend_schema(responses=_RANGED_BYTES)
    @_maps_docs_errors
    def get(self, request, token):
        resolved, denied = self._resolve(request, token)
        if denied:
            return denied
        document, _link, _level = resolved
        # No user is passed on purpose: a bearer is not a member, and a
        # document they opened must not surface in anybody's recents.
        body, mime, head_seq = services.read_content(document)
        response = _content_stream_response(request, body, mime)
        response["ETag"] = f'"{head_seq}"'
        response["X-Docs-Head-Seq"] = str(head_seq)
        return response


@extend_schema(tags=["Docs / sharing"])
class SharedDownloadView(_BearerViewBase):
    """Presigned GET URL for the bearer's copy of the current body."""

    response_serializer_class = DownloadUrlSerializer

    @extend_schema(responses={200: DownloadUrlSerializer})
    @_maps_docs_errors
    def get(self, request, token):
        resolved, denied = self._resolve(request, token)
        if denied:
            return denied
        document, _link, _level = resolved
        url = services.document_download_url(document)
        return StapelResponse(
            self.get_response_serializer_class()(present_download_url(url))
        )


@extend_schema(tags=["Docs / sharing"])
class SharedArchiveView(_BearerViewBase):
    """The bearer's browse of a shared zip — same listing, same caps."""

    response_serializer_class = ArchiveListingSerializer

    @extend_schema(responses={200: ArchiveListingSerializer})
    @_maps_docs_errors
    def get(self, request, token):
        resolved, denied = self._resolve(request, token)
        if denied:
            return denied
        document, _link, _level = resolved
        listing = archives.list_entries(document)
        return StapelResponse(
            self.get_response_serializer_class()(present_archive_listing(listing))
        )


@extend_schema(tags=["Docs / sharing"])
class SharedArchiveEntryView(_BearerViewBase):
    """One member of a shared zip for the bearer — the extraction path and
    every ceiling are identical to the member endpoint (axis §6: a link
    grants the document's viewers, never a wider byte budget)."""

    @extend_schema(
        parameters=[
            OpenApiParameter(
                name="path", type=str, location=OpenApiParameter.QUERY, required=True,
            )
        ],
        responses=_BYTES,
    )
    @_maps_docs_errors
    def get(self, request, token):
        resolved, denied = self._resolve(request, token)
        if denied:
            return denied
        document, _link, _level = resolved
        query = ArchiveEntryQuerySerializer(data=request.query_params)
        if not query.is_valid():
            return StapelErrorResponse(400, ERR_400_BAD_REQUEST)
        return _archive_entry_response(
            request, document, query.validated_data["path"]
        )
