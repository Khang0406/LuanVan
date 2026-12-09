"""Safely copy a versioned Platform SQLite database into fresh PostgreSQL.

The default mode is a read-only preflight. ``--apply`` requires an empty target
database and an explicit confirmation of its database name. The source schema
is copied at its own Alembic revision, then PostgreSQL is upgraded to ``head``;
this lets later migrations backfill Project/RBAC/subscription data correctly.

Examples::

    python scripts/migrate_sqlite_to_postgres.py \
      --source instance/app.db \
      --database-url postgresql+psycopg2://platform:...@db/platform

    python scripts/migrate_sqlite_to_postgres.py \
      --source instance/app.db \
      --database-url postgresql+psycopg2://platform:...@db/platform \
      --apply --confirm-target platform
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import (
    Boolean,
    DateTime,
    JSON,
    MetaData,
    create_engine,
    inspect,
    select,
    text,
)


BASE_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE_DIR))

EXCLUDED_TABLES = {"alembic_version", "sqlite_sequence"}


def _database_name(url: str) -> str:
    normalized = url.replace("postgresql+psycopg2", "postgresql")
    return urlparse(normalized).path.lstrip("/")


def _alembic_config(url: str) -> Config:
    config = Config(str(BASE_DIR / "alembic.ini"))
    config.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
    return config


def _infer_source_revision(source_engine) -> str:
    inspector = inspect(source_engine)
    tables = set(inspector.get_table_names())
    user_columns = (
        {column["name"] for column in inspector.get_columns("users")}
        if "users" in tables else set()
    )
    project_columns = (
        {column["name"] for column in inspector.get_columns("projects")}
        if "projects" in tables else set()
    )
    if "application_routes" in tables:
        return (
            "0012_application_routes"
            if "api_tokens" in tables
            else "0013_remove_project_api_tokens"
        )
    if {
        "infrastructure_servers", "infrastructure_clusters"
    }.issubset(tables):
        return "0010_infrastructure_inventory"
    if (
        "projects" in tables
        and "kubernetes_namespace" in project_columns
        and "subscription_plans" in tables
        and "api_tokens" in tables
    ):
        return "0009_project_kubernetes_quotas"
    if "subscription_plans" in tables and "projects" in tables:
        return "0008_subscription_plans"
    if "api_tokens" in tables and "projects" in tables:
        return "0007_project_api_tokens"
    if "rbac_roles" in tables and "projects" in tables:
        return "0006_project_rbac"
    if "projects" in tables and "project_id" in {
        column["name"] for column in inspector.get_columns("applications")
    }:
        return "0005_projects_memberships"
    if "password_reset_tokens" in tables and {
        "failed_login_count", "locked_until"
    }.issubset(user_columns):
        return "0004_account_recovery_security"
    if "security_roles" in tables and {
        "fs_uniquifier", "active", "confirmed_at"
    }.issubset(user_columns):
        return "0003_auth_framework_foundation"
    if "email_verification_tokens" in tables and {
        "email", "status", "email_verified_at"
    }.issubset(user_columns):
        return "0002_account_email_verification"
    if "applications" in tables and "users" in tables:
        return "0001_platform_baseline"
    raise RuntimeError("Cannot infer a supported Alembic revision from SQLite schema.")


def _source_revision(source_engine) -> tuple[str, bool]:
    tables = set(inspect(source_engine).get_table_names())
    if "alembic_version" not in tables:
        revision = _infer_source_revision(source_engine)
        inferred = True
    else:
        with source_engine.connect() as connection:
            revision = connection.execute(
                text("SELECT version_num FROM alembic_version")
            ).scalar_one_or_none()
        inferred = False
    if not revision:
        revision = _infer_source_revision(source_engine)
        inferred = True
    script = ScriptDirectory.from_config(_alembic_config("sqlite://"))
    if script.get_revision(revision) is None:
        raise RuntimeError(f"Unknown SQLite Alembic revision: {revision}")
    return str(revision), inferred


def _table_counts(engine) -> dict[str, int]:
    inspector = inspect(engine)
    counts: dict[str, int] = {}
    with engine.connect() as connection:
        for table_name in sorted(inspector.get_table_names()):
            if table_name in EXCLUDED_TABLES:
                continue
            counts[table_name] = int(
                connection.execute(
                    text(f'SELECT COUNT(*) FROM "{table_name}"')
                ).scalar_one()
            )
    return counts


def _coerce_value(value, target_column):
    if value is None:
        return None
    if isinstance(target_column.type, JSON):
        if isinstance(value, str):
            return json.loads(value)
        return value
    if isinstance(target_column.type, Boolean):
        return bool(value)
    if isinstance(target_column.type, DateTime) and isinstance(value, str):
        normalized = value.strip().replace("Z", "+00:00")
        return datetime.fromisoformat(normalized)
    return value


def _copy_source_revision(source_engine, target_engine) -> dict[str, int]:
    source_metadata = MetaData()
    source_metadata.reflect(bind=source_engine)
    target_metadata = MetaData()
    target_metadata.reflect(bind=target_engine)
    copied: dict[str, int] = {}

    with source_engine.connect() as source, target_engine.begin() as target:
        for source_table in source_metadata.sorted_tables:
            name = source_table.name
            if name in EXCLUDED_TABLES:
                continue
            target_table = target_metadata.tables.get(name)
            if target_table is None:
                row_count = source.execute(
                    text(f'SELECT COUNT(*) FROM "{name}"')
                ).scalar_one()
                if row_count:
                    raise RuntimeError(
                        f"Source table {name!r} has {row_count} records but does "
                        "not belong to the inferred revision."
                    )
                continue
            rows = source.execute(select(source_table)).mappings().all()
            payloads = []
            for row in rows:
                payloads.append({
                    column.name: _coerce_value(row[column.name], column)
                    for column in target_table.columns
                    if column.name in row
                })
            if payloads:
                target.execute(target_table.insert(), payloads)
            copied[name] = len(payloads)
    return copied


def _advance_postgres_sequences(target_engine) -> None:
    metadata = MetaData()
    metadata.reflect(bind=target_engine)
    with target_engine.begin() as connection:
        for table in metadata.sorted_tables:
            for column in table.primary_key.columns:
                if not isinstance(column.type.python_type, type):
                    continue
                if column.type.python_type is not int:
                    continue
                sequence = connection.execute(
                    text("SELECT pg_get_serial_sequence(:table_name, :column_name)"),
                    {"table_name": table.name, "column_name": column.name},
                ).scalar_one_or_none()
                if not sequence:
                    continue
                connection.execute(
                    text(
                        "SELECT setval(CAST(:sequence AS regclass), "
                        f"COALESCE((SELECT MAX(\"{column.name}\") FROM \"{table.name}\"), 1), "
                        f"EXISTS (SELECT 1 FROM \"{table.name}\"))"
                    ),
                    {"sequence": sequence},
                )


def _verify_counts(source_counts: dict[str, int], target_engine) -> None:
    target_counts = _table_counts(target_engine)
    mismatches = {
        name: (expected, target_counts.get(name))
        for name, expected in source_counts.items()
        if target_counts.get(name) != expected
    }
    if mismatches:
        details = ", ".join(
            f"{name}: source={values[0]}, target={values[1]}"
            for name, values in sorted(mismatches.items())
        )
        raise RuntimeError(f"Record count verification failed: {details}")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Copy a versioned Platform SQLite database to fresh PostgreSQL."
    )
    parser.add_argument(
        "--source",
        type=Path,
        default=BASE_DIR / "instance" / "app.db",
    )
    parser.add_argument(
        "--database-url",
        default=os.getenv("DATABASE_URL", "").strip(),
    )
    parser.add_argument("--apply", action="store_true")
    parser.add_argument(
        "--confirm-target",
        help="Required with --apply; must exactly match the PostgreSQL database name.",
    )
    arguments = parser.parse_args()

    source_path = arguments.source.resolve()
    if not source_path.is_file():
        raise SystemExit(f"SQLite source does not exist: {source_path}")
    if not arguments.database_url:
        raise SystemExit("--database-url or DATABASE_URL is required.")

    source_engine = create_engine(f"sqlite:///{source_path}", future=True)
    target_engine = create_engine(arguments.database_url, future=True)
    if target_engine.dialect.name != "postgresql":
        raise SystemExit("Target must be PostgreSQL.")

    revision, revision_inferred = _source_revision(source_engine)
    source_counts = _table_counts(source_engine)
    target_name = _database_name(arguments.database_url)
    existing_target_tables = set(inspect(target_engine).get_table_names())

    print(f"Source: {source_path}")
    print(f"Source revision: {revision}")
    if revision_inferred:
        print("Source revision was inferred because alembic_version is empty.")
    print(f"Target database: {target_name}")
    print(f"Source tables: {len(source_counts)}")
    print(f"Source records: {sum(source_counts.values())}")

    if existing_target_tables:
        names = ", ".join(sorted(existing_target_tables))
        raise SystemExit(
            "Target database must be empty before migration; found tables: " + names
        )

    if not arguments.apply:
        print("Preflight OK. Re-run with --apply --confirm-target " + target_name)
        return 0
    if arguments.confirm_target != target_name:
        raise SystemExit(
            "--confirm-target must exactly match target database name "
            f"{target_name!r}."
        )

    os.environ["DATABASE_URL"] = arguments.database_url
    config = _alembic_config(arguments.database_url)
    command.upgrade(config, revision)
    copied = _copy_source_revision(source_engine, target_engine)
    _advance_postgres_sequences(target_engine)
    command.upgrade(config, "head")
    _advance_postgres_sequences(target_engine)
    _verify_counts(copied, target_engine)

    print("Migration completed and verified:")
    for name, count in sorted(copied.items()):
        print(f"  {name}: {count}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
