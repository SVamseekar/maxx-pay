"""The sanctions list as one compressed row instead of a row per name.

The old rows are dropped, not converted: the list is public and the worker downloads it again as
soon as the flag that says it was loaded is gone. Until then no seller is cleared.
"""

import sqlalchemy as sa

from alembic import op

revision = "0013_sanctions_list"
down_revision = "0012_paypal_fees"
branch_labels = None
depends_on = None


def _forget_loaded():
    op.execute(sa.text("DELETE FROM system_flags WHERE key = 'sanctions_loaded_at'"))


def upgrade():
    op.create_table(
        "sanctions_lists",
        sa.Column("id", sa.String(20), primary_key=True),
        sa.Column("names", sa.LargeBinary, nullable=False),
    )
    # Databases created after this change never had it.
    op.execute(sa.text("DROP TABLE IF EXISTS sanctions_entries"))
    _forget_loaded()


def downgrade():
    op.create_table(
        "sanctions_entries",
        sa.Column("id", sa.String(40), primary_key=True),
        sa.Column("entry_id", sa.String(20), nullable=False, index=True),
        sa.Column("name", sa.String(400), nullable=False),
        sa.Column("normalized", sa.String(400), nullable=False),
        sa.Column("kind", sa.String(20), nullable=False),
        sa.Column("program", sa.String(200), nullable=False),
    )
    op.drop_table("sanctions_lists")
    _forget_loaded()
