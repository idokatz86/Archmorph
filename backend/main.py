"""
Archmorph Backend API v3.0.0
Cloud Architecture Translator to Azure — Full Services Catalog
Enterprise-ready with Authentication, Analytics, AI Assistant, Roadmap, and Observability
"""

# ── Structured JSON logging (must be configured before any logger is used) ──
from logging_config import configure_logging, correlation_id_var  # noqa: E402

configure_logging()

from fastapi import FastAPI, Request  # noqa: E402
from fastapi.routing import APIRoute  # noqa: E402
from fastapi.middleware.cors import CORSMiddleware  # noqa: E402
from starlette.middleware.base import BaseHTTPMiddleware  # noqa: E402
from starlette.middleware.gzip import GZipMiddleware  # noqa: E402
from contextlib import asynccontextmanager  # noqa: E402
from datetime import datetime, timezone  # noqa: E402
import os  # noqa: E402
import logging  # noqa: E402
import time  # noqa: E402
import uuid  # noqa: E402
import hashlib  # noqa: E402
import concurrent.futures  # noqa: E402
import asyncio  # noqa: E402
from urllib.parse import urlsplit  # noqa: E402

from slowapi.errors import RateLimitExceeded  # noqa: E402
from starlette.responses import JSONResponse as _JSONResponse  # noqa: E402
from csrf import requires_csrf_check, csrf_token_valid  # noqa: E402
from analysis_payload_bounds import MAX_RESTORE_BODY_BYTES  # noqa: E402


class RestoreBodyTooLarge(Exception):
    """Internal signal raised before restore request parsing."""


class RestoreBodyLimitMiddleware:
    """Bound restore bodies while ASGI receive chunks are still raw bytes."""

    def __init__(self, app, *, max_bytes: int = MAX_RESTORE_BODY_BYTES):
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http" or not str(scope.get("path", "")).endswith(
            "/restore-session"
        ):
            await self.app(scope, receive, send)
            return

        headers = {
            key.lower(): value
            for key, value in scope.get("headers", [])
        }
        raw_length = headers.get(b"content-length")
        if raw_length is not None:
            try:
                if int(raw_length) > self.max_bytes:
                    await self._reject(scope, receive, send)
                    return
            except ValueError:
                await self._reject(scope, receive, send, status_code=400)
                return

        received = 0

        async def limited_receive():
            nonlocal received
            message = await receive()
            if message.get("type") == "http.request":
                received += len(message.get("body", b""))
                if received > self.max_bytes:
                    raise RestoreBodyTooLarge
            return message

        try:
            await self.app(scope, limited_receive, send)
        except RestoreBodyTooLarge:
            await self._reject(scope, receive, send)

    @staticmethod
    async def _reject(scope, receive, send, *, status_code: int = 413):
        response = _JSONResponse(
            status_code=status_code,
            content={
                "error": {
                    "code": "PAYLOAD_TOO_LARGE" if status_code == 413 else "BAD_REQUEST",
                    "message": (
                        "Restore request body is too large"
                        if status_code == 413
                        else "Invalid Content-Length"
                    ),
                    "details": {},
                    "correlation_id": "",
                }
            },
        )
        await response(scope, receive, send)


def _rate_limit_exceeded_handler(request: Request, exc: RateLimitExceeded) -> _JSONResponse:
    """Return a standardised 429 error envelope with a ``Retry-After`` header (#848).

    Uses the same ``error`` envelope shape as all other 4xx/5xx responses so clients
    have a uniform structure to parse.  ``Retry-After`` is injected by SlowAPI's
    header middleware after this handler runs.
    """
    # SlowAPI may or may not attach retry_after — default to 60 seconds.
    retry_after: int = 60
    try:
        view_rate_limit = getattr(request.state, "view_rate_limit", None)
        if view_rate_limit:
            # (limit, remaining, reset_time_epoch) — reset_time is what we want
            retry_after = max(1, int(view_rate_limit[2] - __import__("time").time()))
    except Exception:
        pass

    from logging_config import correlation_id_var
    response = _JSONResponse(
        status_code=429,
        content={
            "error": {
                "code": "RATE_LIMITED",
                "message": (
                    f"Rate limit exceeded: {exc.detail}. "
                    f"Retry after {retry_after} second(s)."
                ),
                "details": {"retry_after_seconds": retry_after},
                "correlation_id": correlation_id_var.get(""),
            }
        },
    )
    response.headers["Retry-After"] = str(retry_after)
    # Let SlowAPI also inject its X-RateLimit-* headers
    if hasattr(request.app.state, "limiter"):
        try:
            response = request.app.state.limiter._inject_headers(
                response, getattr(request.state, "view_rate_limit", None)
            )
        except Exception:
            pass
    return response

# ── Azure Monitor / Application Insights ──
APPLICATIONINSIGHTS_CONNECTION_STRING = os.getenv("APPLICATIONINSIGHTS_CONNECTION_STRING", "")
if APPLICATIONINSIGHTS_CONNECTION_STRING:
    try:
        from azure.monitor.opentelemetry import configure_azure_monitor
        configure_azure_monitor(connection_string=APPLICATIONINSIGHTS_CONNECTION_STRING)
        logging.getLogger(__name__).info("Application Insights telemetry enabled")
    except Exception as exc:
        logging.getLogger(__name__).warning("App Insights init failed: %s", exc)
else:
    logging.getLogger(__name__).info("APPLICATIONINSIGHTS_CONNECTION_STRING not set — telemetry disabled")

# Deep OTEL auto-instrumentation (#502)
from otel_instrumentation import configure_auto_instrumentation  # noqa: E402
configure_auto_instrumentation()

from database import init_db  # noqa: E402
from version import __version__  # noqa: E402
from service_updater import start_scheduler, stop_scheduler  # noqa: E402
from usage_metrics import (  # noqa: E402
    apply_durable_purge_fences as apply_usage_purge_fences,
    flush_metrics,
)
from restore_grant_cleanup import restore_grant_cleanup_lifecycle  # noqa: E402
from analytics import track_request_latency  # noqa: E402
from observability import (  # noqa: E402
    increment_counter as obs_increment_counter,
    record_histogram as obs_record_histogram,
)
from icons.routes import router as icon_router  # noqa: E402

# Shared state — re-exported for backward compatibility (tests import these from main)
from routers.shared import (  # noqa: E402, F401
    IMAGE_STORE,
    SESSION_STORE,
    SHARE_STORE,
    limiter,
)

# Routers
from routers.health import router as health_router  # noqa: E402
from routers.diagrams import router as diagrams_router  # noqa: E402
from routers.projects import router as projects_router  # noqa: E402
from routers.analysis import router as analysis_router  # noqa: E402
from routers.iac_routes import router as iac_routes_router  # noqa: E402
from routers.hld_routes import router as hld_routes_router
from routers.agents import router as agents_router  # noqa: E402
from routers.executions import router as executions_router  # noqa: E402
from routers.agent_memory import router as agent_memory_router  # noqa: E402
from routers.policies import router as policies_router  # noqa: E402
from routers.models import router as models_router  # noqa: E402
from routers.insights import router as insights_router  # noqa: E402
from routers.sharing import router as sharing_router  # noqa: E402
from routers.infra import domain_router as infra_router  # noqa: E402
from routers.infra_import import router as infra_import_router  # noqa: E402
from routers.suggestions import router as suggestions_router  # noqa: E402
from routers.services import router as services_router  # noqa: E402
from routers.admin import domain_router as admin_router  # noqa: E402
from routers.chat import router as chat_router  # noqa: E402
from routers.roadmap import router as roadmap_router  # noqa: E402
from routers.samples import router as samples_router  # noqa: E402
from routers.templates import router as templates_router  # noqa: E402
from routers.feedback import router as feedback_router  # noqa: E402
from routers.auth import router as auth_router  # noqa: E402
from routers.versioning import router as versioning_router  # noqa: E402
from routers.terraform import router as terraform_router  # noqa: E402
from routers.jobs import router as jobs_router  # noqa: E402
from routers.credentials import router as credentials_router  # noqa: E402
from routers.tf_backend import router as tf_backend_router  # noqa: E402
from routers.drift import router as drift_router  # noqa: E402
from routers.scanner_routes import router as scanner_router  # noqa: E402
from routers.deploy import router as deploy_router  # noqa: E402
from routers.deployments import router as deployments_router  # noqa: E402
from routers.cost_routes import router as cost_router  # noqa: E402
from routers.timeline_routes import router as timeline_router  # noqa: E402
from routers.report_routes import router as report_router  # noqa: E402
from routers.api_keys_routes import router as api_keys_router  # noqa: E402
from routers.webhook_routes import router as webhook_routes_router  # noqa: E402
from routers.integrations_routes import router as integrations_router  # noqa: E402
from routers.github_integration import router as github_integration_router  # noqa: E402
from routers.sku_routes import router as sku_router  # noqa: E402
from routers.provenance import router as provenance_router  # noqa: E402
from routers.network_routes import router as network_router  # noqa: E402
from routers.share_routes import router as share_routes_router  # noqa: E402
from routers.diff_routes import router as diff_routes_router  # noqa: E402
from routers.terraform_import_routes import router as terraform_import_router  # noqa: E402
from routers.cost_comparison_routes import router as cost_comparison_router  # noqa: E402
from routers.collaboration_routes import router as collaboration_router  # noqa: E402
from routers.replay_routes import router as replay_router  # noqa: E402
from routers.workspaces import router as workspaces_router  # noqa: E402
from routers.review_queue import router as review_queue_router  # noqa: E402
from routers.v1 import V1CompatibilityHeadersMiddleware, V1RouterSpec, build_v1_router  # noqa: E402
from api_versioning import VersionMiddleware  # noqa: E402
from auth import get_user_from_request_headers, request_has_untrusted_swa_principal  # noqa: E402
from audit_logging import audit_logger, AuditEventType  # noqa: E402, F401
from error_envelope import register_error_handlers  # noqa: E402
from job_queue import durable_job_worker  # noqa: E402
from routers.diagrams import _run_analysis_job  # noqa: E402
from routers.iac_routes import _run_iac_job  # noqa: E402
from routers.hld_routes import _run_hld_job  # noqa: E402

logger = logging.getLogger(__name__)

def _configured_cors_origins() -> list[str]:
    """Return explicit deployment origins plus local-only development origins.

    Production and staging intentionally have no source-code hostname fallback:
    an omitted ``ALLOWED_ORIGINS`` value fails closed with no cross-origin access.
    """
    origins = [
        origin.strip()
        for origin in os.getenv("ALLOWED_ORIGINS", "").split(",")
        if origin.strip()
    ]
    if os.getenv("ENVIRONMENT", "production").lower() in {"dev", "development"}:
        origins.extend(["http://localhost:5173", "http://localhost:3000"])
    return list(dict.fromkeys(origins))


ALLOWED_ORIGINS = _configured_cors_origins()


def _normalize_host(value: str | None) -> str:
    if not value:
        return ""

    candidate = value.strip().rstrip(".")
    if not candidate:
        return ""

    first_value = candidate.split(",", 1)[0].strip()
    parsed = urlsplit(first_value if "://" in first_value else f"https://{first_value}")
    host = parsed.netloc or parsed.path
    return host.split("@", 1)[-1].split(":", 1)[0].lower()


def _trusted_front_door_hosts() -> set[str]:
    return {
        normalized
        for raw_value in os.getenv("TRUSTED_FRONT_DOOR_HOSTS", "").split(",")
        if (normalized := _normalize_host(raw_value))
    }


def _trusted_front_door_fdid() -> str:
    return os.getenv("TRUSTED_FRONT_DOOR_FDID", "").strip().lower()


def _origin_lock_enabled() -> bool:
    return (
        os.getenv("ENVIRONMENT", "production").lower() == "production"
        and bool(_trusted_front_door_fdid())
    )


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Startup/shutdown lifecycle manager."""
    logger.info("Starting Archmorph API %s — production mode", __version__)
    start_scheduler()

    # ── Parallel startup tasks: schema verification/local init + icons ──
    async def _init_database():
        try:
            await asyncio.to_thread(init_db)
            from database import database_readiness

            readiness = await asyncio.to_thread(database_readiness)
            if readiness["production_like"] and not readiness["ready_for_production"]:
                raise RuntimeError("Required PostgreSQL dependency is unavailable")
            logger.info("Database layer initialized and schema head verified")
        except Exception as exc:
            from database import database_readiness

            readiness = database_readiness()
            if readiness["production_like"] or readiness["enforce_postgres"]:
                raise RuntimeError("Required PostgreSQL dependency is unavailable") from exc
            logger.warning("Database init failed in non-production mode: %s", exc)

    async def _init_icons():
        try:
            from icons.registry import load_builtin_packs, _load_from_disk
            if not await asyncio.to_thread(_load_from_disk):
                loaded = await asyncio.to_thread(load_builtin_packs)
                logger.info("Auto-loaded %d built-in icon packs", loaded)
            else:
                logger.info("Icon registry restored from disk")
        except Exception as exc:  # noqa: BLE001
            logger.warning("Icon auto-load skipped: %s", exc)

    await asyncio.gather(_init_database(), _init_icons())
    from openai_client import apply_durable_purge_fences as apply_response_cache_fences
    from versioning import apply_durable_purge_fences as apply_version_fences

    await asyncio.gather(
        asyncio.to_thread(apply_usage_purge_fences),
        asyncio.to_thread(apply_response_cache_fences),
        asyncio.to_thread(apply_version_fences),
    )

    from session_store import session_store_readiness

    session_readiness = await asyncio.to_thread(session_store_readiness)
    if session_readiness["require_redis"] and not session_readiness["ready_for_horizontal_scale"]:
        raise RuntimeError("Required Redis dependency is unavailable")
    from routers.shared import rate_limit_readiness

    limiter_readiness = rate_limit_readiness()
    if not limiter_readiness["ready"]:
        raise RuntimeError("Shared rate-limit storage is required for this deployment")

    # ── Thread pool sizing (#177) ──
    # GPT vision calls use asyncio.to_thread() which shares the default executor.
    # Default pool is min(32, os.cpu_count()+4) — too low for I/O-bound GPT calls
    # that can block 5-30s each.  Size for 4 workers × ~8 concurrent GPT calls.
    _THREAD_POOL_SIZE = int(os.getenv("THREAD_POOL_SIZE", "40"))
    _executor = concurrent.futures.ThreadPoolExecutor(
        max_workers=_THREAD_POOL_SIZE,
        thread_name_prefix="archmorph-worker",
    )
    asyncio.get_running_loop().set_default_executor(_executor)
    logger.info("Thread pool configured: %d workers", _THREAD_POOL_SIZE)

    durable_job_worker.register("analyze", _run_analysis_job)
    durable_job_worker.register("generate_iac", _run_iac_job)
    durable_job_worker.register("generate_hld", _run_hld_job)
    reconciliation = await durable_job_worker.start()
    logger.info(
        "Durable job worker started (recovered=%d, failed=%d)",
        len(reconciliation["recovered"]),
        len(reconciliation["failed"]),
    )
    await restore_grant_cleanup_lifecycle.start()

    try:
        yield
    finally:
        logger.info("Shutting down Archmorph API")
        await durable_job_worker.stop()
        await restore_grant_cleanup_lifecycle.stop()
        stop_scheduler()
        flush_metrics()
        _executor.shutdown(wait=False)


app = FastAPI(
    title="Archmorph API",
    description=(
        "AI-powered Cloud Architecture Translator to Azure.\n\n"
        "## Authentication\n\n"
        "All endpoints require an API key passed via the `X-API-Key` header.\n"
        "Generate keys at `POST /api/keys`.\n\n"
        "## Webhooks\n\n"
        "Subscribe to real-time events (analysis completed, IaC generated, etc.) "
        "via `POST /api/webhooks`. Deliveries include HMAC-SHA256 signatures "
        "in the `X-Archmorph-Signature` header.\n\n"
        "## Integrations\n\n"
        "Push analysis results to Slack, Microsoft Teams, Jira, and GitHub "
        "via the `/api/integrations/*` endpoints.\n\n"
        "## Rate Limiting\n\n"
        "Default: 200 requests/minute per IP. "
        "Per-key limits are configurable at key creation time."
    ),
    version=__version__,
    lifespan=lifespan,
)
app.add_middleware(RestoreBodyLimitMiddleware)

# ─────────────────────────────────────────────────────────────
# CORS configuration — validated at startup (#846)
# ─────────────────────────────────────────────────────────────
_CORS_ALLOW_CREDENTIALS = False  # Never enable credentials with wildcard origins

def _validate_cors_config(
    allow_origins: list[str],
    allow_credentials: bool,
    *,
    environment: str | None = None,
) -> None:
    """Reject unsafe or incomplete CORS configuration before serving traffic.

    Production and staging accept only explicit HTTPS origins. Development/test
    can opt into local HTTP origins, but wildcard credentials remain forbidden.
    """
    if allow_credentials and "*" in allow_origins:
        raise RuntimeError(
            "CORS security misconfiguration: wildcard origin ('*') cannot be combined "
            "with allow_credentials=True.  Browsers reject such responses and this "
            "configuration exposes credentials to any origin.  "
            "Set ALLOWED_ORIGINS to explicit origins or disable credentials."
        )

    runtime_environment = (environment or os.getenv("ENVIRONMENT", "production")).lower()
    if runtime_environment not in {"prod", "production", "staging"}:
        return
    if not allow_origins:
        raise RuntimeError(
            "CORS security misconfiguration: ALLOWED_ORIGINS must contain at least one "
            f"explicit HTTPS origin in {runtime_environment}."
        )

    for origin in allow_origins:
        if origin in {"*", "null"}:
            raise RuntimeError("CORS security misconfiguration: wildcard and null origins are forbidden")
        try:
            parsed = urlsplit(origin)
            port = parsed.port
        except ValueError as exc:
            raise RuntimeError("CORS security misconfiguration: malformed origin") from exc
        hostname = (parsed.hostname or "").lower()
        if (
            parsed.scheme != "https"
            or not parsed.netloc
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path
            or parsed.query
            or parsed.fragment
            or port not in {None, 443}
            or hostname in {"localhost", "127.0.0.1", "::1"}
            or hostname.endswith(".localhost")
        ):
            raise RuntimeError(
                "CORS security misconfiguration: production/staging origins must be "
                "canonical HTTPS origins without credentials, paths, queries, fragments, "
                "local hosts, or non-default ports"
            )

_validate_cors_config(ALLOWED_ORIGINS, _CORS_ALLOW_CREDENTIALS)

# Issue #174 — Standardized error envelope for all 4xx/5xx responses
register_error_handlers(app)

# Rate limiter
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

# CORS — strict origin list, minimal methods/headers
app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=_CORS_ALLOW_CREDENTIALS,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
    allow_headers=["Content-Type", "Authorization", "X-API-Key", "X-CSRF-Token", "X-Export-Capability"],
    expose_headers=[
        "X-Artifact-SHA256",
        "X-Artifact-ID",
        "X-Analysis-Version-ID",
        "X-Export-Capability-Next",
        "ETag",
    ],
    max_age=3600,  # Cache preflight for 1 hour
)


# ─────────────────────────────────────────────────────────────
# Consolidated Request Middleware (#177 — perf: 4→1 ASGI layers)
# Combines: security headers, correlation ID, latency tracking,
# and audit logging into a single BaseHTTPMiddleware dispatch.
# ─────────────────────────────────────────────────────────────
class ArchmorphMiddleware(BaseHTTPMiddleware):
    """Single middleware layer for cross-cutting concerns.

    Eliminates 4× BaseHTTPMiddleware wrapping overhead by merging
    SecurityHeaders, CorrelationId, LatencyTracking, and Audit into one.
    """

    _AUDIT_SKIP = frozenset({
        "/health", "/healthz", "/readyz", "/api/health", "/api/schema-compatibility", "/favicon.ico",
        "/openapi.json", "/docs", "/redoc",
    })
    _ORIGIN_LOCK_SKIP = frozenset({
        "/healthz",
        "/readyz",
        "/api/schema-compatibility",
    })

    @staticmethod
    def _client_ip(request: Request) -> str:
        return request.client.host if request.client and request.client.host else "unknown"

    @staticmethod
    def _daily_guest_session_id(request: Request, ip_address: str) -> str:
        day = datetime.now(timezone.utc).strftime("%Y%m%d")
        user_agent = request.headers.get("user-agent", "")
        digest = hashlib.sha256(f"{day}|{ip_address}|{user_agent}".encode("utf-8")).hexdigest()[:16]
        return f"guest-{day}-{digest}"

    @staticmethod
    def _trusted_origin_error(correlation_id: str) -> _JSONResponse:
        return _JSONResponse(
            status_code=403,
            content={
                "error": {
                    "code": "TRUSTED_ORIGIN_REQUIRED",
                    "message": (
                        "Production traffic must arrive through the configured Azure Front Door "
                        "origin contract."
                    ),
                    "details": {"trusted_origin_required": True},
                    "correlation_id": correlation_id,
                }
            },
        )

    @classmethod
    def _validate_trusted_origin(cls, request: Request, correlation_id: str) -> _JSONResponse | None:
        if request.scope.get("path") in cls._ORIGIN_LOCK_SKIP or not _origin_lock_enabled():
            return None

        expected_fdid = _trusted_front_door_fdid()
        request_fdid = request.headers.get("X-Azure-FDID", "").strip().lower()
        if request_fdid != expected_fdid:
            return cls._trusted_origin_error(correlation_id)

        trusted_hosts = _trusted_front_door_hosts()
        if not trusted_hosts:
            return None

        host_candidates = {
            normalized
            for header_name in ("host", "x-forwarded-host", "x-original-host")
            if (normalized := _normalize_host(request.headers.get(header_name)))
        }
        if host_candidates.intersection(trusted_hosts):
            return None

        return cls._trusted_origin_error(correlation_id)

    @classmethod
    def _audit_actor_context(cls, request: Request) -> tuple[str, str, str]:
        ip_address = cls._client_ip(request)
        credential_context = getattr(request.state, "credential_context", None)
        if credential_context is None and request.headers.get("x-api-key"):
            try:
                from routers.shared import _authenticate_api_key, set_request_credential_context

                credential_context = set_request_credential_context(
                    request,
                    _authenticate_api_key(
                        request.headers.get("x-api-key"),
                        required=False,
                    ),
                )
            except Exception:
                credential_context = None
        if credential_context is not None and credential_context.kind.value in {
            "static",
            "managed",
        }:
            actor_id = credential_context.key_id or credential_context.principal_id
            return actor_id, "api_key", ip_address
        user = get_user_from_request_headers(request.headers)
        if user:
            from routers.shared import get_request_durable_principal

            principal = get_request_durable_principal(request)
            actor_id = (principal or {}).get("owner_user_id") or user.id
            return actor_id, "authenticated", ip_address

        session_id = cls._daily_guest_session_id(request, ip_address)
        return session_id, "guest", ip_address

    async def dispatch(self, request: Request, call_next):
        # ── Correlation ID ──
        cid = request.headers.get("X-Correlation-ID") or str(uuid.uuid4())
        token = correlation_id_var.set(cid)
        from routers.shared import _credential_context_var

        credential_token = _credential_context_var.set(None)

        start_time = time.perf_counter()
        try:
            if request_has_untrusted_swa_principal(request.headers):
                response = _JSONResponse(
                    status_code=401,
                    content={
                        "error": {
                            "code": "UNTRUSTED_SWA_PRINCIPAL",
                            "message": "x-ms-client-principal is not accepted on this deployment. Use the standard sign-in flow through the trusted frontend.",
                            "details": {},
                            "correlation_id": cid,
                        }
                    },
                )
            else:
                trusted_origin_error = self._validate_trusted_origin(request, cid)
                if trusted_origin_error is not None:
                    response = trusted_origin_error
                elif requires_csrf_check(request) and not csrf_token_valid(request):
                    response = _JSONResponse(
                        status_code=403,
                        content={
                            "error": {
                                "code": "CSRF_TOKEN_MISSING_OR_INVALID",
                                "message": "Missing or invalid CSRF token",
                                "details": {},
                                "correlation_id": cid,
                            }
                        },
                    )
                else:
                    response = await call_next(request)
        finally:
            correlation_id_var.reset(token)
            _credential_context_var.reset(credential_token)

        duration_ms = (time.perf_counter() - start_time) * 1000

        # ── Security Headers (#377) ──
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        response.headers["X-XSS-Protection"] = "0"
        response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
        response.headers["Content-Security-Policy"] = "default-src 'self'; frame-ancestors 'none'"
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
        response.headers["X-Correlation-ID"] = cid
        response.headers["X-Response-Time"] = f"{duration_ms:.2f}ms"

        # ── Latency Tracking ──
        endpoint = request.url.path
        method = request.method
        status = response.status_code

        # ── Cache-Control for read-only endpoints (#376) ──
        if method == "GET" and 200 <= status < 300:
            if "/services" in endpoint or "/roadmap" in endpoint:
                response.headers["Cache-Control"] = "public, max-age=300, stale-while-revalidate=60"
            elif "/health" in endpoint:
                response.headers["Cache-Control"] = "no-cache"
            elif "/cost-estimate" in endpoint or "/cost-breakdown" in endpoint:
                response.headers["Cache-Control"] = "private, max-age=120"

        logger.info(
            "request completed",
            extra={
                "http_method": method,
                "http_path": endpoint,
                "http_status": status,
                "duration_ms": round(duration_ms, 2),
            },
        )

        try:
            request_tags = {"method": method, "path": endpoint, "status": str(status)}
            if endpoint.endswith("/generate"):
                request_tags["format"] = request.query_params.get("format", "unknown")
            if endpoint.endswith("/export-diagram"):
                request_tags["format"] = request.query_params.get("format", "unknown")
                request_tags["dr_variant"] = request.query_params.get("dr_variant", "primary")
            track_request_latency(endpoint, method, duration_ms, status)
            obs_increment_counter(
                "http.requests.total", tags={"method": method, "path": endpoint}
            )
            obs_record_histogram(
                "http.request.duration_ms",
                duration_ms,
                tags=request_tags,
            )
            if status >= 400:
                obs_increment_counter(
                    "http.errors.total",
                    tags={"method": method, "path": endpoint, "status": str(status)},
                )
        except Exception as exc:  # nosec B110 - analytics must never break request handling
            logger.debug("middleware error: %s", exc)

        # ── Audit Logging ──
        if endpoint not in self._AUDIT_SKIP:
            try:
                actor_id, actor_kind, ip = self._audit_actor_context(request)
                audit_logger.log_api_access(
                    endpoint=endpoint,
                    method=method,
                    status_code=status,
                    latency_ms=duration_ms,
                    user_id=actor_id,
                    session_id=actor_id if actor_kind == "guest" else None,
                    ip_address=ip,
                    correlation_id=cid,
                    details={"actor_kind": actor_kind},
                )
            except Exception as exc:  # nosec B110 - audit must never break request handling
                logger.debug("audit error: %s", exc)

        # ── Audit completed ──
        return response


app.add_middleware(ArchmorphMiddleware)


# ─────────────────────────────────────────────────────────────
# API Version Header Middleware
# ─────────────────────────────────────────────────────────────
app.add_middleware(VersionMiddleware)

# ─────────────────────────────────────────────────────────────
# GZip Response Compression (Issue #181)
# Compress JSON responses > 1 KB — ~80-90% payload reduction
# ─────────────────────────────────────────────────────────────
app.add_middleware(GZipMiddleware, minimum_size=1000)

# ─────────────────────────────────────────────────────────────
# Include each runtime router exactly once. Domain routers own their children.
# ─────────────────────────────────────────────────────────────
MOUNTED_ROUTERS = (
    icon_router,
    health_router,
    diagrams_router,
    projects_router,
    analysis_router,
    iac_routes_router,
    hld_routes_router,
    agents_router,
    executions_router,
    agent_memory_router,
    policies_router,
    models_router,
    insights_router,
    sharing_router,
    infra_router,
    suggestions_router,
    services_router,
    admin_router,
    chat_router,
    roadmap_router,
    samples_router,
    templates_router,
    feedback_router,
    auth_router,
    versioning_router,
    jobs_router,
    credentials_router,
    cost_router,
    timeline_router,
    report_router,
    api_keys_router,
    webhook_routes_router,
    integrations_router,
    github_integration_router,
    sku_router,
    provenance_router,
    network_router,
    share_routes_router,
    diff_routes_router,
    cost_comparison_router,
    collaboration_router,
    replay_router,
    workspaces_router,
    review_queue_router,
)

for mounted_router in MOUNTED_ROUTERS:
    app.include_router(mounted_router)

# ─────────────────────────────────────────────────────────────
# API v1 Versioned Routes
#
# Public routers are the supported migration-workbench contract. Existing beta,
# admin, internal, and scaffold aliases remain explicit compatibility routes
# until their published sunset instead of being mirrored implicitly forever.
# ─────────────────────────────────────────────────────────────
V1_ROUTE_SPECS = [
    V1RouterSpec(health_router),
    V1RouterSpec(diagrams_router),
    V1RouterSpec(projects_router),
    V1RouterSpec(analysis_router),
    V1RouterSpec(iac_routes_router),
    V1RouterSpec(hld_routes_router),
    V1RouterSpec(insights_router),
    V1RouterSpec(services_router),
    V1RouterSpec(chat_router),
    V1RouterSpec(samples_router),
    V1RouterSpec(templates_router),
    V1RouterSpec(feedback_router),
    V1RouterSpec(auth_router),
    V1RouterSpec(jobs_router),
    V1RouterSpec(timeline_router),
    V1RouterSpec(report_router),
    V1RouterSpec(sku_router),
    V1RouterSpec(provenance_router),
    V1RouterSpec(network_router),
    V1RouterSpec(share_routes_router),
    V1RouterSpec(workspaces_router),
    V1RouterSpec(review_queue_router),
    V1RouterSpec(infra_import_router),
    V1RouterSpec(icon_router, stability="compatibility", rationale="Mixed public and admin icon-registry surface pending route split"),
    V1RouterSpec(agents_router, stability="compatibility", rationale="Agent platform surface is outside the core migration workbench"),
    V1RouterSpec(executions_router, stability="compatibility", rationale="Agent execution surface is outside the core migration workbench"),
    V1RouterSpec(agent_memory_router, stability="compatibility", rationale="Agent memory surface is outside the core migration workbench"),
    V1RouterSpec(policies_router, stability="compatibility", rationale="Agent policy surface is outside the core migration workbench"),
    V1RouterSpec(models_router, stability="compatibility", rationale="Model registry surface is outside the core migration workbench"),
    V1RouterSpec(suggestions_router, stability="compatibility", rationale="Mixed admin and beta suggestion surface pending route split"),
    V1RouterSpec(admin_router, stability="compatibility", rationale="Administrative operations are not part of the public API"),
    V1RouterSpec(roadmap_router, stability="compatibility", rationale="Product-roadmap helper routes are not a stable integration contract"),
    V1RouterSpec(versioning_router, stability="compatibility", rationale="Legacy transient diagram versioning pending durable workspace migration"),
    V1RouterSpec(terraform_router, stability="compatibility", rationale="Terraform helper is part of the infrastructure scaffold"),
    V1RouterSpec(credentials_router, stability="compatibility", rationale="Credential vault and provider validation remain scaffolded"),
    V1RouterSpec(terraform_import_router, stability="compatibility", rationale="Legacy format-specific imports are superseded by unified infrastructure import"),
    V1RouterSpec(tf_backend_router, stability="compatibility", rationale="Terraform state backend is an internal scaffold surface"),
    V1RouterSpec(drift_router, stability="compatibility", rationale="Drift workflow remains beta"),
    V1RouterSpec(scanner_router, stability="compatibility", rationale="Live cloud scanner remains scaffolded"),
    V1RouterSpec(deploy_router, stability="compatibility", rationale="Legacy deployment execution remains scaffolded"),
    V1RouterSpec(deployments_router, stability="compatibility", rationale="Deployment orchestration remains scaffolded"),
    V1RouterSpec(cost_router, stability="compatibility", rationale="Token and agent cost observability remains beta"),
    V1RouterSpec(api_keys_router, stability="compatibility", rationale="In-memory API key management is not a durable public contract"),
    V1RouterSpec(webhook_routes_router, stability="compatibility", rationale="Webhook management is outside the core migration workbench"),
    V1RouterSpec(integrations_router, stability="compatibility", rationale="Third-party integrations are outside the core migration workbench"),
    V1RouterSpec(github_integration_router, stability="compatibility", rationale="PR-based IaC integration remains planned"),
    V1RouterSpec(diff_routes_router, stability="compatibility", rationale="Transient architecture diff routes await durable workspace migration"),
    V1RouterSpec(cost_comparison_router, stability="compatibility", rationale="Multi-cloud cost comparison remains beta"),
    V1RouterSpec(collaboration_router, stability="compatibility", rationale="Real-time collaboration remains beta"),
    V1RouterSpec(replay_router, stability="compatibility", rationale="Migration replay remains beta"),
]
v1_router = build_v1_router(V1_ROUTE_SPECS)
app.include_router(v1_router)
app.add_middleware(
    V1CompatibilityHeadersMiddleware,
    compatibility_routes=tuple(
        route
        for route in v1_router.routes
        if isinstance(route, APIRoute)
        and getattr(route, "_archmorph_v1_compatibility", False)
    ),
)


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)  # nosec B104 # noqa: S104 - required for Docker container networking
