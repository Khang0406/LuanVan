"""Move server and cluster inventory into PostgreSQL-managed tables.

Revision ID: 0010_infrastructure_inventory
Revises: 0009_project_kubernetes_quotas
Create Date: 2026-12-01
"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "0010_infrastructure_inventory"
down_revision: Union[str, None] = "0009_project_kubernetes_quotas"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "infrastructure_clusters",
        sa.Column("id", sa.String(80), primary_key=True),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("master_ip", sa.String(255), nullable=False, server_default=""),
        sa.Column("master_internal_ip", sa.String(255), nullable=False, server_default=""),
        sa.Column("status", sa.String(20), nullable=False, server_default="active"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_infrastructure_clusters_status", "infrastructure_clusters", ["status"])
    op.create_index("ix_infrastructure_clusters_created_at", "infrastructure_clusters", ["created_at"])

    op.create_table(
        "infrastructure_servers",
        sa.Column("id", sa.String(80), primary_key=True),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("management_ip", sa.String(255), nullable=False),
        sa.Column("internal_ip", sa.String(255), nullable=False),
        sa.Column("role", sa.String(20), nullable=False, server_default="Worker"),
        sa.Column("status", sa.String(30), nullable=False, server_default="New"),
        sa.Column("cpu", sa.String(40), nullable=False, server_default="-"),
        sa.Column("ram", sa.String(40), nullable=False, server_default="-"),
        sa.Column("ssh_user", sa.String(120), nullable=False),
        sa.Column("ssh_port", sa.Integer(), nullable=False, server_default="22"),
        sa.Column("ssh_key_path", sa.String(500), nullable=False, server_default=""),
        sa.Column("last_check", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_output", sa.Text(), nullable=False, server_default=""),
        sa.Column("ssh_status", sa.String(40), nullable=False, server_default=""),
        sa.Column("ansible_status", sa.String(40), nullable=False, server_default=""),
        sa.Column("sudo_status", sa.String(40), nullable=False, server_default=""),
        sa.Column("preview", sa.String(500), nullable=False, server_default=""),
        sa.Column("cluster_id", sa.String(80), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.ForeignKeyConstraint(
            ["cluster_id"], ["infrastructure_clusters.id"], ondelete="SET NULL"
        ),
        sa.UniqueConstraint("management_ip", name="uq_infrastructure_servers_management_ip"),
    )
    op.create_index("ix_infrastructure_servers_status", "infrastructure_servers", ["status"])
    op.create_index("ix_infrastructure_servers_cluster_id", "infrastructure_servers", ["cluster_id"])


def downgrade() -> None:
    op.drop_index("ix_infrastructure_servers_cluster_id", table_name="infrastructure_servers")
    op.drop_index("ix_infrastructure_servers_status", table_name="infrastructure_servers")
    op.drop_table("infrastructure_servers")
    op.drop_index("ix_infrastructure_clusters_created_at", table_name="infrastructure_clusters")
    op.drop_index("ix_infrastructure_clusters_status", table_name="infrastructure_clusters")
    op.drop_table("infrastructure_clusters")
