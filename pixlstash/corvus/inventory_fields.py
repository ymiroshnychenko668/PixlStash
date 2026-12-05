"""Shared catalog edits for workflows and models published in a device library."""

import json

from fastapi import HTTPException

from pixlstash.corvus.identity import require_catalog_edit


def can_edit(access, libraries):
    return bool(libraries) and libraries.issubset(
        getattr(access, "editable_library_ids", ())
    )


def read_fields(vault, entity, libraries_by_id):
    if not libraries_by_id:
        return {}

    def read(session):
        rows = session.connection().exec_driver_sql(
            """WITH visible AS (
                   SELECT e.key AS catalog_id, lib.value AS library_id FROM json_each(?) e
                   JOIN json_each(e.value) lib
               )
               SELECT catalog_id, field, value FROM visible JOIN corvus_catalog_field
               USING (catalog_id, library_id) WHERE entity=? ORDER BY library_id""",
            (json.dumps({k: sorted(v) for k, v in libraries_by_id.items()}), entity),
        )
        result = {}
        for key, field, value in rows:
            # Resolve different library annotations consistently when merging a
            # shared card. A global edit updates those libraries together.
            result.setdefault(key, {}).setdefault(field, json.loads(value))
        return result

    return vault.db.run_immediate_read_task(read)


def write_fields(vault, access, entity, libraries_by_id, changes):
    values = []
    for key, libraries in libraries_by_id.items():
        for library in libraries:
            require_catalog_edit(access, library)
            for field, value in changes.items():
                values.append((entity, key, library, field, json.dumps(value)))

    def write(session):
        session.connection().exec_driver_sql(
            """INSERT INTO corvus_catalog_field(entity,catalog_id,library_id,field,value)
               VALUES (?,?,?,?,?) ON CONFLICT(entity,catalog_id,library_id,field)
               DO UPDATE SET value=excluded.value""",
            values,
        )
        session.commit()

    vault.db.run_task(write)


def saved_favourites(vault, access):
    return vault.db.run_immediate_read_task(
        lambda session: (
            session.connection()
            .exec_driver_sql(
                """SELECT entity,catalog_id,library_id FROM corvus_inventory_favourite
               WHERE issuer=? AND subject=? ORDER BY entity,catalog_id""",
                (access.iss, access.sub),
            )
            .all()
        )
    )


def change_favourites(vault, access, kind, keys, libraries, favourite):
    rows = []
    for key in set(keys):
        if not libraries.get(key):
            raise HTTPException(404, "Catalog item not found")
        for library in libraries[key]:
            require_catalog_edit(access, library)
            rows.append((access.iss, access.sub, kind, key, library))

    def write(session):
        conn = session.connection()
        if favourite:
            conn.exec_driver_sql(
                """INSERT OR IGNORE INTO corvus_inventory_favourite
                   (issuer,subject,entity,catalog_id,library_id) VALUES (?,?,?,?,?)""",
                rows,
            )
        else:
            conn.exec_driver_sql(
                """DELETE FROM corvus_inventory_favourite
                   WHERE issuer=? AND subject=? AND entity=? AND catalog_id=? AND library_id=?""",
                rows,
            )
        session.commit()

    vault.db.run_task(write)
