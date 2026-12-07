"""
Database connection and session management.

Provides database engine, session factory, and dependency injection for FastAPI.
"""

import re
from collections.abc import Generator
from pathlib import Path
from typing import Any

from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from sqlalchemy import (
    CheckConstraint,
    MetaData,
    UniqueConstraint,
    create_engine,
    inspect,
    text,
)
from sqlalchemy.engine import Dialect
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import get_settings

settings = get_settings()

# Create database engine
# echo=True would log all SQL queries (useful for debugging)
engine = create_engine(
    settings.resolved_database_url,
    echo=settings.DEBUG,
    pool_pre_ping=True,  # Verify connections before using them
)

# Create session factory
SessionLocal = sessionmaker(
    autocommit=False,
    autoflush=False,
    bind=engine
)


def get_db() -> Generator[Session, None, None]:
    """
    Dependency injection for database sessions in FastAPI.
    
    Yields:
        Session: SQLAlchemy database session
    
    Example:
        @app.get("/items")
        def get_items(db: Session = Depends(get_db)):
            return db.query(Item).all()
    """
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


_PROJECT_ROOT = Path(__file__).resolve().parents[2]
_ALEMBIC_CONFIG = _PROJECT_ROOT / "alembic.ini"
_BASELINE_REVISION = "0001_current_schema"


def _normalize_schema_type(type_name: str) -> str:
    """Normalize PostgreSQL type aliases that describe the same storage type."""
    normalized = " ".join(type_name.lower().split())
    if normalized in {"float", "float8"}:
        return "double precision"
    return normalized


def _normalize_schema_sql(sql: str) -> str:
    """Normalize harmless PostgreSQL casts and formatting in constraint SQL."""
    normalized = sql.lower()
    normalized = re.sub(r"::\s*(?:double\s+precision|real|numeric)\b", "", normalized)
    return re.sub(r"[\s()]+", "", normalized)


def _validate_existing_schema(
    inspector: Any,
    dialect: Dialect,
    metadata: MetaData,
) -> bool:
    """Validate an unversioned application schema before adopting its baseline.

    Returns False when none of the application's tables exist. If any are
    present, all expected tables and columns must be compatible before the
    database can be stamped. Extra tables and columns are left untouched.
    """
    expected_tables = set(metadata.tables)
    existing_tables = set(inspector.get_table_names())
    present_tables = expected_tables.intersection(existing_tables)
    if not present_tables:
        return False

    problems = []
    missing_tables = sorted(expected_tables - existing_tables)
    if missing_tables:
        problems.append(f"missing tables: {', '.join(missing_tables)}")

    for table_name in sorted(expected_tables.intersection(existing_tables)):
        table = metadata.tables[table_name]
        reflected_columns = {
            column["name"]: column
            for column in inspector.get_columns(table_name)
        }
        expected_columns = {column.name: column for column in table.columns}
        missing_columns = sorted(set(expected_columns) - set(reflected_columns))
        if missing_columns:
            problems.append(
                f"{table_name} is missing columns: {', '.join(missing_columns)}"
            )

        for column_name in sorted(set(expected_columns).intersection(reflected_columns)):
            expected = expected_columns[column_name]
            actual = reflected_columns[column_name]
            expected_type = _normalize_schema_type(
                expected.type.compile(dialect=dialect)
            )
            actual_type = _normalize_schema_type(
                actual["type"].compile(dialect=dialect)
            )
            if expected_type != actual_type:
                problems.append(
                    f"{table_name}.{column_name} has type {actual_type}; "
                    f"expected {expected_type}"
                )
            if bool(actual["nullable"]) != bool(expected.nullable):
                problems.append(
                    f"{table_name}.{column_name} has incompatible nullability"
                )

        expected_primary_key = [
            column.name for column in table.columns if column.primary_key
        ]
        actual_primary_key = inspector.get_pk_constraint(table_name).get(
            "constrained_columns"
        ) or []
        if expected_primary_key != actual_primary_key:
            problems.append(
                f"{table_name} has primary key {actual_primary_key}; "
                f"expected {expected_primary_key}"
            )

        expected_unique = {
            (constraint.name, tuple(column.name for column in constraint.columns))
            for constraint in table.constraints
            if isinstance(constraint, UniqueConstraint)
        }
        actual_unique = {
            (constraint.get("name"), tuple(constraint.get("column_names") or []))
            for constraint in inspector.get_unique_constraints(table_name)
        }
        if not expected_unique.issubset(actual_unique):
            problems.append(f"{table_name} is missing expected unique constraints")

        expected_foreign_keys = set()
        for constraint in table.foreign_key_constraints:
            elements = list(constraint.elements)
            expected_foreign_keys.add((
                tuple(element.parent.name for element in elements),
                tuple(element.column.table.name for element in elements),
                tuple(element.column.name for element in elements),
                (constraint.ondelete or "").upper(),
            ))
        actual_foreign_keys = {
            (
                tuple(foreign_key.get("constrained_columns") or []),
                (foreign_key.get("referred_table"),),
                tuple(foreign_key.get("referred_columns") or []),
                (foreign_key.get("options") or {}).get("ondelete", "").upper(),
            )
            for foreign_key in inspector.get_foreign_keys(table_name)
        }
        if not expected_foreign_keys.issubset(actual_foreign_keys):
            problems.append(f"{table_name} is missing expected foreign keys")

        expected_checks = {
            constraint.name: _normalize_schema_sql(str(constraint.sqltext))
            for constraint in table.constraints
            if isinstance(constraint, CheckConstraint)
        }
        actual_checks = {
            constraint.get("name"): _normalize_schema_sql(constraint.get("sqltext", ""))
            for constraint in inspector.get_check_constraints(table_name)
        }
        if any(actual_checks.get(name) != sql for name, sql in expected_checks.items()):
            problems.append(f"{table_name} has missing or incompatible check constraints")

        actual_indexes = {
            index.get("name"): index
            for index in inspector.get_indexes(table_name)
            if not index.get("duplicates_constraint")
        }
        for expected_index in table.indexes:
            actual_index = actual_indexes.get(expected_index.name)
            expected_columns = tuple(column.name for column in expected_index.columns)
            actual_columns = tuple((actual_index or {}).get("column_names") or [])
            expected_where = expected_index.dialect_options["postgresql"].get("where")
            actual_where = ((actual_index or {}).get("dialect_options") or {}).get(
                "postgresql_where"
            )
            normalized_expected_where = (
                _normalize_schema_sql(str(expected_where)) if expected_where is not None else None
            )
            normalized_actual_where = (
                _normalize_schema_sql(str(actual_where)) if actual_where is not None else None
            )
            if (
                actual_index is None
                or actual_columns != expected_columns
                or bool(actual_index.get("unique")) != bool(expected_index.unique)
                or normalized_actual_where != normalized_expected_where
            ):
                problems.append(
                    f"{table_name} is missing or has an incompatible index "
                    f"{expected_index.name}"
                )

    if problems:
        details = "; ".join(problems)
        raise RuntimeError(
            "Refusing to adopt the unversioned database as the Alembic "
            f"baseline because its schema is partial or incompatible: {details}. "
            "No schema changes were made."
        )

    return True


def init_db() -> None:
    """Apply Alembic migrations, safely adopting the legacy create_all schema."""
    from app.database import models  # noqa: F401  # Register all mapped tables.
    from app.database.base import Base

    config = Config(str(_ALEMBIC_CONFIG))
    with engine.begin() as connection:
        # Serialize startup migration checks and DDL across API instances.
        connection.execute(text("SELECT pg_advisory_xact_lock(734820296101)"))
        migration_context = MigrationContext.configure(connection)
        current_heads = migration_context.get_current_heads()

        if not current_heads and _validate_existing_schema(
            inspect(connection), connection.dialect, Base.metadata
        ):
            config.attributes["connection"] = connection
            command.stamp(config, _BASELINE_REVISION)

        # Pass the application engine's connection through Alembic rather than
        # placing DATABASE_URL in Alembic's config or logs.
        config.attributes["connection"] = connection
        command.upgrade(config, "head")
