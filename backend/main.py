"""FastAPI backend for Resume Bullet Point Targeter.

This API provides endpoints for job management, resume handling,
and AI-powered resume analysis and suggestions.
"""

import asyncio
import logging
import os
import sys
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.middleware import SlowAPIMiddleware
from backend.limiter import limiter

# Configure root logger so all app loggers output to stdout
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    stream=sys.stdout,
)

# Add project root to path for imports
project_root = Path(__file__).parent.parent
sys.path.insert(0, str(project_root))

from backend.routers import jobs, resumes, analysis, search, bullets, analytics, domains, scheduler, admin
from backend.routers import auth as auth_router
from backend.routers import calibration as calibration_router
from backend.routers import targets as targets_router
from backend import auth
from src.database.db import init_db
from backend.services.webapp_scheduler import init_scheduler, shutdown_scheduler

# Initialize database
init_db()

# Check if we're in production mode (serving React build)
PRODUCTION = os.getenv("PRODUCTION", "false").lower() == "true"
frontend_build = project_root / "frontend" / "dist"

app = FastAPI(
    title="LaunchPad 💸 API",
    description="API for analyzing resumes against job descriptions and generating AI-powered suggestions",
    version="1.0.0"
)

app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)
app.add_middleware(SlowAPIMiddleware)


# Authentication gate. Registered after SlowAPI so it runs first (Starlette runs
# the last-added middleware outermost); CORS below wraps it so dev 401s still
# carry CORS headers. One middleware rather than a per-router Depends means a
# route added later is protected without anyone remembering to opt in.
@app.middleware("http")
async def require_auth(request: Request, call_next):
    if not auth.is_gated(request.url.path):
        return await call_next(request)

    mode = auth.auth_mode(auth.app_password(), auth.session_secret(), auth.is_production())
    if mode == auth.DISABLED:
        return await call_next(request)
    if mode == auth.MISCONFIGURED:
        # Fail closed: never serve data because a variable went missing.
        return JSONResponse(status_code=503, content={"detail": "Authentication is not configured"})

    import time
    if auth.verify_session_token(
        request.cookies.get(auth.SESSION_COOKIE), auth.session_secret(), int(time.time())
    ) or auth.secrets_match(
        auth.bearer_token(request.headers.get("authorization")), auth.admin_token()
    ):
        return await call_next(request)
    return JSONResponse(status_code=401, content={"detail": "Not authenticated"})


# CORS middleware for React frontend (only needed in dev mode)
if not PRODUCTION:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[
            "http://localhost:5173",  # Vite dev server
            "http://localhost:3000",  # Alternative dev server
            "http://127.0.0.1:5173",
        ],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

# Include routers
app.include_router(jobs.router, prefix="/api/jobs", tags=["jobs"])
app.include_router(resumes.router, prefix="/api/resumes", tags=["resumes"])
app.include_router(analysis.router, prefix="/api/analysis", tags=["analysis"])
app.include_router(search.router, prefix="/api/search", tags=["search"])
app.include_router(bullets.router, prefix="/api/bullets", tags=["bullets"])
app.include_router(analytics.router, prefix="/api/analytics", tags=["analytics"])
app.include_router(domains.router, prefix="/api/domains", tags=["domains"])
app.include_router(scheduler.router, prefix="/api/scheduler", tags=["scheduler"])
app.include_router(admin.router, prefix="/api/admin", tags=["admin"])
app.include_router(auth_router.router, prefix="/api/auth", tags=["auth"])
app.include_router(calibration_router.router, prefix="/api/calibration", tags=["calibration"])
app.include_router(targets_router.router, prefix="/api/targets", tags=["targets"])


# ============================================================================
# Lifecycle Events
# ============================================================================

async def _idle_model_unloader():
    """Periodically unload the NLP model when idle to reduce memory usage."""
    from backend.services.matcher_service import unload_if_idle
    while True:
        await asyncio.sleep(600)  # Check every 10 minutes
        try:
            unload_if_idle(idle_seconds=1800)  # Unload after 30 min idle
        except Exception as e:
            logging.getLogger(__name__).warning("Idle unloader error: %s", e)


@app.on_event("startup")
async def startup_event():
    """Initialize services on application startup."""
    logger = logging.getLogger(__name__)

    auth_state = auth.auth_mode(auth.app_password(), auth.session_secret(), auth.is_production())
    if auth_state == auth.ENFORCED:
        logger.info("Authentication: enforced")
    elif auth_state == auth.DISABLED:
        logger.warning("Authentication: DISABLED (no APP_PASSWORD/SESSION_SECRET; dev only)")
    else:
        logger.error("Authentication: MISCONFIGURED; API returns 503 until "
                     "APP_PASSWORD and SESSION_SECRET are both set")

    # Run pending database migrations before any ORM queries
    try:
        from sqlalchemy import text, inspect as sa_inspect
        from src.database.db import engine

        migrations = [
            # add_rematch_tracking (may already exist from earlier deploy)
            ("scheduled_searches", "resume_content_hash", "VARCHAR(64)"),
            ("scheduled_searches", "last_engine_version", "VARCHAR(20)"),
            # add_search_analytics_columns
            ("search_performance", "gemini_attempted", "INTEGER"),
            ("search_performance", "gemini_succeeded", "INTEGER"),
            ("search_performance", "gemini_failed", "INTEGER"),
            ("search_performance", "gemini_failure_reasons", "TEXT"),
            ("search_performance", "rematch_type", "VARCHAR(30)"),
            ("search_performance", "jobs_skipped", "INTEGER"),
            ("search_performance", "gemini_timing_summary", "TEXT"),
            # weekdays_only toggle for scheduled searches
            ("scheduled_searches", "weekdays_only", "BOOLEAN DEFAULT FALSE"),
            # user curation (heart/ignore) on match results
            ("match_results", "user_status", "VARCHAR(20)"),
            # repost detection
            ("job_postings", "is_repost", "BOOLEAN DEFAULT FALSE"),
            ("job_postings", "repost_count", "INTEGER DEFAULT 0"),
            # reposts re-scored per run — makes a dead repost filter self-reporting
            ("search_performance", "reposts_rematched", "INTEGER"),
            # calibration: role rating and location rated separately
            ("match_labels", "location_fit", "VARCHAR(10)"),
            # calibration: extra samples drawn after the first are numbered batches
            ("calibration_samples", "batch", "INTEGER DEFAULT 1"),
            # calibration: what held a role back (multi-select)
            ("match_labels", "reasons", "JSON"),
        ]

        # Whitelist valid table/column names to prevent injection
        _VALID_TABLES = {m[0] for m in migrations}
        _VALID_COLUMNS = {m[1] for m in migrations}

        with engine.connect() as conn:
            inspector = sa_inspect(conn)
            for table, col, col_type in migrations:
                try:
                    # Validate against whitelist
                    if table not in _VALID_TABLES or col not in _VALID_COLUMNS:
                        logger.warning(f"Migration skip {table}.{col}: not in whitelist")
                        continue
                    # Use SQLAlchemy inspector to check column existence
                    existing_cols = {c["name"] for c in inspector.get_columns(table)}
                    if col not in existing_cols:
                        conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {col} {col_type}"))
                        logger.info(f"Migration: added {table}.{col}")
                except Exception as col_err:
                    logger.debug(f"Migration skip {table}.{col}: {col_err}")
            conn.commit()
    except Exception as e:
        logger.warning(f"Auto-migration check failed (non-fatal): {e}")

    # Clean up stale search jobs left running from a previous crash/restart
    try:
        from src.database.db import SessionLocal
        from src.database.models import SearchJob, ScheduledSearch
        db = SessionLocal()

        # Mark stale web searches as failed
        stale = db.query(SearchJob).filter(SearchJob.status.in_(['running', 'pending'])).all()
        for job in stale:
            job.status = 'failed'
            job.error = 'Server restarted while search was in progress'
            logger.warning(f"Marked stale search {job.search_id} as failed")
        if stale:
            db.commit()

        # Check for scheduled searches that were interrupted (last_run_status still not set)
        # and send failure notification via Telegram
        stale_schedules = db.query(ScheduledSearch).filter(
            ScheduledSearch.last_run_status == 'running'
        ).all()
        for sched in stale_schedules:
            sched.last_run_status = 'error'
            logger.warning(f"Marked stale schedule '{sched.name}' as error (worker was killed)")
        if stale_schedules:
            db.commit()
            # Send Telegram notification for crashed scheduled searches
            try:
                from src.config import get_config
                import aiohttp
                config = get_config()
                bot_token = config.get("telegram.bot_token")
                chat_id = config.get("telegram.chat_id")
                if bot_token and chat_id:
                    for sched in stale_schedules:
                        message = (
                            f"❌ Scheduled Search Crashed: \"{sched.name}\"\n\n"
                            f"The worker was killed (timeout) during execution.\n"
                            f"The search has been marked as failed."
                        )
                        async with aiohttp.ClientSession() as session:
                            url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
                            await session.post(url, json={
                                'chat_id': chat_id,
                                'text': message,
                            })
                        logger.info(f"Sent crash notification for schedule '{sched.name}'")
            except Exception as notify_err:
                logger.error(f"Failed to send crash notification: {notify_err}")

        db.close()
    except Exception as e:
        logger.error(f"Failed to clean up stale searches: {e}")

    try:
        init_scheduler()
        logger.info("Scheduler service initialized")
    except Exception as e:
        logger.error(f"Failed to initialize scheduler: {e}")

    # Start background task that unloads the NLP model after 30 min of idle
    asyncio.create_task(_idle_model_unloader())


@app.on_event("shutdown")
async def shutdown_event():
    """Cleanup services on application shutdown."""
    import logging
    logger = logging.getLogger(__name__)
    try:
        shutdown_scheduler()
        logger.info("Scheduler service stopped")
    except Exception as e:
        logger.error(f"Error during scheduler shutdown: {e}")


@app.get("/api/health")
async def health_check():
    """Detailed health check with service status."""
    from sqlalchemy import text
    from fastapi.responses import JSONResponse
    from backend.routers.analysis import get_rewriter
    from src.database.db import SessionLocal

    # The Docker HEALTHCHECK calls this every 30 s: reuse the process-wide
    # rewriter rather than building a Gemini client per call.
    rewriter = get_rewriter()

    # Actually probe the database connection
    db_status = "connected"
    try:
        db = SessionLocal()
        try:
            db.execute(text("SELECT 1"))
        finally:
            db.close()
    except Exception:
        db_status = "unreachable"

    status = "ok" if db_status == "connected" else "degraded"
    status_code = 200 if db_status == "connected" else 503

    return JSONResponse(
        status_code=status_code,
        content={
            "status": status,
            "production": PRODUCTION,
            "services": {
                "database": db_status,
                "gemini": "available" if rewriter.is_available() else "not configured"
            }
        }
    )


# Production mode: Serve React build
if PRODUCTION and frontend_build.exists():
    # Mount static assets
    app.mount("/assets", StaticFiles(directory=str(frontend_build / "assets")), name="assets")

    # Serve index.html for all non-API routes (SPA routing)
    @app.get("/{full_path:path}")
    async def serve_spa(request: Request, full_path: str):
        """Serve React SPA for all non-API routes."""
        # Check if it's a static file
        file_path = frontend_build / full_path
        if file_path.exists() and file_path.is_file():
            return FileResponse(file_path)
        # Otherwise serve index.html for client-side routing
        return FileResponse(frontend_build / "index.html")
else:
    @app.get("/")
    async def root():
        """Health check endpoint (dev mode only)."""
        return {"status": "ok", "message": "LaunchPad 💸 API", "mode": "development"}


if __name__ == "__main__":
    import uvicorn
    # When running with reload, we must pass the app as a string
    # and ensure the module can be imported
    if os.getcwd() not in sys.path:
        sys.path.append(os.getcwd())
    
    uvicorn.run("backend.main:app", host="0.0.0.0", port=8000, reload=not PRODUCTION)
