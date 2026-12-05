"""Keep a signed-in catalog user's workflow and model favourites."""

from alembic import op

from pixlstash.corvus.rollback import restore_archived_table, downgrade_table

revision = "0150_corvus_inventory_favourites"
down_revision = "0149_corvus_catalog_fields"
branch_labels = None
depends_on = None


def upgrade():
    if restore_archived_table("corvus_inventory_favourite"):
        return
    op.execute("""
        CREATE TABLE IF NOT EXISTS corvus_inventory_favourite (
            issuer TEXT NOT NULL, subject TEXT NOT NULL,
            entity TEXT NOT NULL CHECK (entity IN ('workflow','model')),
            catalog_id TEXT NOT NULL,
            library_id TEXT NOT NULL REFERENCES corvus_library(library_id),
            PRIMARY KEY (issuer,subject,entity,catalog_id,library_id)
        )
    """)


def downgrade():
    downgrade_table("corvus_inventory_favourite")
