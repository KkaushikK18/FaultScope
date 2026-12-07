"""
API dependencies for dependency injection.

Provides common dependencies used across route handlers.
"""

from collections.abc import Generator

from fastapi import HTTPException, status
from sqlalchemy.exc import (
    DBAPIError,
    DisconnectionError,
    InterfaceError,
    OperationalError,
    TimeoutError as SQLAlchemyTimeoutError,
)
from sqlalchemy.orm import Session

from app.database.connection import get_db
from app.core.logging import get_logger

logger = get_logger(__name__)


def is_database_unavailable(error: Exception) -> bool:
    """Return whether a SQLAlchemy exception indicates database connectivity loss."""
    return isinstance(
        error,
        (
            OperationalError,
            InterfaceError,
            DisconnectionError,
            SQLAlchemyTimeoutError,
        ),
    ) or (isinstance(error, DBAPIError) and error.connection_invalidated)


def raise_if_database_unavailable(error: Exception) -> None:
    """Translate database connectivity failures to a retryable HTTP 503."""
    if is_database_unavailable(error):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Database service unavailable",
        ) from error


def get_database_session() -> Generator[Session, None, None]:
    """Yield one request-scoped database session and always close it.

    Probe the lazy SQLAlchemy connection before entering route logic so an
    already-unavailable database is consistently reported as HTTP 503. Route
    exceptions are still allowed to propagate so their intended status remains.
    """
    db_dependency = get_db()
    try:
        db = next(db_dependency)
        db.connection()
    except StopIteration as e:
        db_dependency.close()
        raise RuntimeError("Database dependency did not yield a session") from e
    except Exception as e:
        db_dependency.close()
        logger.error(f"Database session acquisition failed: {e}")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Database service unavailable",
        ) from e

    try:
        yield db
    finally:
        db_dependency.close()
