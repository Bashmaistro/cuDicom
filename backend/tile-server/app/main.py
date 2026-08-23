"""
cuDicom Tile Server — FastAPI Application Entry Point

Startup sequence:
  1. Initialize Redis tile cache
  2. Connect to PostgreSQL
  3. Register API routers
  4. Serve tiles, slides, and annotations
"""

from __future__ import annotations

import logging
import time
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.config import get_settings
from app.cache.tile_cache import init_caches, shutdown_caches

logger = logging.getLogger(__name__)
settings = get_settings()

# Configure structured logging
logging.basicConfig(
    level=getattr(logging, settings.log_level.upper(), logging.INFO),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifespan: startup → yield → shutdown."""
    logger.info(f"Starting {settings.app_name} v{settings.app_version}")

    # Initialize tile cache (Redis + in-memory LRU)
    await init_caches(
        redis_url=settings.redis_url,
        max_memory_mb=settings.tile_cache_max_mb,
        redis_ttl=settings.tile_cache_redis_ttl,
    )
    logger.info("Cache initialized")

    yield  # Application runs here

    # Shutdown
    logger.info("Shutting down...")
    await shutdown_caches()
    logger.info("Shutdown complete")


# Create FastAPI app
app = FastAPI(
    title=settings.app_name,
    version=settings.app_version,
    description="DICOM WSI Tile Server for cuDicom pathology viewer",
    docs_url="/docs",
    redoc_url="/redoc",
    lifespan=lifespan,
)

# CORS middleware (Electron renderer connects from file:// or localhost)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # Restrict in production
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# Request timing middleware
@app.middleware("http")
async def add_timing_header(request: Request, call_next):
    start = time.perf_counter()
    response = await call_next(request)
    elapsed_ms = (time.perf_counter() - start) * 1000
    response.headers["X-Response-Time-Ms"] = f"{elapsed_ms:.1f}"
    return response


# ------------------------------------------------------------------ #
# Register routers
# ------------------------------------------------------------------ #

from app.api.tiles import router as tiles_router
from app.api.annotations import router as annotations_router

app.include_router(tiles_router, prefix="/api/v1", tags=["Tiles & Slides"])
app.include_router(annotations_router, prefix="/api/v1", tags=["Annotations"])


# ------------------------------------------------------------------ #
# Health check
# ------------------------------------------------------------------ #

@app.get("/health", tags=["System"])
async def health_check():
    """Health check endpoint for Docker healthcheck and monitoring."""
    from app.cache.tile_cache import get_tile_cache
    try:
        cache = get_tile_cache()
        cache_stats = await cache.stats()
        cache_ok = True
    except Exception:
        cache_stats = {}
        cache_ok = False

    return {
        "status": "ok",
        "version": settings.app_version,
        "cache": {
            "ok": cache_ok,
            **cache_stats,
        },
    }


@app.get("/", tags=["System"])
async def root():
    return {
        "name": settings.app_name,
        "version": settings.app_version,
        "docs": "/docs",
        "health": "/health",
    }


# ------------------------------------------------------------------ #
# Global exception handler
# ------------------------------------------------------------------ #

@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    logger.error(f"Unhandled exception on {request.url}: {exc}", exc_info=True)
    return JSONResponse(
        status_code=500,
        content={"detail": "Internal server error", "type": type(exc).__name__},
    )