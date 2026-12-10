"""Add one-time, old-email-confirmed account changes.

Revision ID: 0014_account_change_requests
Revises: 0013_remove_project_api_tokens
"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "0014_account_change_requests"
down_revision: Union[str, None] = "0013_remove_project_api_tokens"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "account_change_requests",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("token_hash", sa.String(64), nullable=False),
        sa.Column("old_email", sa.String(254), nullable=False),
        sa.Column("new_username", sa.String(64), nullable=True),
        sa.Column("new_email", sa.String(254), nullable=True),
        sa.Column("new_password_hash", sa.String(256), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("request_ip", sa.String(45), nullable=False, server_default=""),
    )
    op.create_index("ix_account_change_requests_user_id", "account_change_requests", ["user_id"])
    op.create_index("ix_account_change_requests_token_hash", "account_change_requests", ["token_hash"], unique=True)
    op.create_index("ix_account_change_requests_created_at", "account_change_requests", ["created_at"])


def downgrade() -> None:
    op.drop_index("ix_account_change_requests_created_at", table_name="account_change_requests")
    op.drop_index("ix_account_change_requests_token_hash", table_name="account_change_requests")
    op.drop_index("ix_account_change_requests_user_id", table_name="account_change_requests")
    op.drop_table("account_change_requests")
