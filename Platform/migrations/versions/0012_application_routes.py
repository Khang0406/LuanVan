"""Add globally unique application routes for Traefik Ingress.

Revision ID: 0012_application_routes
Revises: 0011_server_ip_index
Create Date: 2026-12-03
"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "0012_application_routes"
down_revision: Union[str, None] = "0011_server_ip_index"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "application_routes",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("project_id", sa.Integer(), nullable=False),
        sa.Column("application_id", sa.String(120), nullable=False),
        sa.Column("service_name", sa.String(63), nullable=False),
        sa.Column("hostname", sa.String(253), nullable=False),
        sa.Column("path", sa.String(1024), nullable=False, server_default="/"),
        sa.Column("tls_enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.ForeignKeyConstraint(["project_id"], ["projects.id"], ondelete="CASCADE"),
        sa.UniqueConstraint("hostname", "path", name="uq_application_route_host_path"),
        sa.UniqueConstraint(
            "application_id", "service_name", name="uq_application_route_service"
        ),
    )
    op.create_index(
        "ix_application_routes_project_id", "application_routes", ["project_id"]
    )
    op.create_index(
        "ix_application_routes_application_id",
        "application_routes",
        ["application_id"],
    )
    op.create_index(
        "ix_application_routes_hostname", "application_routes", ["hostname"]
    )


def downgrade() -> None:
    op.drop_index("ix_application_routes_hostname", table_name="application_routes")
    op.drop_index(
        "ix_application_routes_application_id", table_name="application_routes"
    )
    op.drop_index("ix_application_routes_project_id", table_name="application_routes")
    op.drop_table("application_routes")
