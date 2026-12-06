"""
scraper-service — General-purpose scraping microservice (standalone).

Domain-agnostic. No trading logic, no financial context — all domain knowledge
stays in the calling service. Exposes HTTP and Playwright
scraping engines plus the Reddit / YouTube / News / social collectors.

The scraper source of truth lives in `trading-service/app/scraper/`; this repo's
`app/` tree is copied in at build time by deploy.sh (the same
build-time-mirror pattern lazy-agent-service uses), so there is exactly one copy
of the scraper logic to maintain. This entrypoint mounts ONLY the scraper
routers — none of the trading engine.

Runs on :8001 (the historical scraper-service port). Callers point their
SCRAPER_SERVICE_URL here.
"""

import logging
import os
from contextlib import asynccontextmanager

import hmac

from fastapi import Depends, FastAPI, Header, HTTPException

from app.scraper.api.routes import collect, health, scrape, stream
from app.scraper.core.session_manager import session_manager

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
)
logger = logging.getLogger("scraper-service")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Startup/shutdown lifecycle for the scraper service.

    session_manager also lazy-inits on first use, so a startup failure here can
    never wedge an external /scrape request — we log and continue rather than
    aborting boot.
    """
    try:
        await session_manager.startup()
        logger.info("scraper-service started (session_manager ready)")
    except Exception as e:  # pragma: no cover - defensive
        logger.error(f"session_manager.startup() failed; will lazy-init on demand: {e}")

    # Outside the try: whether this service is open to the LAN is worth saying
    # even when session_manager failed to start.
    if SCRAPER_API_KEY:
        if _allow_unauthenticated():
            logger.warning(
                "API key auth ENABLED (%s required on /scrape, /collect, /stream) — "
                "SCRAPER_ALLOW_UNAUTHENTICATED is ignored because SCRAPER_API_KEY is set.",
                _AUTH_HEADER,
            )
        else:
            logger.info("API key auth ENABLED (%s required on /scrape, /collect, /stream)", _AUTH_HEADER)
    elif _allow_unauthenticated():
        logger.warning(
            "API key auth DISABLED via SCRAPER_ALLOW_UNAUTHENTICATED — SCRAPER_API_KEY is unset, "
            "so every host that can reach :8001 can drive this API and make it fetch any URL. "
            "Use only for dev or staged key rollout; set SCRAPER_API_KEY to lock down."
        )
    else:
        logger.error(
            "API key auth FAILING CLOSED (HTTP 503 on /scrape, /collect, /stream) — "
            "SCRAPER_API_KEY is unset and SCRAPER_ALLOW_UNAUTHENTICATED is not enabled. "
            "Set SCRAPER_API_KEY (or SCRAPER_ALLOW_UNAUTHENTICATED=1 during staged rollout)."
        )
    yield
    try:
        await session_manager.shutdown()
    except Exception as e:  # pragma: no cover - defensive
        logger.error(f"session_manager.shutdown() failed: {e}")
    logger.info("scraper-service stopped")


# ── Authentication ───────────────────────────────────────────────────────────
# This service publishes :8001 on 0.0.0.0 of the NAS and will fetch any URL it
# is handed. Until this existed, every host on the LAN could drive the whole API
# with no credential.
#
# Fail closed by default: when SCRAPER_API_KEY is unset, every guarded route
# returns HTTP 503 unless an operator explicitly sets
# SCRAPER_ALLOW_UNAUTHENTICATED=1|true (dev or staged rollout only; logged as a
# loud WARNING at boot). Whenever SCRAPER_API_KEY IS set, it is always enforced
# with HTTP 401 even if SCRAPER_ALLOW_UNAUTHENTICATED=1 is also present.
# Staged rollout sequence:
#   1. Set SCRAPER_ALLOW_UNAUTHENTICATED=1 in scraper-service .env & deploy
#   2. Distribute matching SCRAPER_API_KEY to all callers and redeploy them
#   3. Set SCRAPER_API_KEY in scraper-service .env, remove the opt-out, restart
SCRAPER_API_KEY = os.getenv("SCRAPER_API_KEY", "").strip()
_AUTH_HEADER = "x-scraper-key"


def _allow_unauthenticated() -> bool:
    """Explicit opt-in escape hatch (`SCRAPER_ALLOW_UNAUTHENTICATED=1|true`) for dev/staged rollout."""
    return (os.getenv("SCRAPER_ALLOW_UNAUTHENTICATED") or "").strip().lower() in ("1", "true")


async def require_api_key(x_scraper_key: str = Header(default="")) -> None:
    """Reject requests without the shared secret; fail closed (503) when unset.

    When `SCRAPER_API_KEY` is configured it is ALWAYS enforced (even if
    `SCRAPER_ALLOW_UNAUTHENTICATED` is set). When unset, requests fail closed
    with HTTP 503 unless `SCRAPER_ALLOW_UNAUTHENTICATED` is explicitly set to
    `1` or `true`. `/health` never depends on this so Docker's local `wget`
    healthcheck keeps working.
    """
    if SCRAPER_API_KEY:
        # compare_digest over UTF-8 bytes: avoids timing leaks and avoids TypeError
        # (HTTP 500) when a caller sends non-ASCII latin-1 header characters.
        if not hmac.compare_digest(
            (x_scraper_key or "").encode("utf-8", "replace"),
            SCRAPER_API_KEY.encode("utf-8"),
        ):
            raise HTTPException(status_code=401, detail=f"missing or invalid {_AUTH_HEADER}")
        return
    if _allow_unauthenticated():
        return
    raise HTTPException(
        status_code=503,
        detail="SCRAPER_API_KEY is not configured; set SCRAPER_API_KEY or opt in with SCRAPER_ALLOW_UNAUTHENTICATED=1",
    )


app = FastAPI(
    title="scraper-service",
    description=(
        "General-purpose scraping microservice. Domain-agnostic. "
        "HTTP / Playwright engines + Reddit, YouTube, "
        "News/RSS, social and financial-news collectors."
    ),
    version="1.0.0",
    lifespan=lifespan,
)

# Mount ONLY the scraper routers (root-prefixed): /scrape, /scrape/batch,
# /collect, /stream/{video_id}, /health, /health/engines.
_guard = [Depends(require_api_key)]
app.include_router(scrape.router, tags=["Scraping"], dependencies=_guard)
app.include_router(collect.router, tags=["Collection"], dependencies=_guard)
app.include_router(stream.router, tags=["Streaming"], dependencies=_guard)
# NOT guarded — the container healthcheck is an unauthenticated local wget.
app.include_router(health.router, tags=["Health"])


# ── Host pid pressure (OPERATIONS.md, 2026-08-20 outage) ─────────────────────
# Leaked Chromium zombies exhausted the HOST's pid space twice, and both times a
# human noticed a dead website first. `pids_limit` is discarded on DSM's kernel,
# so the number worth watching is the host-wide task count. /proc/loadavg is not
# pid-namespaced for that field: inside the container it still reports every
# task on the box. Field 4 is running/total tasks, field 5 the last pid issued.
PROC_LOADAVG = "/proc/loadavg"
PROC_PID_MAX = "/proc/sys/kernel/pid_max"
PID_WARN_RATIO = float(os.getenv("SCRAPER_PID_WARN_RATIO", "0.4"))
PID_CRIT_RATIO = float(os.getenv("SCRAPER_PID_CRIT_RATIO", "0.6"))


def read_pid_pressure(
    loadavg_path: str = PROC_LOADAVG,
    pid_max_path: str = PROC_PID_MAX,
    warn_ratio: float = PID_WARN_RATIO,
    crit_ratio: float = PID_CRIT_RATIO,
) -> dict:
    """Host task count against pid_max, classified ok / warn / critical.

    The 2026-08-20 outage started failing fork() at 21,024 tasks of a 32,768
    pid_max (64%), so the defaults warn at 40% and go critical at 60%. An
    unreadable or malformed /proc reports status "unknown" instead of raising:
    this feeds a health endpoint and must never take it down.
    """
    try:
        with open(loadavg_path, encoding="ascii") as fh:
            fields = fh.read().split()
        running_s, total_s = fields[3].split("/")
        running, total, last_pid = int(running_s), int(total_s), int(fields[4])
        with open(pid_max_path, encoding="ascii") as fh:
            pid_max = int(fh.read().strip())
        if pid_max <= 0:
            raise ValueError(f"pid_max {pid_max}")
    except (OSError, IndexError, ValueError) as e:
        return {"status": "unknown", "error": f"{type(e).__name__}: {e}"}

    ratio = total / pid_max
    if ratio >= crit_ratio:
        status = "critical"
    elif ratio >= warn_ratio:
        status = "warn"
    else:
        status = "ok"
    return {
        "status": status,
        "running": running,
        "total_tasks": total,
        "last_pid": last_pid,
        "pid_max": pid_max,
        "task_ratio": round(ratio, 4),
        "warn_at": int(pid_max * warn_ratio),
        "critical_at": int(pid_max * crit_ratio),
    }


@app.get("/health/pids", tags=["Health"])
async def pid_health() -> dict:
    """Host pid pressure. Always 200 — the status field carries the verdict.

    Host-wide pressure is not this container's health: the pressure may come
    from another container, and failing this endpoint would not free a pid.
    A poller alerts on `status != "ok"`, and every non-ok read is logged.
    """
    result = read_pid_pressure(PROC_LOADAVG, PROC_PID_MAX)
    if result["status"] != "ok":
        logger.warning("host pid pressure %s: %s", result["status"], result)
    return result


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        "scraper_main:app",
        host=os.getenv("HOST", "0.0.0.0"),
        port=int(os.getenv("PORT", "8001")),
        reload=bool(os.getenv("SCRAPER_RELOAD")),
    )
