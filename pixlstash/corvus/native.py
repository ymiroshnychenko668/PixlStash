"""PixlStash Media workspace contracts backed by the authorized publication view."""

import json

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel
from pixlstash.db_models.picture import SortMechanism

from pixlstash.corvus.native_edits import (
    PictureIds,
    make_native_edit_router,
    native_tag_rows,
)

from pixlstash.corvus.gallery import (
    _CARD,
    _FILTERED,
    _SETS,
    _TAGS,
    _VISIBLE,
    _card,
    _picture,
    _scope,
    _set,
    read_media,
)


class ThumbnailBatch(BaseModel):
    ids: list[int]


_NATIVE_CARD = (
    _CARD
    + ", v.format, v.created_at, v.imported_at, v.size_bytes, v.score, v.favourite"
)
_SORTS = {
    "DATE": "v.created_at",
    "IMPORTED_AT": "v.imported_at",
    "IMAGE_SIZE": "(v.width * v.height)",
}


# The grid uses display names; vault object paths belong to the publisher.
def _native_card(row, *, actor=None):
    card = _card(row)
    tags = (
        native_tag_rows(actor, card["id"], card["serviceTags"], card["userTags"])
        if actor is not None
        else sorted(set(card["serviceTags"]) | set(card["userTags"]))
    )
    return {
        **card,
        "original_file_name": card["title"],
        "file_path": card["title"],
        "format": card["format"].lower(),
        "favourite": bool(card["favourite"]),
        "tags": tags,
    }


def _thumbnail_path(id):
    return f"/pictures/thumbnails/{id}.webp"


def _native_sets(conn, params):
    where = "WHERE s.id=:set_id" if params["set_id"] is not None else ""
    rows = conn.exec_driver_sql(
        f"""WITH visible AS MATERIALIZED ({_VISIBLE})
            SELECT s.*, details.description, details.set_icon, details.set_color,
                   COUNT(v.id) AS picture_count, MAX(v.id) AS cover
            FROM ({_SETS}) s
            LEFT JOIN pictureset details ON s.personal=1 AND details.id=s.id
            LEFT JOIN picturesetmember m ON m.set_id=s.id
            LEFT JOIN visible v ON v.id=m.picture_id AND v.library_id=s.libraryId
            {where} GROUP BY s.id ORDER BY s.name, s.id""",
        params,
    ).mappings()
    return [
        {
            "id": str(row["id"]),
            "setId": str(row["id"]),
            "libraryId": row["libraryId"],
            "name": row["name"],
            "personal": bool(row["personal"]),
            "description": row["description"],
            "set_icon": row["set_icon"],
            "set_color": row["set_color"],
            "picture_count": row["picture_count"],
            "thumbnail_url": _thumbnail_path(row["cover"])
            if row["cover"] is not None
            else None,
            "top_picture_ids": [row["cover"]] if row["cover"] is not None else [],
        }
        for row in rows
    ]


_NATIVE_MATCHES = (
    _FILTERED
    + """
    , selected AS (
        SELECT v.* FROM matches v
        WHERE (:formats='[]' OR upper(v.format) IN (SELECT value FROM json_each(:formats)))
          AND (:ids='[]' OR CAST(v.id AS TEXT) IN (SELECT value FROM json_each(:ids)))
          AND (:selected_tags='[]' OR NOT EXISTS (
              SELECT value FROM json_each(:selected_tags)
              EXCEPT SELECT t.tag FROM tags t WHERE t.id=v.id
          ))
          AND NOT EXISTS (
              SELECT t.tag FROM tags t JOIN json_each(:rejected_tags) r ON r.value=t.tag
              WHERE t.id=v.id
          )
    )
"""
)


def _read_listing(vault, access, request, set_id, read, *, q=""):
    args = request.query_params
    if len(args.getlist("set_id")) > 1 or args.getlist("set_ids"):
        raise HTTPException(422, "Select a single collection")
    source, key, value = (args.get(name) for name in ("source", "key", "value"))
    if len({field is None for field in (source, key, value)}) > 1:
        raise HTTPException(422, "Attribute filter requires source, key and value")
    params = dict(
        _scope(access, set_id=set_id),
        q=q.strip(),
        tag=None,
        source=source,
        key=key,
        value=value,
        formats=json.dumps([v.upper() for v in args.getlist("format")]),
        selected_tags=json.dumps(args.getlist("tag")),
        rejected_tags=json.dumps(args.getlist("rejected_tag")),
        ids=json.dumps(args.getlist("id")),
    )

    def transaction(session):
        conn = session.connection()
        conn.exec_driver_sql("BEGIN")
        if set_id is not None:
            _set(conn, params)
        return read(conn, params)

    return vault.db.run_immediate_read_task(transaction)


def _page(conn, params, offset, limit, sort, descending):
    order = _SORTS.get(sort, "v.id")
    direction = "DESC" if descending else "ASC"
    sql = (
        _NATIVE_MATCHES
        + _NATIVE_CARD
        + f" FROM selected v ORDER BY {order} {direction}, v.id {direction} LIMIT :limit OFFSET :offset"
    )
    rows = conn.exec_driver_sql(sql, dict(params, limit=limit, offset=offset))
    return [_native_card(row) for row in rows.mappings()]


def _tag_counts(conn, params, limit):
    rows = conn.exec_driver_sql(
        _NATIVE_MATCHES
        + """
            SELECT t.tag, COUNT(*) AS count FROM selected v JOIN tags t ON t.id=v.id
            GROUP BY t.tag ORDER BY count DESC, t.tag LIMIT :limit""",
        dict(params, limit=limit),
    )
    return [dict(row) for row in rows.mappings()]


def make_native_router(vault, authorize, video_reader=None):
    router = APIRouter()
    router.include_router(make_native_edit_router(vault, authorize))

    @router.get("/sort_mechanisms")
    def sort_mechanisms(access=Depends(authorize)):
        return [sort for sort in SortMechanism.all() if sort["key"] in _SORTS]

    @router.get("/tags")
    def tags(request: Request, set_id: int | None = None, access=Depends(authorize)):
        return _read_listing(
            vault,
            access,
            request,
            set_id,
            lambda conn, params: _tag_counts(conn, params, -1),
        )

    @router.get("/picture_sets")
    def sets(access=Depends(authorize)):
        return vault.db.run_immediate_read_task(
            lambda session: _native_sets(session.connection(), _scope(access))
        )

    @router.get("/picture_sets/{set_id:int}")
    def get_set(set_id: int, info: bool = False, access=Depends(authorize)):
        params = _scope(access, set_id=set_id)

        def read(session):
            conn = session.connection()
            conn.exec_driver_sql("BEGIN")
            _set(conn, params)
            collection = _native_sets(conn, params)[0]
            if info:
                return collection
            pictures = conn.exec_driver_sql(
                f"WITH visible AS ({_VISIBLE}) {_NATIVE_CARD} FROM visible v ORDER BY v.id DESC",
                params,
            ).mappings()
            return {
                "set": collection,
                "pictures": [_native_card(row) for row in pictures],
            }

        return vault.db.run_immediate_read_task(read)

    @router.get("/pictures/count")
    def count(request: Request, set_id: int | None = None, access=Depends(authorize)):
        def read(conn, params):
            return {
                "count": conn.exec_driver_sql(
                    _NATIVE_MATCHES + " SELECT COUNT(*) FROM selected", params
                ).scalar_one()
            }

        return _read_listing(vault, access, request, set_id, read)

    @router.get("/pictures/stats")
    def stats(request: Request, set_id: int | None = None, access=Depends(authorize)):
        def read(conn, params):
            total, tagged, total_tags = conn.exec_driver_sql(
                _NATIVE_MATCHES
                + """
                    SELECT COUNT(DISTINCT v.id), COUNT(DISTINCT t.id), COUNT(t.tag)
                    FROM selected v LEFT JOIN tags t ON t.id=v.id
                """,
                params,
            ).one()
            return {
                "total": total,
                "tagged": tagged,
                "untagged": total - tagged,
                "total_tags": total_tags,
                "avg_tags_per_image": round(total_tags / tagged, 2) if tagged else 0.0,
                "top_tags": _tag_counts(conn, params, 20),
            }

        return _read_listing(vault, access, request, set_id, read)

    @router.get("/pictures/stream")
    def stream(
        request: Request,
        set_id: int | None = None,
        offset: int = Query(0, ge=0, le=2**63 - 1),
        batch_limit: int = Query(1000, ge=1, le=5000),
        descending: bool = True,
        access=Depends(authorize),
    ):
        rows = _read_listing(
            vault,
            access,
            request,
            set_id,
            lambda conn, params: _page(
                conn,
                params,
                offset,
                batch_limit + 1,
                request.query_params.get("sort"),
                descending,
            ),
        )
        pictures = rows[:batch_limit]
        return {
            "pictures": pictures,
            "done": len(rows) <= batch_limit,
            "next_offset": offset + len(pictures),
        }

    @router.get("/pictures")
    def pictures(
        request: Request,
        set_id: int | None = None,
        offset: int = Query(0, ge=0, le=2**63 - 1),
        limit: int = Query(10000, ge=0, le=2**63 - 1),
        descending: bool = True,
        access=Depends(authorize),
    ):
        return _read_listing(
            vault,
            access,
            request,
            set_id,
            lambda conn, params: _page(
                conn,
                params,
                offset,
                limit,
                request.query_params.get("sort"),
                descending,
            ),
        )

    @router.get("/pictures/search")
    def search(
        request: Request,
        query: str = Query(max_length=512),
        set_id: int | None = None,
        top_n: int = Query(10000, ge=1, le=10000),
        access=Depends(authorize),
    ):
        return _read_listing(
            vault,
            access,
            request,
            set_id,
            lambda conn, params: _page(conn, params, 0, top_n, None, True),
            q=query,
        )

    @router.get("/pictures/{picture_id:int}/metadata")
    def metadata(picture_id: int, access=Depends(authorize)):
        return vault.db.run_immediate_read_task(
            lambda session: _native_card(
                _picture(
                    session.connection(),
                    _scope(access, picture_id=picture_id),
                    _NATIVE_CARD,
                ),
                actor=access,
            )
        )

    @router.post("/pictures/thumbnails")
    def thumbnails(body: ThumbnailBatch, access=Depends(authorize)):
        params = dict(_scope(access), ids=json.dumps(body.ids))

        def read(session):
            rows = session.connection().exec_driver_sql(
                f"WITH visible AS ({_VISIBLE}) SELECT id FROM visible WHERE id IN (SELECT value FROM json_each(:ids))",
                params,
            )
            return {
                id: {
                    "thumbnail": _thumbnail_path(id),
                    "faces": [],
                    "detections": [],
                    "penalised_tags": [],
                }
                for id in rows.scalars()
            }

        return vault.db.run_immediate_read_task(read)

    @router.post("/pictures/tags/bulk_fetch")
    def bulk_tags(body: PictureIds, access=Depends(authorize)):
        # Match the stock selection sidebar's 200-id batch contract.
        params = dict(_scope(access), ids=json.dumps(body.picture_ids[:200]))

        def read(session):
            rows = session.connection().exec_driver_sql(
                f"""WITH visible AS ({_VISIBLE})
                    SELECT v.id, v.library_id, v.service_tags, (SELECT json_group_array(tag) FROM {_TAGS})
                    FROM json_each(:ids) requested JOIN visible v ON v.id=requested.value
                    ORDER BY requested.key""",
                params,
            )
            return [
                {
                    "id": id,
                    "libraryId": library,
                    "tags": native_tag_rows(
                        access, id, json.loads(service), json.loads(personal)
                    ),
                }
                for id, library, service, personal in rows
            ]

        return vault.db.run_immediate_read_task(read)

    @router.get("/pictures/thumbnails/{picture_id:int}.webp")
    def thumbnail(picture_id: int, access=Depends(authorize)):
        return read_media(vault, access, picture_id, thumbnail=True)

    @router.api_route("/pictures/{picture_id:int}.{extension}", methods=["GET", "HEAD"])
    def original(
        request: Request, picture_id: int, extension: str, access=Depends(authorize)
    ):
        return read_media(
            vault,
            access,
            picture_id,
            extension=extension,
            request=request,
            video_reader=video_reader,
        )

    return router
