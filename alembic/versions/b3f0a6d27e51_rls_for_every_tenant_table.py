"""Row-level security for every table that belongs to a tenant

Revision ID: b3f0a6d27e51
Revises: 7c1d2e9a4b10
Create Date: 2027-01-02

Re-applies the idempotent statements of packages/infrastructure/database/upgrades.py, which now
cover conversations, memories, agents and the rest, not only documents and sources.
"""

from sqlalchemy import text

from alembic import op
from packages.infrastructure.database.upgrades import UPGRADES, rls_statements

revision = "b3f0a6d27e51"
down_revision = "7c1d2e9a4b10"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    for statement in (*UPGRADES, *rls_statements()):
        bind.execute(text(statement))


def downgrade() -> None:
    raise NotImplementedError("This revision only adds policies; it is not downgraded.")
