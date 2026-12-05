"""Personal tag and set actions for the stock PixlStash client."""

import hashlib
import json
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, StringConstraints

from sqlalchemy import update

from pixlstash.db_models.picture_set import PictureSet
from pixlstash.corvus.gallery import (
    _CARD,
    _SETS,
    _VISIBLE,
    PersonalCollection,
    _card,
    _picture,
    _personal_collection,
    _scope,
    change_membership,
    create_personal_collection,
)


class PictureIds(BaseModel):
    picture_ids: list[int]


class TagInput(BaseModel):
    tag: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=256)
    ]


def native_tag_rows(access, picture_id, service_tags, user_tags):
    # The legacy table's key is composite. Its implicit SQLite rowid can be
    # reused after removal; a stale chip must still address only its own tag.
    personal = {}
    for tag in user_tags:
        key = json.dumps([access.iss, access.sub, picture_id, tag], ensure_ascii=False)
        personal[tag] = hashlib.sha256(key.encode()).hexdigest()
    return [
        {"id": personal.get(tag), "tag": tag}
        for tag in sorted(set(service_tags) | personal.keys())
    ]


def make_native_edit_router(vault, authorize):
    router = APIRouter()

    @router.post("/picture_sets")
    def create_set(body: PersonalCollection, access=Depends(authorize)):
        row = create_personal_collection(vault, access, body)
        item = {
            **row,
            "id": str(row["id"]),
            "setId": str(row["id"]),
            "personal": True,
            "description": body.description,
            "set_icon": body.set_icon,
            "set_color": body.set_color,
            "picture_count": 0,
            "thumbnail_url": None,
            "top_picture_ids": [],
        }
        return {"status": "success", "picture_set": item}

    @router.patch("/picture_sets/{set_id:int}")
    def edit_set(set_id: int, body: PersonalCollection, access=Depends(authorize)):
        def edit(session):
            conn = session.connection()
            conn.exec_driver_sql("BEGIN IMMEDIATE")
            collection = _personal_collection(conn, access, set_id)
            if collection["libraryId"] != body.libraryId:
                raise HTTPException(404, "Collection not found")
            fields = body.model_dump(
                include={"name", "description", "set_icon", "set_color"},
                exclude_unset=True,
            )
            session.execute(
                update(PictureSet).where(PictureSet.id == set_id).values(**fields)
            )
            session.commit()
            return {"status": "success"}

        return vault.db.run_task(edit)

    @router.delete("/picture_sets/{set_id:int}")
    def delete_set(set_id: int, access=Depends(authorize)):
        def delete(session):
            conn = session.connection()
            conn.exec_driver_sql("BEGIN IMMEDIATE")
            _personal_collection(conn, access, set_id)
            conn.exec_driver_sql(
                "DELETE FROM picturesetmember WHERE set_id=?", (set_id,)
            )
            conn.exec_driver_sql(
                "DELETE FROM corvus_collection WHERE set_id=?", (set_id,)
            )
            conn.exec_driver_sql("DELETE FROM pictureset WHERE id=?", (set_id,))
            session.commit()
            return {"status": "success"}

        return vault.db.run_task(delete)

    @router.post("/picture_sets/membership")
    def memberships(body: PictureIds, access=Depends(authorize)):
        params = dict(_scope(access), ids=json.dumps(body.picture_ids))

        def read(session):
            rows = session.connection().exec_driver_sql(
                f"""WITH visible AS ({_VISIBLE}), sets AS ({_SETS})
                    SELECT s.id, v.id FROM visible v
                    JOIN picturesetmember m ON m.picture_id=v.id
                    JOIN sets s ON s.id=m.set_id AND s.libraryId=v.library_id
                    WHERE v.id IN (SELECT value FROM json_each(:ids))
                    ORDER BY s.id, v.id""",
                params,
            )
            result = {}
            for set_id, picture_id in rows:
                result.setdefault(str(set_id), []).append(picture_id)
            return result

        return vault.db.run_immediate_read_task(read)

    @router.post("/picture_sets/{set_id:int}/members")
    def add_members(set_id: int, body: PictureIds, access=Depends(authorize)):
        added = change_membership(vault, access, set_id, body.picture_ids, add=True)
        return {"status": "success", "added": added}

    @router.delete("/picture_sets/{set_id:int}/members/{picture_id:int}")
    def remove_member(set_id: int, picture_id: int, access=Depends(authorize)):
        if not change_membership(vault, access, set_id, [picture_id], add=False):
            raise HTTPException(404, "Picture not in set")
        return {"status": "success"}

    def edit_tag(access, picture_id, *, add=None, remove=None):
        params = _scope(access, picture_id=picture_id)

        def update(session):
            conn = session.connection()
            conn.exec_driver_sql("BEGIN IMMEDIATE")
            card = _card(_picture(conn, params, _CARD))
            personal = set(card["userTags"])
            service = set(card["serviceTags"])
            if add is not None:
                if add in service and add not in personal:
                    raise HTTPException(
                        403, "Publication tag is managed by MediaWorker"
                    )
                if add not in personal and len(personal) >= 256:
                    raise HTTPException(422, "Maximum personal tags reached")
                conn.exec_driver_sql(
                    """INSERT OR IGNORE INTO corvus_user_tag(picture_id, issuer, subject, tag)
                       VALUES (:picture_id, :issuer, :subject, :tag)""",
                    dict(params, tag=add),
                )
                personal.add(add)
            else:
                rows = native_tag_rows(access, picture_id, (), personal)
                tag = next((row["tag"] for row in rows if row["id"] == remove), None)
                if tag is None:
                    raise HTTPException(404, "Personal tag not found")
                conn.exec_driver_sql(
                    """DELETE FROM corvus_user_tag WHERE picture_id=:picture_id
                       AND issuer=:issuer AND subject=:subject AND tag=:tag""",
                    dict(params, tag=tag),
                )
                personal.remove(tag)
            session.commit()
            return {
                "status": "success",
                "tags": native_tag_rows(access, picture_id, service, personal),
            }

        return vault.db.run_task(update)

    @router.post("/pictures/{picture_id:int}/tags")
    def add_tag(picture_id: int, body: TagInput, access=Depends(authorize)):
        return edit_tag(access, picture_id, add=body.tag)

    @router.delete("/pictures/{picture_id:int}/tags/{tag_id}")
    def remove_tag(picture_id: int, tag_id: str, access=Depends(authorize)):
        return edit_tag(access, picture_id, remove=tag_id)

    return router
