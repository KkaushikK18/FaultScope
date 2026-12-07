"""Unit tests for safe adoption of databases created before Alembic."""

import os

os.environ.setdefault(
    "DATABASE_URL",
    "postgresql://migration-test.invalid/faultscope",
)

import pytest
from sqlalchemy import CheckConstraint, String, UniqueConstraint
from sqlalchemy.dialects import postgresql

from app.database import models  # noqa: F401  # Register mapped tables.
from app.database.base import Base
from app.database.connection import (
    _normalize_schema_type,
    _validate_existing_schema,
)


class MetadataInspector:
    def __init__(self, metadata):
        self.metadata = metadata
        self.omitted_tables = set()
        self.omitted_columns = set()
        self.type_overrides = {}
        self.omitted_items = set()

    def get_table_names(self):
        return sorted(set(self.metadata.tables) - self.omitted_tables)

    def get_columns(self, table_name):
        return [
            {
                "name": column.name,
                "type": self.type_overrides.get(
                    (table_name, column.name), column.type
                ),
                "nullable": column.nullable,
            }
            for column in self.metadata.tables[table_name].columns
            if (table_name, column.name) not in self.omitted_columns
        ]

    def get_pk_constraint(self, table_name):
        return {
            "constrained_columns": [
                column.name
                for column in self.metadata.tables[table_name].columns
                if column.primary_key
            ]
        }

    def get_unique_constraints(self, table_name):
        if ("unique", table_name) in self.omitted_items:
            return []
        return [
            {
                "name": constraint.name,
                "column_names": [column.name for column in constraint.columns],
            }
            for constraint in self.metadata.tables[table_name].constraints
            if isinstance(constraint, UniqueConstraint)
        ]

    def get_foreign_keys(self, table_name):
        if ("foreign_key", table_name) in self.omitted_items:
            return []
        foreign_keys = []
        for constraint in self.metadata.tables[table_name].foreign_key_constraints:
            elements = list(constraint.elements)
            foreign_keys.append(
                {
                    "constrained_columns": [element.parent.name for element in elements],
                    "referred_table": elements[0].column.table.name,
                    "referred_columns": [element.column.name for element in elements],
                    "options": {"ondelete": constraint.ondelete},
                }
            )
        return foreign_keys

    def get_check_constraints(self, table_name):
        if ("check", table_name) in self.omitted_items:
            return []
        return [
            {"name": constraint.name, "sqltext": str(constraint.sqltext)}
            for constraint in self.metadata.tables[table_name].constraints
            if isinstance(constraint, CheckConstraint)
        ]

    def get_indexes(self, table_name):
        indexes = []
        for index in self.metadata.tables[table_name].indexes:
            if ("index", index.name) in self.omitted_items:
                continue
            dialect_options = {}
            where = index.dialect_options["postgresql"].get("where")
            if where is not None:
                dialect_options["postgresql_where"] = str(where)
            indexes.append(
                {
                    "name": index.name,
                    "column_names": [column.name for column in index.columns],
                    "unique": index.unique,
                    "dialect_options": dialect_options,
                }
            )
        return indexes


def test_postgresql_float_type_aliases_are_normalized():
    assert _normalize_schema_type("FLOAT") == "double precision"
    assert _normalize_schema_type("double precision") == "double precision"
    assert _normalize_schema_type("float8") == "double precision"


def test_complete_legacy_schema_can_be_adopted():
    inspector = MetadataInspector(Base.metadata)

    assert _validate_existing_schema(
        inspector,
        postgresql.dialect(),
        Base.metadata,
    )


@pytest.mark.parametrize(
    ("issue", "expected_message"),
    [
        ("table", "missing tables: incidents"),
        ("column", "services is missing columns: status"),
        ("type", "services.service_name has type varchar(8); expected varchar(255)"),
        ("unique", "services is missing expected unique constraints"),
        ("foreign_key", "telemetry_records is missing expected foreign keys"),
        ("check", "telemetry_records has missing or incompatible check constraints"),
        ("index", "telemetry_records is missing or has an incompatible index"),
    ],
)
def test_partial_or_incompatible_legacy_schema_is_rejected(issue, expected_message):
    inspector = MetadataInspector(Base.metadata)
    if issue == "table":
        inspector.omitted_tables.add("incidents")
    elif issue == "column":
        inspector.omitted_columns.add(("services", "status"))
    elif issue == "type":
        inspector.type_overrides[("services", "service_name")] = String(8)
    elif issue == "unique":
        inspector.omitted_items.add(("unique", "services"))
    elif issue in {"foreign_key", "check"}:
        inspector.omitted_items.add((issue, "telemetry_records"))
    else:
        inspector.omitted_items.add(("index", "idx_telemetry_service_timestamp"))

    with pytest.raises(RuntimeError) as raised:
        _validate_existing_schema(
            inspector,
            postgresql.dialect(),
            Base.metadata,
        )

    assert expected_message in str(raised.value)


def test_database_without_application_tables_is_not_stamped():
    inspector = MetadataInspector(Base.metadata)
    inspector.omitted_tables.update(Base.metadata.tables)

    assert not _validate_existing_schema(
        inspector,
        postgresql.dialect(),
        Base.metadata,
    )
