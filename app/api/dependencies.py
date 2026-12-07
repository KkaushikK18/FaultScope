"""
API dependencies for dependency injection.

Provides common dependencies used across route handlers.
"""

from typing import Generator
from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from app.database.connection import get_db
from app.core.logging import get_logger

logger = get_logger(__name__)


def get_database_session() -> Generator[Session, None, None]:
    """Yield one request-scoped database session and always close it.

    Only session acquisition is translated to a 503. Exceptions raised by a
    route are allowed to propagate so their intended HTTP status is preserved.
    """
    db_dependency = get_db()
    try:
        db = next(db_dependency)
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
