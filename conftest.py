def pytest_configure(config):
    from django.conf import settings
    if not settings.configured:
        settings.configure(
            SECRET_KEY="test-secret-key-not-for-production",
            INSTALLED_APPS=[
                "django.contrib.contenttypes",
                "django.contrib.auth",
                "django.contrib.sessions",
                "django.contrib.admin",
                "django.contrib.messages",
                # Core's app: it is what registers the GDPR provider bridge
                # and its system checks, so `manage.py check` sees the same
                # wiring here that a host does.
                "stapel_core.django.apps.CommonDjangoConfig",
                "stapel_core.django.users",
                "rest_framework",
                "stapel_docs",
            ],
            AUTH_USER_MODEL="users.User",
            DATABASES={
                "default": {
                    "ENGINE": "django.db.backends.sqlite3",
                    "NAME": ":memory:",
                }
            },
            DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
            USE_TZ=True,
            ROOT_URLCONF="stapel_docs.tests.urls",
            CACHES={
                "default": {
                    "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
                }
            },
            # In-memory Channels layer so the realtime consumer tests can
            # exercise group fan-out without a broker (chat-harness pattern).
            # Read only by channels; inert for the HTTP-only tests.
            CHANNEL_LAYERS={
                "default": {"BACKEND": "channels.layers.InMemoryChannelLayer"},
            },
            # Synchronous in-process comm with schema validation ON, so the
            # committed contracts in schemas/ are enforced by the tests.
            STAPEL_BUS_BACKEND="stapel_core.bus.backends.memory.MemoryBus",
            STAPEL_COMM={
                "OUTBOX_ENABLED": False,
                "ACTION_TRANSPORT": "inprocess",
                "VALIDATE_SCHEMAS": True,
            },
            MIGRATION_MODULES={
                "users": None,
                "docs": None,
            },
            # The production authentication and error seams (what a host
            # mounts the views under): core's JWT authenticator is the only
            # place a delegated token is admitted, and its refusals render
            # through core's envelope. Session auth stays for the Django
            # test client's force_login paths.
            REST_FRAMEWORK={
                "DEFAULT_AUTHENTICATION_CLASSES": [
                    "stapel_core.django.jwt.authentication.JWTCookieAuthentication",
                    "rest_framework.authentication.SessionAuthentication",
                ],
                "EXCEPTION_HANDLER": "stapel_core.django.api.errors.stapel_exception_handler",
            },
        )
        import django
        django.setup()

        from stapel_core.comm.schemas import autoload_schemas
        autoload_schemas()


import pytest  # noqa: E402
from stapel_core.testing import delegation_context_clean  # noqa: E402,F401

# ── Workspace capability provider (test double for stapel-workspaces) ──
#
# authz.authorize() asks the `workspaces.check_capability` comm Function
# (fail-closed). Tests register this in-process provider backed by an
# explicit grant table: nothing is allowed until a test grants it, which
# keeps deny-by-default honestly exercised.

_CAPABILITY_GRANTS: dict[tuple[str, str], set] = {}

#: The workspace's connectors switch, as stapel-workspaces (>= 0.42.0) sends
#: it in every capability answer: ``True`` unless a test sets it, ``None``
#: drops the field (an older workspaces service).
_CONNECTORS_ALLOWED: dict[str, bool | None] = {}


def _check_capability(payload):
    connectors = _CONNECTORS_ALLOWED.get(payload["workspace_id"], True)
    extra = {} if connectors is None else {"connectors_allowed": connectors}
    granted = _CAPABILITY_GRANTS.get((payload["workspace_id"], payload["user_id"]))
    if not granted:
        return {"allowed": False, "role": None, **extra}
    cap = payload["capability"]
    allowed = (
        "*" in granted
        or cap in granted
        or any(g.endswith(".*") and cap.startswith(g[:-1]) for g in granted)
    )
    return {"allowed": allowed, "role": "owner" if allowed else None, **extra}


def pytest_sessionstart(session):
    from stapel_core.comm import register_function

    register_function("workspaces.check_capability", _check_capability)


@pytest.fixture
def grant_capabilities():
    """``grant(workspace_id, user_id, *caps)`` — no caps means all ("*")."""

    def _grant(workspace_id, user_id, *caps):
        _CAPABILITY_GRANTS[(str(workspace_id), str(user_id))] = set(caps) or {"*"}

    yield _grant
    _CAPABILITY_GRANTS.clear()


@pytest.fixture
def workspace_connectors():
    """``switch(workspace_id, allowed)`` — ``False`` switches connectors off
    for the workspace, ``None`` drops the field from the answer."""

    def _switch(workspace_id, allowed):
        _CONNECTORS_ALLOWED[str(workspace_id)] = allowed

    yield _switch
    _CONNECTORS_ALLOWED.clear()


@pytest.fixture(autouse=True)
def _isolate_capability_cache():
    """Capability verdicts are cached 30 s in the Django cache — flush per
    test so one test's allow/deny never leaks into the next."""
    from django.core.cache import cache

    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def api_client():
    from rest_framework.test import APIClient
    return APIClient()


# ── Delegated (read-only) tokens: stapel-core's real admission ─────────

#: The five read routes MODULE.md tells a host to allowlist, as path rules
#: against this harness's mount (``/docs/api/v1/…``).
_UUID_RE = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
DELEGATED_READ_RULES = (
    r"/docs/api/v1/documents",
    rf"/docs/api/v1/documents/{_UUID_RE}",
    rf"/docs/api/v1/documents/{_UUID_RE}/content",
    r"/docs/api/v1/folders",
    r"/docs/api/v1/search",
)
#: A host that allowlisted everything under the mount: what the library
#: must still refuse on its own.
DELEGATED_EVERYTHING_RULES = (r"/docs/.*",)


@pytest.fixture
def delegated_client():
    """``make(user, rules=DELEGATED_READ_RULES)`` -> an APIClient carrying a
    delegated token for *user* in the Authorization header, with the
    service configured to admit it for *rules* (core's ``STAPEL_DELEGATION``).
    """
    from django.test import override_settings
    from rest_framework.test import APIClient
    from stapel_core.django.jwt.provider import jwt_provider

    overrides = []

    def _make(user, rules=DELEGATED_READ_RULES):
        override = override_settings(
            STAPEL_DELEGATION={
                "ACCEPT": True,
                "SCOPES": {"docs.read": {"paths": list(rules)}},
            }
        )
        override.enable()
        overrides.append(override)
        token = jwt_provider.create_delegated_token(
            user, scope="docs.read", actor="test-assistant", session_id="sid-test"
        )
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
        return client

    yield _make
    for override in reversed(overrides):
        override.disable()
