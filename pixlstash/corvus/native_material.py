"""Stock picture metadata and curation within a MediaWorker catalog decision."""

import json
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, StrictBool

from pixlstash.corvus.gallery import _VISIBLE, _picture, _scope
from pixlstash.corvus.identity import remote, require_catalog_edit
from pixlstash.corvus.native import _NATIVE_CARD, _native_card

PictureId = Annotated[int, Field(ge=1, le=2**63 - 1)]
Rating = Annotated[int, Field(strict=True, ge=0, le=5)]


class Caption(BaseModel):
    model_config = ConfigDict(extra="forbid")
    description: Annotated[str, Field(max_length=4096)] | None


class Scores(BaseModel):
    scores: Annotated[dict[PictureId, Rating], Field(min_length=1)]
    only_unscored: StrictBool = True


class Favourites(BaseModel):
    picture_ids: Annotated[
        list[Annotated[PictureId, Field(strict=True)]], Field(min_length=1)
    ]
    favourite: StrictBool


def make_native_material_router(vault, identity):
    router = APIRouter()

    def editorial(request, access, picture_id, caption=None):
        card = vault.db.run_immediate_read_task(
            lambda session: _native_card(
                _picture(
                    session.connection(),
                    _scope(access, picture_id=picture_id),
                    _NATIVE_CARD,
                ),
                actor=access,
            )
        )
        library = card["libraryId"]
        if caption is not None:
            require_catalog_edit(access, library)
        actor = identity.user(request)
        if (actor.iss, actor.sub, actor.sid) != (access.iss, access.sub, access.sid):
            raise HTTPException(401)
        params = {
            k: request.query_params[k]
            for k in ("attemptRef", "filters")
            if k in request.query_params
        }
        options = (
            {"json": {"caption": caption.description or ""}}
            if caption is not None
            else {}
        )
        asset = remote(
            "PATCH" if caption is not None else "GET",
            f"{identity.settings.worker}/v1/libraries/{library}/assets/{card['assetId']}",
            headers={"Authorization": f"Bearer {actor.token}"},
            scoped_resource=True,
            params=params,
            **options,
        )
        if asset.get("id") != card["assetId"]:
            raise HTTPException(503, "Invalid material response")
        identity.check_session(request, actor)
        return {
            **card,
            "description": asset.get("caption") or None,
            "catalogEditable": library in access.editable_library_ids,
        }

    @router.get("/pictures/{picture_id:int}/catalog-metadata")
    def metadata(picture_id: int, request: Request, access=Depends(identity.authorize)):
        return editorial(request, access, picture_id)

    @router.patch("/pictures/{picture_id:int}")
    def edit(
        picture_id: int,
        caption: Caption,
        request: Request,
        access=Depends(identity.authorize),
    ):
        return editorial(request, access, picture_id, caption)

    def update_curation(access, ids, apply):
        def transaction(session):
            conn = session.connection()
            conn.exec_driver_sql("BEGIN IMMEDIATE")
            rows = (
                conn.exec_driver_sql(
                    f"""WITH visible AS ({_VISIBLE})
                    SELECT v.id, v.library_id, p.score, p.favourite
                    FROM visible v JOIN picture p ON p.id=v.id
                    WHERE v.id IN (SELECT value FROM json_each(:ids))""",
                    {**_scope(access), "ids": json.dumps(sorted(ids))},
                )
                .mappings()
                .all()
            )
            if len(rows) != len(ids):
                raise HTTPException(404, "Picture not found")
            for row in rows:
                require_catalog_edit(access, row["library_id"])
            result = apply(conn, rows)
            session.commit()
            return result

        return vault.db.run_task(transaction)

    @router.post("/pictures/apply-scores")
    def score(body: Scores, access=Depends(identity.authorize)):
        def apply(conn, rows):
            skipped = [
                r["id"] for r in rows if body.only_unscored and r["score"] is not None
            ]
            updated = [
                (body.scores[r["id"]], r["id"])
                for r in rows
                if not (body.only_unscored and r["score"] is not None)
                and r["score"] != body.scores[r["id"]]
            ]
            if updated:
                conn.exec_driver_sql("UPDATE picture SET score=? WHERE id=?", updated)
            return {
                "status": "success",
                "updated_ids": sorted(pid for _, pid in updated),
                "updated_count": len(updated),
                "skipped_ids": sorted(skipped),
                "skipped_count": len(skipped),
                "missing_ids": [],
                "missing_count": 0,
                "only_unscored": body.only_unscored,
                "reset_triggered": False,
            }

        return update_curation(access, body.scores.keys(), apply)

    @router.post("/pictures/favourite")
    def favourite(body: Favourites, access=Depends(identity.authorize)):
        def apply(conn, rows):
            updated = sorted(
                r["id"] for r in rows if bool(r["favourite"]) != body.favourite
            )
            if updated:
                conn.exec_driver_sql(
                    "UPDATE picture SET favourite=? WHERE id IN (SELECT value FROM json_each(?))",
                    (body.favourite, json.dumps(updated)),
                )
            return {
                "status": "success",
                "favourite": body.favourite,
                "updated_ids": updated,
                "updated_count": len(updated),
            }

        return update_curation(access, set(body.picture_ids), apply)

    return router
