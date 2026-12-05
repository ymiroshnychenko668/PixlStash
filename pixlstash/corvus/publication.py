"""The MediaWorker write side of one dedicated PixlStash vault."""

import hashlib
import json
import os
import shutil
from contextlib import contextmanager
from io import BytesIO
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    Header,
    HTTPException,
    Request,
    UploadFile,
)
from PIL import Image, ImageOps, UnidentifiedImageError
from pydantic import BaseModel, ConfigDict, Field, ValidationError

Identifier = Annotated[str, Field(min_length=1, max_length=255)]
LibraryHeader = Annotated[Identifier, Header(alias="X-Corvus-Library-Id")]
AssetHeader = Annotated[Identifier, Header(alias="Idempotency-Key")]
_OBJECTS = ".corvus/objects"
_CHUNK = 1024 * 1024


class DeviceSet(BaseModel):
    name: Annotated[str, Field(min_length=1)]


class ServiceTag(BaseModel):
    tag: Identifier


class Membership(BaseModel):
    picture_ids: list[int]


class Attribute(BaseModel):
    source: Identifier
    key: Identifier
    values: list[str]


class Publication(BaseModel):
    model_config = ConfigDict(extra="forbid")

    libraryId: Identifier
    version: Annotated[int, Field(strict=True, ge=1, le=2**63 - 1)]
    state: Literal["published", "deleted"]
    tags: list[Identifier] | None = None
    attributes: list[Attribute] | None = None


PositiveSize = Annotated[int, Field(strict=True, ge=1, le=2**63 - 1)]


class VideoReference(BaseModel):
    model_config = ConfigDict(extra="forbid")

    contentType: Literal["video/mp4"]
    title: Identifier
    sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    sizeBytes: PositiveSize
    width: PositiveSize
    height: PositiveSize


async def _video_reference(
    request: Request, video: Annotated[str | None, Form()] = None
):
    values = (await request.form()).getlist("video")
    if not values:
        return None
    # An empty or ambiguous reference must never import its poster as a photo.
    if len(values) != 1 or not video:
        raise HTTPException(422, "Expected one video reference")
    try:
        return VideoReference.model_validate_json(video)
    except ValidationError:
        raise HTTPException(422, "Invalid video reference") from None


@contextmanager
def _write(session):
    connection = session.connection()
    # Fence the files as well as the read/modify/write sequence against another
    # writer or a recovering process using the same SQLite vault.
    connection.exec_driver_sql("BEGIN IMMEDIATE")
    try:
        yield connection.exec_driver_sql
        session.commit()
    except BaseException:
        session.rollback()
        raise


def _require_library(sql, library_id):
    set_id = sql(
        "SELECT set_id FROM corvus_library WHERE library_id=?", (library_id,)
    ).scalar_one_or_none()
    if set_id is None:
        raise HTTPException(404, "Unknown device library")
    return set_id


def _get_publication(sql, asset_id):
    return (
        sql(
            """SELECT c.*, p.format, p.width, p.height, p.size_bytes, p.original_file_name, p.file_path
               FROM corvus_publication c LEFT JOIN picture p ON p.id = c.picture_id
               WHERE c.asset_id=?""",
            (asset_id,),
        )
        .mappings()
        .first()
    )


def _inspect_image(file, video=None):
    try:
        with Image.open(file) as image:
            if image.format not in {"JPEG", "PNG"}:
                raise HTTPException(415, "Expected JPEG or PNG")
            fmt, size = image.format, image.size
            image.thumbnail((512, 512))
            thumb = BytesIO()
            ImageOps.exif_transpose(image).convert("RGB").save(thumb, "WEBP")
    except (OSError, ValueError, UnidentifiedImageError, Image.DecompressionBombError):
        raise HTTPException(415, "Invalid image") from None
    if video is not None:
        return (
            "MP4",
            (video.width, video.height),
            thumb.getvalue(),
            video.sha256,
            video.sizeBytes,
        )
    file.seek(0)
    sha256 = hashlib.sha256()
    length = 0
    while block := file.read(_CHUNK):
        length += len(block)
        sha256.update(block)
    file.seek(0)
    return fmt, size, thumb.getvalue(), sha256.hexdigest(), length


def _fsync_directory(path):
    # Windows flushes the writable file handles above and does not support
    # fsync on an open directory (same convention as vault backup/restore).
    if os.name == "nt":
        return
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _recover_files(session, image_root):
    # Videos have a thumbnail here. Their original stays in MediaWorker.
    # A crash before INSERT commits, or after DELETE commits, can strand one.
    with _write(session) as sql:
        directory = image_root / _OBJECTS
        directory.mkdir(parents=True, exist_ok=True)
        _fsync_directory(directory.parent)
        _fsync_directory(image_root)
        files = sql(
            """SELECT p.file_path, p.format FROM corvus_publication c
               JOIN picture p ON p.id=c.picture_id WHERE c.state != 'deleted'"""
        )
        keep = set()
        for relative, fmt in files:
            path = image_root / relative
            keep.add(Path(str(path) + ".thumb.webp"))
            if fmt != "MP4":
                keep.add(path)
        for path in directory.iterdir():
            if path.is_file() and path not in keep:
                path.unlink()
        _fsync_directory(directory)


def _provision(session, vault_uuid, library_id, name):
    with _write(session) as sql:
        set_id = sql(
            "SELECT set_id FROM corvus_library WHERE library_id=?", (library_id,)
        ).scalar_one_or_none()
        if set_id is None:
            set_id = sql(
                "INSERT INTO pictureset (name,locked) VALUES (?,0)", (name,)
            ).lastrowid
            sql(
                """INSERT INTO corvus_library(library_id,set_id) VALUES (?,?)
                   ON CONFLICT(library_id) DO UPDATE SET set_id=excluded.set_id""",
                (library_id, set_id),
            )
        else:
            sql("UPDATE pictureset SET name=? WHERE id=?", (name, set_id))
        return {
            "status": "success",
            "picture_set": {"id": set_id, "name": name},
            "libraryId": library_id,
            "vaultUuid": vault_uuid,
        }


def _import(session, image_root, library_id, asset_id, title, file, image_info):
    fmt, (width, height), thumbnail, digest, size = image_info
    with _write(session) as sql:
        _require_library(sql, library_id)
        row = _get_publication(sql, asset_id)
        if row:
            if row["library_id"] != library_id:
                raise HTTPException(409, "Asset already bound")
            if row["state"] == "deleted":
                raise HTTPException(410, "Asset deleted")
            if row["sha256"] != digest:
                raise HTTPException(409, "Import key already used with different bytes")
            if row["format"] != fmt:
                raise HTTPException(
                    409, "Import key already used with a different format"
                )
            if fmt == "MP4":
                projection = (
                    row["original_file_name"],
                    row["width"],
                    row["height"],
                    row["size_bytes"],
                )
                if projection != (title, width, height, size):
                    raise HTTPException(
                        409, "Video reference already bound with different metadata"
                    )
                poster = image_root / (row["file_path"] + ".thumb.webp")
                if poster.read_bytes() != thumbnail:
                    raise HTTPException(
                        409, "Video reference already bound with a different poster"
                    )
            return {"task_id": row["task_id"]}

        task_id = str(uuid4())
        extension = {"JPEG": "jpg", "PNG": "png", "MP4": "mp4"}[fmt]
        relative = f"{_OBJECTS}/{task_id}.{extension}"
        path = image_root / relative
        thumb = Path(str(path) + ".thumb.webp")
        try:
            if fmt != "MP4":
                with path.open("xb") as out:
                    shutil.copyfileobj(file, out, _CHUNK)
                    out.flush()
                    os.fsync(out.fileno())
            with thumb.open("xb") as out:
                out.write(thumbnail)
                out.flush()
                os.fsync(out.fileno())
            _fsync_directory(path.parent)
            picture_id = sql(
                """INSERT INTO picture(id, file_path, original_file_name, format, width, height,
                       size_bytes, imported_at, deleted)
                   SELECT MAX(last_id, COALESCE((SELECT MAX(id) FROM picture),0)) + 1,
                          ?,?,?,?,?,?,CURRENT_TIMESTAMP,0 FROM corvus_picture_sequence""",
                (relative, title, fmt, width, height, size),
            ).lastrowid
            sql("UPDATE corvus_picture_sequence SET last_id=?", (picture_id,))
            sql(
                """INSERT INTO corvus_publication
                   (asset_id,library_id,picture_id,state,task_id,sha256)
                   VALUES (?,?,?,'imported',?,?)""",
                (asset_id, library_id, picture_id, task_id, digest),
            )
        except BaseException:
            thumb.unlink(missing_ok=True)
            path.unlink(missing_ok=True)
            raise
        return {"task_id": task_id}


def _import_status(session, task_id, library_id):
    row = (
        session.connection()
        .exec_driver_sql(
            """SELECT c.picture_id, c.sha256, p.original_file_name
           FROM corvus_publication c JOIN picture p ON p.id=c.picture_id
           WHERE c.task_id=? AND c.library_id=? AND c.state!='deleted'""",
            (task_id, library_id),
        )
        .mappings()
        .first()
    )
    if row is None:
        raise HTTPException(404, "Task not found")
    return {
        "status": "completed",
        "stage": "completed",
        "total": 1,
        "processed": 1,
        "progress": 100.0,
        "imported_count": 1,
        "duplicate_count": 0,
        "results": [
            {
                "status": "success",
                "picture_id": row["picture_id"],
                "file": row["original_file_name"],
                "sha256": row["sha256"],
            }
        ],
    }


def _add_members(session, set_id, library_id, picture_ids):
    with _write(session) as sql:
        if _require_library(sql, library_id) != set_id:
            raise HTTPException(404, "Unknown device set")
        added = 0
        for picture_id in set(picture_ids):
            if not sql(
                """SELECT 1 FROM corvus_publication
                   WHERE picture_id=? AND library_id=? AND state!='deleted'""",
                (picture_id, library_id),
            ).scalar():
                raise HTTPException(404, "Unknown device picture")
            added += sql(
                "INSERT OR IGNORE INTO picturesetmember(set_id,picture_id) VALUES (?,?)",
                (set_id, picture_id),
            ).rowcount
        return {"status": "success", "added": added}


def _add_service_tag(session, pic_id, library_id, tag):
    with _write(session) as sql:
        row = (
            sql(
                """SELECT state,service_tags FROM corvus_publication
               WHERE picture_id=? AND library_id=? AND state!='deleted'""",
                (pic_id, library_id),
            )
            .mappings()
            .first()
        )
        if row is None:
            raise HTTPException(404, "Unknown device picture")
        tags = set(json.loads(row["service_tags"]))
        if tag not in tags:
            if row["state"] != "imported":
                raise HTTPException(409, "Use a new publication version to update tags")
            tags.add(tag)
            sql(
                "UPDATE corvus_publication SET service_tags=? WHERE picture_id=?",
                (json.dumps(sorted(tags)), pic_id),
            )
        return {"status": "success", "tags": sorted(tags)}


def _set_publication(session, asset_id, change):
    """Commit visibility first. The caller retries physical cleanup after a crash."""
    with _write(session) as sql:
        library_id = change.libraryId
        row = _get_publication(sql, asset_id)
        if row is not None and row["library_id"] != library_id:
            raise HTTPException(409, "Asset already bound")
        if row is not None and change.version < row["version"]:
            raise HTTPException(409, "Stale publication version")
        if change.state == "deleted":
            if (
                row is not None
                and row["version"] == change.version
                and row["state"] != "deleted"
            ):
                raise HTTPException(409, "Version already committed")
            # A tombstone can arrive while provisioning is being retried.
            # The device set remains absent until its registration arrives.
            sql(
                "INSERT OR IGNORE INTO corvus_library(library_id) VALUES (?)",
                (library_id,),
            )
            sql(
                """INSERT INTO corvus_publication (asset_id, library_id, state, version)
                   VALUES (?,?,'deleted',?)
                   ON CONFLICT(asset_id) DO UPDATE SET state='deleted', version=excluded.version,
                     picture_id=NULL, sha256=NULL, service_tags='[]', attributes='[]'""",
                (asset_id, library_id, change.version),
            )
            if row is not None and row["picture_id"] is not None:
                sql("DELETE FROM picture WHERE id=?", (row["picture_id"],))
            return None, row["task_id"] if row else None
        if row is None:
            raise HTTPException(409, "Import required")
        if row["state"] == "deleted":
            raise HTTPException(410, "Asset deleted")
        set_id = _require_library(sql, library_id)
        member = sql(
            "SELECT 1 FROM picturesetmember WHERE set_id=? AND picture_id=?",
            (set_id, row["picture_id"]),
        ).scalar()
        if not member:
            raise HTTPException(409, "Device set membership required")
        tags = (
            row["service_tags"]
            if change.tags is None
            else json.dumps(sorted(set(change.tags)))
        )
        attributes = (
            row["attributes"]
            if change.attributes is None
            else json.dumps([a.model_dump() for a in change.attributes], sort_keys=True)
        )
        if row["version"] == change.version and (
            tags != row["service_tags"] or attributes != row["attributes"]
        ):
            raise HTTPException(409, "Version already committed")
        sql(
            """UPDATE corvus_publication SET state='published', version=?, service_tags=?,
               attributes=? WHERE asset_id=?""",
            (change.version, tags, attributes, asset_id),
        )
        return row["picture_id"], None


def _purge_files(root, task_id):
    # The UUID is generated by the import and unique for all time, including
    # tombstones. A later publication can never adopt one of these paths.
    for ext in ("png", "jpg", "mp4"):
        base = root / _OBJECTS / f"{task_id}.{ext}"
        base.unlink(missing_ok=True)
        Path(str(base) + ".thumb.webp").unlink(missing_ok=True)
    _fsync_directory(root / _OBJECTS)


def create_publication_router(vault, require_service):
    router = APIRouter(dependencies=[Depends(require_service)])
    root = Path(vault.image_root)
    vault.db.run_task(_recover_files, root)

    @router.post("/picture_sets")
    def provision(payload: DeviceSet, library_id: LibraryHeader):
        return vault.db.run_task(
            _provision, vault.library_uuid, library_id, payload.name
        )

    @router.post("/pictures/import")
    def import_picture(
        file: Annotated[UploadFile, File()],
        library_id: LibraryHeader,
        asset_id: AssetHeader,
        video: Annotated[VideoReference | None, Depends(_video_reference)],
    ):
        if video is not None:
            try:
                if (
                    str(UUID(library_id)) != library_id
                    or str(UUID(asset_id)) != asset_id
                ):
                    raise ValueError
            except ValueError:
                raise HTTPException(
                    422, "Video references require UUID library and asset IDs"
                ) from None
        info = _inspect_image(file.file, video)
        title = (
            video.title
            if video is not None
            else Path((file.filename or "image").replace("\\", "/")).name
        )
        return vault.db.run_task(
            _import, root, library_id, asset_id, title, file.file, info
        )

    @router.get("/pictures/import/status")
    def import_status(task_id: str, library_id: LibraryHeader):
        return vault.db.run_immediate_read_task(_import_status, task_id, library_id)

    @router.post("/picture_sets/{set_id}/members")
    def members(set_id: int, payload: Membership, library_id: LibraryHeader):
        return vault.db.run_task(_add_members, set_id, library_id, payload.picture_ids)

    @router.post("/pictures/{picture_id}/tags")
    def add_tag(picture_id: int, body: ServiceTag, library_id: LibraryHeader):
        return vault.db.run_task(_add_service_tag, picture_id, library_id, body.tag)

    @router.put("/corvus/publications/{asset_id}")
    def update_publication(
        asset_id: Identifier,
        change: Publication,
        library_id: LibraryHeader,
    ):
        if library_id != change.libraryId:
            raise HTTPException(409, "Conflicting device library")
        picture_id, purge_task = vault.db.run_task(_set_publication, asset_id, change)
        if purge_task:
            _purge_files(root, purge_task)
        return {
            "assetId": asset_id,
            "libraryId": change.libraryId,
            "vaultUuid": vault.library_uuid,
            "pictureId": picture_id,
            "version": change.version,
            "state": change.state,
        }

    return router
