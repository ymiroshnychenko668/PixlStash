"""Bind independent device pictures and publication versions to this vault."""

from alembic import op

revision = "0148_corvus_catalog"
down_revision = "0147_add_picture_set_building"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        CREATE TABLE IF NOT EXISTS corvus_library (
            library_id TEXT PRIMARY KEY NOT NULL,
            set_id INTEGER UNIQUE REFERENCES pictureset(id)
        )
    """)
    # Native picture IDs are SQLite rowids. Preserve a high-water mark even
    # when the newest managed picture is purged: a delayed membership/tag
    # request must never address a replacement picture in the same library.
    op.execute(
        "CREATE TABLE IF NOT EXISTS corvus_picture_sequence (last_id INTEGER NOT NULL)"
    )
    op.execute(
        "INSERT INTO corvus_picture_sequence SELECT 0 WHERE NOT EXISTS (SELECT 1 FROM corvus_picture_sequence)"
    )
    op.execute("""
        CREATE TABLE IF NOT EXISTS corvus_publication (
            asset_id TEXT PRIMARY KEY NOT NULL,
            library_id TEXT NOT NULL REFERENCES corvus_library(library_id),
            picture_id INTEGER UNIQUE REFERENCES picture(id),
            state TEXT NOT NULL CHECK (state IN ('imported', 'published', 'deleted')),
            version INTEGER NOT NULL DEFAULT 0 CHECK (version >= 0),
            task_id TEXT UNIQUE,
            sha256 TEXT,
            service_tags TEXT NOT NULL DEFAULT '[]',
            attributes TEXT NOT NULL DEFAULT '[]'
        )
    """)
    op.execute("""
        CREATE INDEX IF NOT EXISTS corvus_library_state
        ON corvus_publication(library_id, state, picture_id)
    """)
    op.execute("""
        CREATE TABLE IF NOT EXISTS corvus_user_tag (
            picture_id INTEGER NOT NULL REFERENCES picture(id) ON DELETE CASCADE,
            issuer TEXT NOT NULL,
            subject TEXT NOT NULL,
            tag TEXT NOT NULL,
            PRIMARY KEY (picture_id, issuer, subject, tag)
        )
    """)

    op.execute("""
        CREATE TABLE IF NOT EXISTS corvus_collection (
            set_id INTEGER PRIMARY KEY REFERENCES pictureset(id) ON DELETE CASCADE,
            library_id TEXT NOT NULL REFERENCES corvus_library(library_id),
            issuer TEXT NOT NULL,
            subject TEXT NOT NULL
        )
    """)
    op.execute("""
        CREATE INDEX IF NOT EXISTS corvus_collection_owner
        ON corvus_collection(issuer, subject, library_id)
    """)


def downgrade():
    op.drop_table("corvus_collection")
    op.drop_table("corvus_user_tag")
    op.drop_table("corvus_publication")
    op.drop_table("corvus_picture_sequence")
    op.drop_table("corvus_library")
