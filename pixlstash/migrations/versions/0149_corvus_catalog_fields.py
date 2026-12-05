"""Keep curated workflow and model fields with their device library."""

from alembic import op

from pixlstash.corvus.rollback import restore_archived_table, downgrade_table

revision = "0149_corvus_catalog_fields"
down_revision = "0148_corvus_catalog"
branch_labels = None
depends_on = None


def upgrade():
    if restore_archived_table("corvus_catalog_field"):
        return
    op.execute("""
        CREATE TABLE IF NOT EXISTS corvus_catalog_field (
            library_id TEXT NOT NULL REFERENCES corvus_library(library_id),
            entity TEXT NOT NULL CHECK (entity IN ('workflow','model')),
            catalog_id TEXT NOT NULL,
            field TEXT NOT NULL,
            value TEXT NOT NULL,
            PRIMARY KEY (entity, catalog_id, library_id, field)
        )
    """)


def downgrade():
    downgrade_table("corvus_catalog_field")
