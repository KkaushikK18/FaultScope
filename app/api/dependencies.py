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
    """
    Get database session dependency.
    
    Wraps the get_db() generator so that failing to open a session surfaces
    as a 503 instead of a generic 500, while leaving cleanup in a single
    place (get_db's own ``finally`` block).
    
    Note that exceptions raised by the route handler are *not* intercepted
    here: only yielding from the generator is wrapped, so handler errors
    propagate to FastAPI's exception handlers untouched.
    
    Yields:
        Session: SQLAlchemy database session
        
    Raises:
        HTTPException: If the database session cannot be created
    """
    session_generator = get_db()
    
    try:
        db = next(session_generator)
    except Exception as e:
        logger.error(f"Database connection failed: {e}")
        session_generator.close()
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Database service unavailable"
        )
    
    try:
        yield db
    finally:
        # Closing the generator runs get_db's finally, which closes the
        # session exactly once.
        session_generator.close()
