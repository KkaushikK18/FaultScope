"""
FaultScope v0.1 - Main FastAPI application

This is the entry point for the FaultScope API server.
"""

from contextlib import asynccontextmanager
from fastapi import FastAPI, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy import text

from app.core.config import get_settings
from app.core.logging import setup_logging, get_logger
from app.database.connection import engine, init_db

# Initialize logging
setup_logging()
logger = get_logger(__name__)

settings = get_settings()


@asynccontextmanager
async def lifespan(app: FastAPI):
    """
    Application lifespan manager.
    
    Handles startup and shutdown events.
    """
    # Startup
    logger.info("Starting FaultScope application", extra={
        "extra_fields": {"version": settings.APP_VERSION}
    })
    
    # Initialize database
    try:
        init_db()
        logger.info("Database initialized successfully")
    except Exception as e:
        logger.error(f"Failed to initialize database: {e}")
        raise
    
    yield
    
    # Shutdown
    logger.info("Shutting down FaultScope application")


# Create FastAPI application
app = FastAPI(
    title=settings.APP_NAME,
    version=settings.APP_VERSION,
    description="AI-powered incident detection and root cause analysis platform",
    lifespan=lifespan,
)


def _parse_cors_origins(raw: str) -> list:
    """
    Parse the comma-separated CORS_ALLOW_ORIGINS setting.
    
    Args:
        raw: Comma-separated origin list, or "*" for any origin
        
    Returns:
        list: Allowed origins (falls back to ["*"] if nothing usable is set)
    """
    origins = [origin.strip() for origin in raw.split(",") if origin.strip()]
    return origins or ["*"]


cors_origins = _parse_cors_origins(settings.CORS_ALLOW_ORIGINS)

# Browsers reject "Access-Control-Allow-Origin: *" on credentialed requests,
# so the wildcard origin and credentials are mutually exclusive.
if "*" in cors_origins and settings.CORS_ALLOW_CREDENTIALS:
    raise ValueError(
        "Invalid CORS configuration: CORS_ALLOW_ORIGINS='*' cannot be combined "
        "with CORS_ALLOW_CREDENTIALS=true. Set CORS_ALLOW_ORIGINS to the explicit "
        "list of trusted origins (comma-separated) or set "
        "CORS_ALLOW_CREDENTIALS=false."
    )

app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins,
    allow_credentials=settings.CORS_ALLOW_CREDENTIALS,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/")
async def root():
    """Root endpoint - service information"""
    return {
        "name": settings.APP_NAME,
        "version": settings.APP_VERSION,
        "status": "operational"
    }


@app.get("/health")
def health():
    """
    Health check endpoint.
    
    Checks liveness *and* database readiness by running a trivial query, so
    orchestrators and load balancers stop sending traffic to an instance that
    is up but cannot serve requests.
    
    Returns:
        dict: Health status (200) when the database answers
        JSONResponse: 503 when the database is unavailable
    """
    try:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
    except Exception as e:
        logger.error(f"Health check failed: database unavailable: {e}")
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={
                "status": "unhealthy",
                "checks": {"database": "unavailable"}
            }
        )
    
    return {
        "status": "healthy",
        "checks": {"database": "ok"}
    }


# API routes
from app.api.routes import services, telemetry, anomalies

app.include_router(services.router, prefix=settings.API_V1_PREFIX)
app.include_router(telemetry.router, prefix=settings.API_V1_PREFIX)
app.include_router(anomalies.router, prefix=settings.API_V1_PREFIX)
