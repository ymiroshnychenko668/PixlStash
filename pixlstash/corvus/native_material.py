"""Stock picture metadata and curation within a MediaWorker catalog decision."""

import json
import re
import ssl
from typing import Annotated
from uuid import UUID

import httpx

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StrictBool

from pixlstash.corvus.gallery import _VISIBLE, _picture, _scope
from pixlstash.corvus.identity import remote, require_catalog_edit, workspace_library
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

    def current_actor(request, access):
        actor = identity.user(request)
        if (actor.iss, actor.sub, actor.sid) != (access.iss, access.sub, access.sid):
            raise HTTPException(401)
        return actor

    def picture_card(access, picture_id):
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

    def editorial(request, access, picture_id, caption=None):
        card = picture_card(access, picture_id)
        library = card["libraryId"]
        if caption is not None:
            require_catalog_edit(access, library)
        actor = current_actor(request, access)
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

    def import_target(request, access):
        library = workspace_library(request)
        if not library:
            raise HTTPException(422, "Choose a destination library")
        require_catalog_edit(access, library)
        actor = current_actor(request, access)
        url = f"{identity.settings.worker}/v1/libraries/{library}/catalog-imports"
        params = {
            k: request.query_params[k]
            for k in ("attemptRef",)
            if k in request.query_params
        }
        return actor, url, params

    @router.post("/pictures/import")
    async def import_picture(
        request: Request,
        title: Annotated[str, Field(min_length=1, max_length=512)],
        access=Depends(identity.authorize),
    ):
        actor, url, params = import_target(request, access)
        mime = request.headers.get("content-type", "").lower()
        if mime not in ("image/png", "image/jpeg"):
            raise HTTPException(415, "Choose a JPEG or PNG photo")
        key = request.headers.get("idempotency-key", "")
        if not re.fullmatch(r"[!-~]{1,200}", key):
            raise HTTPException(422, "An Idempotency-Key is required")
        headers = {
            "Authorization": f"Bearer {actor.token}",
            "Content-Type": mime,
            "Idempotency-Key": key,
        }
        if length := request.headers.get("content-length"):
            if (
                not length.isascii()
                or not length.isdecimal()
                or len(length) > 10
                or not 1 <= int(length) <= 1024**3
            ):
                raise HTTPException(413, "Unsupported photo length")
            headers["Content-Length"] = length
        try:
            async with httpx.AsyncClient(
                trust_env=False,
                verify=ssl.create_default_context(),
                follow_redirects=False,
                timeout=httpx.Timeout(60, connect=3),
            ) as client:
                result = await client.post(
                    url,
                    headers=headers,
                    params={**params, "title": title},
                    content=request.stream(),
                )
        except httpx.RequestError:
            raise HTTPException(503, "Photo import unavailable") from None
        identity.check_session(request, actor)
        if result.status_code in (400, 401, 403, 404, 409, 413, 415, 507):
            raise HTTPException(
                result.status_code, "MediaWorker did not accept the photo"
            )
        if result.status_code not in (200, 202):
            raise HTTPException(503, "Photo import unavailable")
        try:
            receipt = result.json()
            asset = str(UUID(receipt["assetId"]))
            state = receipt["state"]
            if state not in ("queued", "publishing", "published", "failed", "deleted"):
                raise ValueError
        except (KeyError, TypeError, ValueError):
            raise HTTPException(503, "Invalid import receipt") from None
        return JSONResponse(
            {"assetId": asset, "state": state}, status_code=result.status_code
        )

    @router.get("/pictures/import/{asset_id}")
    def import_status(
        asset_id: UUID, request: Request, access=Depends(identity.authorize)
    ):
        actor, url, params = import_target(request, access)
        receipt = remote(
            "GET",
            f"{url}/{asset_id}",
            headers={"Authorization": f"Bearer {actor.token}"},
            params=params,
            scoped_resource=True,
        )
        identity.check_session(request, actor)
        if receipt.get("assetId") != str(asset_id):
            raise HTTPException(503, "Invalid import receipt")
        if receipt.get("state") == "published":
            picture_id = receipt.get("pictureId")
            if type(picture_id) is not int or picture_id <= 0:
                raise HTTPException(503, "Invalid published picture receipt")
            library = workspace_library(request)

            def visible(scope):
                return any(
                    row[:3] == (str(asset_id), library, picture_id)
                    for row in scope.assets
                )

            if not visible(access):
                # Publication can finish between the authorization read and the receipt.
                # Recheck the same library, attempt and filters before returning its picture.
                access = identity.authorize(request)
                if (actor.iss, actor.sub, actor.sid) != (
                    access.iss,
                    access.sub,
                    access.sid,
                ):
                    raise HTTPException(401)
                require_catalog_edit(access, library)
            receipt["visible"] = visible(access)
            if not receipt["visible"]:
                receipt.pop("pictureId", None)
        return receipt

    @router.delete("/pictures/{picture_id:int}")
    def delete_picture(
        picture_id: int, request: Request, access=Depends(identity.authorize)
    ):
        card = picture_card(access, picture_id)
        require_catalog_edit(access, card["libraryId"])
        actor = current_actor(request, access)
        params = {
            k: request.query_params[k]
            for k in ("attemptRef",)
            if k in request.query_params
        }
        receipt = remote(
            "DELETE",
            f"{identity.settings.worker}/v1/libraries/{card['libraryId']}/assets/{card['assetId']}",
            headers={"Authorization": f"Bearer {actor.token}"},
            params=params,
            scoped_resource=True,
        )
        identity.check_session(request, actor)
        if (
            receipt.get("assetId") != card["assetId"]
            or receipt.get("state") != "deleted"
        ):
            raise HTTPException(503, "Invalid removal receipt")
        return receipt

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
