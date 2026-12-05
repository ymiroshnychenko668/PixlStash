import hashlib
import json
import sqlite3
from io import BytesIO
from uuid import uuid4

from PIL import Image

from tests.test_corvus_publication import catalog, headers, member, provision, update


def poster(color="red"):
    image = BytesIO()
    Image.new("RGB", (48, 32), color).save(image, "PNG")
    return image.getvalue()


def reference():
    return {
        "contentType": "video/mp4",
        "title": "print.mp4",
        "sha256": hashlib.sha256(b"recording").hexdigest(),
        "sizeBytes": 18586,
        "width": 1920,
        "height": 1080,
    }


def upload(client, library, asset, data, video=None):
    files = [("file", ("poster.png", data, "image/png"))]
    if video is not None:
        files.append(("video", (None, video)))
    return client.post(
        "pictures/import",
        headers={**headers(library), "Idempotency-Key": asset},
        files=files,
    )


def status(client, library, task):
    return client.get(
        "pictures/import/status", headers=headers(library), params={"task_id": task}
    )


def test_video_reference_keeps_only_poster_across_restart_and_delete(tmp_path):
    a, b, asset_a, asset_b = (str(uuid4()) for _ in range(4))
    video = reference()
    metadata = json.dumps(video)
    image = poster()
    objects = tmp_path / ".corvus/objects"
    with catalog(tmp_path) as client:
        set_a = provision(client, a)
        set_b = provision(client, b)
        task = upload(client, a, asset_a, image, metadata).json()["task_id"]
        (card,) = status(client, a, task).json()["results"]
        assert card["sha256"] == video["sha256"]
        assert card["file"] == video["title"]
        picture = card["picture_id"]
        assert list(objects.iterdir()) == [objects / f"{task}.mp4.thumb.webp"]
        with Image.open(objects / f"{task}.mp4.thumb.webp") as thumb:
            assert thumb.format == "WEBP"
            assert thumb.size == (48, 32)
        with sqlite3.connect(tmp_path / "vault.db") as db:
            assert db.execute(
                "SELECT format, width, height, size_bytes FROM picture WHERE id=?",
                (picture,),
            ).fetchone() == ("MP4", 1920, 1080, 18586)
        # A stale local original can never become a valid video backup or export.
        (objects / f"{task}.mp4").write_bytes(b"stranded")
    with catalog(tmp_path) as client:
        assert not (objects / f"{task}.mp4").exists()
        assert upload(client, a, asset_a, image, metadata).json()["task_id"] == task
        assert status(client, b, task).status_code == 404
        assert upload(client, b, asset_a, image, metadata).status_code == 409
        task_b = upload(client, b, asset_b, image, metadata).json()["task_id"]
        picture_b = status(client, b, task_b).json()["results"][0]["picture_id"]
        assert task_b != task and picture_b != picture
        assert member(client, b, set_b, picture).status_code == 404
        assert member(client, a, set_a, picture).is_success
        assert member(client, b, set_b, picture_b).is_success
        assert update(client, asset_b, b, 1).is_success
        assert update(client, asset_a, a, 1).json()["pictureId"] == picture
        assert update(client, asset_a, a, 1).json()["pictureId"] == picture
        assert update(client, asset_a, a, 2, "deleted").is_success
        assert update(client, asset_a, a, 2, "deleted").is_success
        assert upload(client, a, asset_a, image, metadata).status_code == 410
        assert status(client, a, task).status_code == 404
        assert list(objects.iterdir()) == [objects / f"{task_b}.mp4.thumb.webp"]


def test_video_reference_idempotency_covers_source_format_and_projection(tmp_path):
    library, photo_asset, video_asset = (str(uuid4()) for _ in range(3))
    image = poster()
    # A trusted caller with a colliding declared digest cannot retype an asset.
    metadata = reference() | {"sha256": hashlib.sha256(image).hexdigest()}
    with catalog(tmp_path) as client:
        provision(client, library)
        assert upload(client, library, photo_asset, image).is_success
        assert (
            upload(
                client, library, photo_asset, image, json.dumps(metadata)
            ).status_code
            == 409
        )
        assert upload(
            client, library, video_asset, image, json.dumps(metadata)
        ).is_success
        assert upload(client, library, video_asset, image).status_code == 409
        for changed in (
            {"sha256": "b" * 64},
            {"width": 24},
            {"height": 45},
            {"sizeBytes": 983},
            {"title": "another.mp4"},
        ):
            response = upload(
                client, library, video_asset, image, json.dumps(metadata | changed)
            )
            assert response.status_code == 409, changed
        assert (
            upload(
                client, library, video_asset, poster("blue"), json.dumps(metadata)
            ).status_code
            == 409
        )


def test_invalid_video_reference_never_imports_poster_as_photo(tmp_path):
    library, asset = str(uuid4()), str(uuid4())
    video = reference()
    image = poster()
    with catalog(tmp_path) as client:
        provision(client, library)
        for invalid in (
            "",
            "{",
            "null",
            "{}",
            json.dumps(video | {"sha256": "z" * 64}),
            json.dumps(video | {"sizeBytes": True}),
            json.dumps(video | {"width": 0}),
            json.dumps(video | {"contentType": "image/png"}),
            json.dumps(video | {"url": "file:///clip.mp4"}),
        ):
            assert upload(client, library, asset, image, invalid).status_code == 422, (
                invalid
            )
        assert (
            upload(client, library, asset, b"unreadable", json.dumps(video)).status_code
            == 415
        )
        assert (
            upload(
                client, library, "legacy-photo-id", image, json.dumps(video)
            ).status_code
            == 422
        )
        assert (
            upload(
                client, "legacy-library", asset, image, json.dumps(video)
            ).status_code
            == 422
        )
        assert list((tmp_path / ".corvus/objects").iterdir()) == []
