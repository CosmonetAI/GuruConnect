import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from psycopg import Error as DatabaseError
from psycopg_pool import PoolTimeout

from .config import get_settings
from .connection_routes import router as connection_router
from .db import Database, one
from .enquiry_routes import router as enquiry_router
from .followup_email import internal_router as followup_internal_router
from .followup_email import router as followup_email_router
from .internal_routes import router as internal_router
from .middleware import RequestBoundary, security_headers
from .recording_routes import router as recording_router
from .routes import router as public_router
from .security import JWTVerifier
from .runtime import ProcessingRuntime
from .storage import Storage
from .transcript_routes import router as transcript_router
from .walkin_routes import router as walkin_router
from .telecrm_routes import router as telecrm_router

log = logging.getLogger("recorder.api")

# Catalog probes do not invoke workspace creation or write rate-limit records.
# The function from the final migration prevents a partially migrated database
# from reporting ready merely because it can accept a connection.
SCHEMA_READINESS_QUERY = """
select
    to_regclass('public.profiles') is not null
    and to_regclass('public.organisations') is not null
    and to_regclass('public.members') is not null
    and to_regclass('public.customers') is not null
    and to_regclass('public.chat_sessions') is not null
    and to_regclass('public.chat_messages') is not null
    and to_regclass('public.chat_recording_chunks') is not null
    and to_regclass('public.voice_session_notes') is not null
    and to_regclass('public.conversation_extractions') is not null
    and to_regclass('public.voice_ai_contexts') is not null
    and to_regclass('public.voice_sales_documents') is not null
    and to_regclass('public.catalogue_index_scopes') is not null
    and to_regclass('public.catalogue_index_snapshots') is not null
    and to_regclass('public.catalogue_index_items') is not null
    and to_regclass('public.invites') is not null
    and to_regclass('public.engine_connections') is not null
    and to_regclass('public.workspace_engine_settings') is not null
    and to_regclass('public.audit_events') is not null
    and exists(select 1 from information_schema.columns where table_schema='public' and table_name='audit_events' and column_name='member_id')
    and exists(select 1 from information_schema.columns where table_schema='public' and table_name='customers' and column_name='member_id')
    and exists(select 1 from information_schema.columns where table_schema='public' and table_name='chat_sessions' and column_name='organisation_id')
    and exists(select 1 from information_schema.columns where table_schema='public' and table_name='chat_sessions' and column_name='member_id')
    and to_regclass('public.transcript_versions') is not null
    and to_regclass('public.transcript_turns') is not null
    and to_regclass('public.translations') is not null
    and to_regclass('public.guruconnect_enquiries') is not null
    and to_regclass('public.guruconnect_walkin_visits') is not null
    and to_regclass('public.guruconnect_walkin_history') is not null
    and to_regclass('public.guruconnect_walkin_agents') is not null
    and to_regclass('public.guruconnect_walkin_recordings') is not null
    and to_regclass('public.guruconnect_missed_visitors') is not null
    and to_regclass('public.guruconnect_followup_email_deliveries') is not null
    and to_regclass('public.telecrm_events') is not null
    and to_regclass('recorder_private.conversation_requests') is not null
    and to_regprocedure('public.create_workspace(uuid,text)') is not null
    and to_regprocedure('public.allow_api_request(text,integer,integer)') is not null
    and to_regprocedure('recorder_private.version_job_guard()') is not null
    and to_regprocedure('public.resume_translation_job(uuid,uuid)') is not null
    and to_regprocedure('recorder_private.recording_owner_access_ready()') is not null
    and exists(select 1 from information_schema.columns where table_schema='public' and table_name='usage_records' and column_name='input_tokens')
    and exists(select 1 from information_schema.columns where table_schema='public' and table_name='usage_records' and column_name='output_tokens')
    and exists(select 1 from information_schema.columns where table_schema='public' and table_name='usage_records' and column_name='provider_model')
    as schema_ready
"""


def create_app(settings=None, *, allow_local=False):
    settings = settings or get_settings()
    if allow_local and settings.environment in {"development", "local"} and not settings.has_cloud_configuration:
        from .local_api import create_local_app
        return create_local_app(settings)

    # The independent SQLite workspace does not use the hosted sales graph or
    # Zoho database. Avoid loading that entire dependency tree on local startup.
    from app.main import bind_parent, stop_voice_live_tasks
    from app.zoho import refresh_loop as gg_refresh_loop

    @asynccontextmanager
    async def lifespan(app):
        log.info("api_starting environment=%s", settings.environment)
        await app.state.db.open()
        gg_refresh_task = asyncio.create_task(gg_refresh_loop())
        try:
            await app.state.processing.start()
            log.info("api_ready")
            yield
        finally:
            log.info("api_stopping")
            try:
                # Mounted FastAPI applications do not run their own lifespan.
                # Release sales analysis transactions before closing resources.
                await stop_voice_live_tasks()
                await app.state.processing.stop()
            finally:
                gg_refresh_task.cancel()
                await asyncio.gather(gg_refresh_task, return_exceptions=True)
                await app.state.db.close()

    app = FastAPI(title="ConnectCosmos API", version="1.0.0", lifespan=lifespan,
                  docs_url=None if settings.deployed else "/docs",
                  redoc_url=None if settings.deployed else "/redoc",
                  openapi_url=None if settings.deployed else "/openapi.json")
    app.state.settings = settings
    app.state.db = Database(settings)
    app.state.verifier = JWTVerifier(settings)
    app.state.storage = Storage(settings)
    app.state.processing = ProcessingRuntime(settings, database=app.state.db)
    app.add_middleware(CORSMiddleware, allow_origins=settings.cors_origins, allow_credentials=False,
                       allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
                       allow_headers=["Authorization", "Content-Type", "X-User-ID", "X-Workspace-ID", "X-Workspace-Member-ID", "X-TeleCRM-Key", "Idempotency-Key"],
                       expose_headers=["Content-Disposition", "X-Request-ID", "Content-Length", "X-Playback-Mode", "X-Playback-Start-Sample", "X-Playback-Sample-Rate"], max_age=600)

    app.add_middleware(RequestBoundary, settings=settings)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request, exc):
        # Pydantic's default error includes the submitted credential/input value.
        # Dynamic dictionary keys and validator messages can contain caller
        # secrets too. Only the fixed transport location and error type escape.
        errors = [{"location": [error["loc"][0]] if error["loc"] else [], "type": error["type"]} for error in exc.errors()]
        return JSONResponse({"detail": {"code": "validation_failed", "errors": errors}}, status_code=422)

    @app.exception_handler(Exception)
    async def unexpected_error(request: Request, exc):
        request_id = getattr(request.state, "request_id", "unavailable")
        # Never log exception text/traceback: provider and database exceptions
        # can embed credentials, signed URLs, customer text or request bodies.
        log.error("unexpected_error request_id=%s exception_type=%s", request_id, type(exc).__name__)
        return JSONResponse({"detail": {"code": "internal_error", "request_id": request_id}}, status_code=500,
                            headers=security_headers(settings, request_id))

    @app.exception_handler(DatabaseError)
    async def database_error(request, exc):
        code = "database_unavailable"
        status = 503
        message = "Retry after refreshing the durable state"
        if exc.sqlstate in {"23505", "23514", "23503", "40001", "40P01", "55P03"}:
            code, status = "conflicting_state", 409
        elif exc.sqlstate == "42501":
            code, status = "access_denied", 403
        elif exc.sqlstate in {"42P01", "42883", "42703"}:
            code = "database_schema_missing"
            message = "Database migration is required; contact the service administrator"
        log.warning("database_error code=%s sqlstate=%s", code, exc.sqlstate)
        return JSONResponse({"detail": {"code": code, "message": message}}, status_code=status)

    @app.exception_handler(PoolTimeout)
    async def pool_error(request, exc):
        return JSONResponse({"detail": {"code": "database_busy"}}, status_code=503, headers={"Retry-After": "3"})

    @app.get("/health")
    async def health():
        return {"status": "ok", "service": "api", "version": "1.0.0"}

    @app.get("/ready")
    async def ready():
        if not settings.configured:
            return JSONResponse({"status": "not_ready", "code": "configuration_missing"}, 503)
        try:
            # Readiness must remain bounded even while the connection pool is
            # waiting on an unreachable database or a stalled catalog query.
            async with asyncio.timeout(3):
                async with app.state.db.connection() as connection:
                    schema = await one(connection, SCHEMA_READINESS_QUERY)
            if not schema or not schema["schema_ready"]:
                return JSONResponse({"status": "not_ready", "code": "database_schema_missing"}, 503)
            if settings.embedded_processing_enabled and not app.state.processing.healthy:
                return JSONResponse({"status": "not_ready", "code": "processing_unavailable",
                                     "processing": app.state.processing.status()}, 503)
            return {"status": "ready"}
        except Exception:
            return JSONResponse({"status": "not_ready", "code": "database_unavailable"}, 503)

    for router in (public_router, recording_router, transcript_router, connection_router, internal_router,
                   enquiry_router, walkin_router, followup_email_router, followup_internal_router, telecrm_router):
        app.include_router(router)
    # One backend process serves both products. Existing ConnectCosmos routes
    # remain under /api/v1; the GG sales assistant keeps its /api routes.
    app.mount("/", bind_parent(app))
    return app

app = create_app(allow_local=True)
