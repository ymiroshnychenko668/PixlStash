"""User-facing reads for a MediaWorker-managed vault."""

import json
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field, StringConstraints

# A picture is visible only at the version MediaWorker currently authorizes.
# Membership and publication are checked even for direct file requests.
_VISIBLE = """
    SELECT p.id, p.original_file_name AS title, p.file_path, p.format,
           p.score, p.favourite, p.width, p.height, p.size_bytes, p.created_at, p.imported_at, a.asset_id, a.library_id, a.service_tags, a.sha256,
           a.attributes, l.set_id
    FROM json_each(:assets) grant_row
    JOIN corvus_publication a ON a.asset_id = json_extract(grant_row.value, '$[0]')
                        AND a.library_id = json_extract(grant_row.value, '$[1]')
                        AND a.picture_id = json_extract(grant_row.value, '$[2]')
                        AND a.version = json_extract(grant_row.value, '$[3]')
    JOIN corvus_library l ON l.library_id = a.library_id
    JOIN picturesetmember m ON m.set_id = l.set_id AND m.picture_id = a.picture_id
    JOIN picture p ON p.id = a.picture_id
    WHERE a.state = 'published' AND p.deleted = 0
      AND l.library_id IN (SELECT value FROM json_each(:libraries))
      AND (:set_id IS NULL OR EXISTS (
          SELECT 1 FROM picturesetmember selected
          WHERE selected.picture_id = p.id AND selected.set_id = :set_id
      ))
      AND (:picture_id IS NULL OR p.id = :picture_id)
"""

_SETS = """
    SELECT s.id, s.name, owned.library_id AS libraryId, owned.personal
    FROM pictureset s
    JOIN (
        SELECT set_id, library_id, 0 AS personal FROM corvus_library
        UNION ALL
        SELECT set_id, library_id, 1 FROM corvus_collection
        WHERE issuer = :issuer AND subject = :subject
    ) owned ON owned.set_id = s.id
    WHERE owned.library_id IN (SELECT value FROM json_each(:libraries))
"""

_FILTERED = f"""
WITH visible AS MATERIALIZED ({_VISIBLE}),
tags AS (
    SELECT v.id, t.value AS tag FROM visible v, json_each(v.service_tags) t
    UNION
    SELECT v.id, t.tag FROM visible v JOIN corvus_user_tag t ON t.picture_id = v.id
     WHERE t.issuer = :issuer AND t.subject = :subject
),
attribute_values AS (
    SELECT DISTINCT v.id, a.value ->> 'source' AS source,
           a.value ->> 'key' AS key, val.value AS value
    FROM visible v, json_each(v.attributes) a, json_each(a.value, '$.values') val
),
matches AS (
    SELECT v.* FROM visible v
    WHERE (:tag IS NULL OR EXISTS (
        SELECT 1 FROM tags t WHERE t.id = v.id AND t.tag = :tag
    ))
    AND (:value IS NULL OR EXISTS (
        SELECT 1 FROM attribute_values av WHERE av.id = v.id AND av.source = :source
                                          AND av.key = :key AND av.value = :value
    ))
    AND (:q = '' OR instr(lower(v.title), lower(:q)) > 0
         OR EXISTS (SELECT 1 FROM tags t WHERE t.id = v.id
                          AND instr(lower(t.tag), lower(:q)) > 0)
         OR EXISTS (SELECT 1 FROM attribute_values av WHERE av.id = v.id
                          AND instr(lower(av.value), lower(:q)) > 0))
)
"""

_TAGS = "(SELECT tag FROM corvus_user_tag WHERE picture_id = v.id AND issuer = :issuer AND subject = :subject ORDER BY tag)"
_CARD = f"""
    SELECT v.id, v.title, v.width, v.height, v.library_id AS libraryId,
           v.asset_id AS assetId, v.set_id AS setId, v.attributes,
           v.service_tags AS serviceTags, (SELECT json_group_array(tag) FROM {_TAGS}) AS userTags
"""


class PersonalCollection(BaseModel):
    libraryId: str
    name: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=256)
    ]

    description: Annotated[str, Field(max_length=4096)] | None = None
    set_icon: (
        Annotated[str, StringConstraints(pattern=r"^(cards|mdi-[a-z0-9-]{1,60})$")]
        | None
    ) = None
    set_color: (
        Annotated[str, StringConstraints(pattern=r"^#[a-fA-F0-9]{6}$")] | None
    ) = None


class PersonalTags(BaseModel):
    tags: list[
        Annotated[
            str, StringConstraints(strip_whitespace=True, min_length=1, max_length=256)
        ]
    ] = Field(max_length=256)


def _scope(access, *, set_id=None, picture_id=None):
    return {
        "libraries": json.dumps(sorted(access.library_ids)),
        "assets": json.dumps(access.assets),
        "issuer": access.iss,
        "subject": access.sub,
        "set_id": set_id,
        "picture_id": picture_id,
    }


def _card(row):
    item = dict(row)
    for key in ("attributes", "serviceTags", "userTags"):
        item[key] = json.loads(item[key])
    return item


def _set(conn, params):
    if not 1 <= params["set_id"] <= 2**63 - 1:
        raise HTTPException(404, "Collection not found")
    row = (
        conn.exec_driver_sql(_SETS + " AND s.id = :set_id", params)
        .mappings()
        .one_or_none()
    )
    if row is None:
        raise HTTPException(404, "Collection not found")
    return dict(row)


def read_set(vault, access, set_id):
    return vault.db.run_immediate_read_task(
        lambda session: _set(session.connection(), _scope(access, set_id=set_id))
    )


def read_asset(vault, access, asset_id, set_id=None):
    params = dict(_scope(access, set_id=set_id), asset=asset_id)

    def read(session):
        conn = session.connection()
        conn.exec_driver_sql("BEGIN")
        if set_id is not None:
            _set(conn, params)
        row = (
            conn.exec_driver_sql(
                f"WITH visible AS ({_VISIBLE}) {_CARD} FROM visible v WHERE v.asset_id=:asset",
                params,
            )
            .mappings()
            .one_or_none()
        )
        if row is None:
            raise HTTPException(404, "Asset not found")
        return _card(row)

    return vault.db.run_immediate_read_task(read)


def _collection_response(request, row):
    if "workspaceLibraryId" in request.query_params:
        return {**row, "setId": str(row["id"])}
    return row


def _personal_collection(conn, access, set_id):
    collection = _set(conn, _scope(access, set_id=set_id))
    if not collection["personal"]:
        raise HTTPException(403, "Device collection is managed by MediaWorker")
    return collection


def _picture(conn, params, columns):
    if not 1 <= params["picture_id"] <= 2**63 - 1:
        raise HTTPException(404, "Picture not found")
    row = (
        conn.exec_driver_sql(
            f"WITH visible AS ({_VISIBLE}) {columns} FROM visible v", params
        )
        .mappings()
        .one_or_none()
    )
    if row is None:
        raise HTTPException(404, "Picture not found")
    return row


def read_media(
    vault,
    access,
    picture_id,
    *,
    thumbnail=False,
    extension=None,
    request=None,
    video_reader=None,
):
    row = vault.db.run_immediate_read_task(
        lambda session: _picture(
            session.connection(),
            _scope(access, picture_id=picture_id),
            "SELECT v.file_path, v.format, v.library_id, v.asset_id, v.size_bytes, v.sha256",
        )
    )
    if not thumbnail and row["format"] == "MP4":
        if video_reader is None or (extension and extension.lower() != "mp4"):
            raise HTTPException(404, "Video not found")
        return video_reader(request, access, row)
    root = Path(vault.image_root).resolve()
    file = root / row["file_path"]
    if thumbnail:
        file = Path(str(file) + ".thumb.webp")
    file = file.resolve()
    if not file.is_relative_to(root / ".corvus" / "objects") or not file.is_file():
        raise HTTPException(404, "File not found")
    mime = (
        "image/webp"
        if thumbnail
        else {"JPEG": "image/jpeg", "PNG": "image/png"}.get(
            (row["format"] or "").upper()
        )
    )
    if extension and extension.lower() not in {
        "image/jpeg": ("jpg", "jpeg"),
        "image/png": ("png",),
    }.get(mime, ()):
        raise HTTPException(404, "File not found")
    if mime is None:
        raise HTTPException(404, "Unsupported picture")
    return FileResponse(
        file,
        media_type=mime,
        headers={
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


def create_personal_collection(vault, access, body):
    if body.libraryId not in access.library_ids:
        raise HTTPException(404, "Library not found")

    def create(session):
        conn = session.connection()
        conn.exec_driver_sql("BEGIN IMMEDIATE")
        if not conn.exec_driver_sql(
            "SELECT 1 FROM corvus_library WHERE library_id = ?", (body.libraryId,)
        ).scalar():
            raise HTTPException(404, "Library not found")
        set_id = conn.exec_driver_sql(
            """INSERT INTO pictureset (name, description, set_icon, set_color, locked)
                   VALUES (?, ?, ?, ?, 0)""",
            (body.name, body.description, body.set_icon, body.set_color),
        ).lastrowid
        conn.exec_driver_sql(
            "INSERT INTO corvus_collection (set_id, library_id, issuer, subject) VALUES (?,?,?,?)",
            (set_id, body.libraryId, access.iss, access.sub),
        )
        item = _set(conn, _scope(access, set_id=set_id))
        session.commit()
        return item

    return vault.db.run_task(create)


def change_membership(vault, access, set_id, picture_ids, *, add):
    ids = sorted(set(picture_ids))

    def change(session):
        conn = session.connection()
        conn.exec_driver_sql("BEGIN IMMEDIATE")
        collection = _personal_collection(conn, access, set_id)
        params = dict(
            _scope(access), ids=json.dumps(ids), library=collection["libraryId"]
        )
        count = conn.exec_driver_sql(
            f"""WITH visible AS ({_VISIBLE}) SELECT COUNT(DISTINCT v.id) FROM visible v
                JOIN json_each(:ids) requested ON requested.value=v.id
                WHERE v.library_id=:library""",
            params,
        ).scalar_one()
        if count != len(ids) or any(not 1 <= id <= 2**63 - 1 for id in ids):
            raise HTTPException(404, "Picture not found in library")
        params["set_id"] = set_id
        sql = (
            "INSERT OR IGNORE INTO picturesetmember (set_id,picture_id) SELECT :set_id,value FROM json_each(:ids)"
            if add
            else "DELETE FROM picturesetmember WHERE set_id=:set_id AND picture_id IN (SELECT value FROM json_each(:ids))"
        )
        changed = conn.exec_driver_sql(sql, params).rowcount
        session.commit()
        return changed

    return vault.db.run_task(change)


def make_gallery_router(vault, authorize, video_reader=None):
    router = APIRouter()

    @router.get("/corvus/assets/{asset_id}")
    def get_asset(asset_id: str, set_id: int | None = None, access=Depends(authorize)):
        return read_asset(vault, access, asset_id, set_id)

    @router.get("/picture_sets")
    def list_sets(request: Request, access=Depends(authorize)):
        def read(session):
            rows = session.connection().exec_driver_sql(
                _SETS + " ORDER BY s.name, s.id", _scope(access)
            )
            return [_collection_response(request, row) for row in rows.mappings()]

        return vault.db.run_immediate_read_task(read)

    @router.get("/picture_sets/{set_id}")
    def get_set(set_id: int, request: Request, access=Depends(authorize)):
        return _collection_response(request, read_set(vault, access, set_id))

    @router.post("/corvus/collections", status_code=201)
    def create_collection(
        body: PersonalCollection, request: Request, access=Depends(authorize)
    ):
        item = create_personal_collection(vault, access, body)
        return _collection_response(request, item)

    @router.put("/corvus/collections/{set_id}/members/{picture_id}", status_code=204)
    def add_member(set_id: int, picture_id: int, access=Depends(authorize)):
        change_membership(vault, access, set_id, [picture_id], add=True)

    @router.delete("/corvus/collections/{set_id}/members/{picture_id}", status_code=204)
    def remove_member(set_id: int, picture_id: int, access=Depends(authorize)):
        change_membership(vault, access, set_id, [picture_id], add=False)

    @router.get("/pictures")
    def list_pictures(
        set_id: int | None = None,
        q: str = Query(default="", max_length=512),
        tag: str | None = None,
        source: str | None = None,
        key: str | None = None,
        value: str | None = None,
        offset: int = Query(default=0, ge=0, le=2**63 - 1),
        limit: int = Query(default=50, ge=1, le=200),
        access=Depends(authorize),
    ):
        if len({field is None for field in (source, key, value)}) > 1:
            raise HTTPException(422, "Attribute filter requires source, key and value")
        params = dict(
            _scope(access, set_id=set_id),
            q=q.strip(),
            tag=tag,
            source=source,
            key=key,
            value=value,
            offset=offset,
            limit=limit,
        )

        def read(session):
            conn = session.connection()
            # SQLite's legacy transaction mode does not start a read transaction
            # at SELECT. Keep counts, facets and items on one snapshot.
            conn.exec_driver_sql("BEGIN")
            if set_id is not None:
                _set(conn, params)

            def rows(select):
                return conn.exec_driver_sql(_FILTERED + select, params).mappings()

            page = rows(
                _CARD + " FROM matches v ORDER BY v.id DESC LIMIT :limit OFFSET :offset"
            )
            return {
                "items": [_card(row) for row in page],
                "total": rows("SELECT COUNT(*) n FROM matches").one()["n"],
                "tagFacets": [
                    dict(row)
                    for row in rows("""
                    SELECT t.tag, COUNT(*) count FROM tags t JOIN matches USING (id)
                    GROUP BY t.tag ORDER BY t.tag
                """)
                ],
                "attributeFacets": [
                    dict(row)
                    for row in rows("""
                    SELECT av.source, av.key, av.value, COUNT(*) count
                    FROM attribute_values av JOIN matches USING (id)
                    GROUP BY av.source, av.key, av.value ORDER BY av.source, av.key, av.value
                """)
                ],
            }

        return vault.db.run_immediate_read_task(read)

    @router.get("/pictures/{picture_id}")
    def get_picture(picture_id: int, access=Depends(authorize)):
        return vault.db.run_immediate_read_task(
            lambda session: _card(
                _picture(
                    session.connection(), _scope(access, picture_id=picture_id), _CARD
                )
            )
        )

    @router.put("/pictures/{picture_id}/tags")
    def set_user_tags(picture_id: int, body: PersonalTags, access=Depends(authorize)):
        params = _scope(access, picture_id=picture_id)

        def update(session):
            conn = session.connection()
            conn.exec_driver_sql("BEGIN IMMEDIATE")
            _picture(conn, params, "SELECT v.id")
            conn.exec_driver_sql(
                "DELETE FROM corvus_user_tag WHERE picture_id = :picture_id AND issuer = :issuer AND subject = :subject",
                params,
            )
            tags = sorted(set(body.tags))
            if tags:
                conn.exec_driver_sql(
                    "INSERT INTO corvus_user_tag (picture_id,issuer,subject,tag) VALUES (?,?,?,?)",
                    [(picture_id, access.iss, access.sub, tag) for tag in tags],
                )
            session.commit()
            return {"userTags": tags}

        return vault.db.run_task(update)

    @router.get("/pictures/{picture_id}/thumbnail")
    def thumbnail(picture_id: int, access=Depends(authorize)):
        return read_media(vault, access, picture_id, thumbnail=True)

    @router.api_route("/pictures/{picture_id}/original", methods=["GET", "HEAD"])
    def original(request: Request, picture_id: int, access=Depends(authorize)):
        return read_media(
            vault, access, picture_id, request=request, video_reader=video_reader
        )

    return router
