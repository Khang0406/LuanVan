"""Remove the redundant management IP unique index.

Revision ID: 0011_server_ip_index
Revises: 0010_infrastructure_inventory
Create Date: 2026-12-01
"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "0011_server_ip_index"
down_revision: Union[str, None] = "0010_infrastructure_inventory"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


INDEX_NAME = "ix_infrastructure_servers_management_ip"


def _index_exists() -> bool:
    connection = op.get_bind()
    return any(
        item.get("name") == INDEX_NAME
        for item in sa.inspect(connection).get_indexes("infrastructure_servers")
    )


def upgrade() -> None:
    if _index_exists():
        op.drop_index(INDEX_NAME, table_name="infrastructure_servers")


def downgrade() -> None:
    if not _index_exists():
        op.create_index(
            INDEX_NAME,
            "infrastructure_servers",
            ["management_ip"],
            unique=True,
        )
