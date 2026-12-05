"""Resolve published source frames before consulting the operator's editor registry."""

from fastapi import HTTPException

from pixlstash.corvus.gallery import _scope, _set, _VISIBLE


def editor_sources(vault, access, set_id, *, asset_id=None, picture_id=None):
    if picture_id is not None and not 0 < picture_id < 2**63:
        raise HTTPException(404, "Picture not found")
    params = {
        **_scope(access, set_id=set_id, picture_id=picture_id),
        "asset_id": asset_id,
    }

    def read(session):
        conn = session.connection()
        conn.exec_driver_sql("BEGIN")
        if set_id is not None:
            _set(conn, params)
        # The editor is enabled per library. Without an explicit source, sample
        # one visible JPEG/PNG per library for the deployed workflow card.
        rows = conn.exec_driver_sql(
            f"""WITH visible AS ({_VISIBLE}), ranked AS (
                    SELECT id, library_id, asset_id, row_number() OVER (
                        PARTITION BY library_id ORDER BY id DESC
                    ) AS position FROM visible
                    WHERE upper(format) IN ('JPEG','PNG') AND (:asset_id IS NULL OR asset_id=:asset_id)
                )
                SELECT id AS pictureId, library_id AS libraryId, asset_id AS assetId
                FROM ranked WHERE position=1 ORDER BY id DESC""",
            params,
        ).mappings()
        return [dict(row) for row in rows]

    return vault.db.run_immediate_read_task(read)
