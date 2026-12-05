from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from io import BytesIO
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image

from pixlstash.corvus.publication import create_publication_router
from pixlstash.database import VaultDatabase


@contextmanager
def catalog(root, authorize=None):
    db = VaultDatabase(str(root / "vault.db"))
    vault = SimpleNamespace(image_root=root, library_uuid="vault-one", db=db)
    try:
        app = FastAPI()
        app.include_router(
            create_publication_router(vault, lambda: None), prefix="/api/v1"
        )
        if authorize is not None:
            from pixlstash.corvus.gallery import make_gallery_router
            from pixlstash.corvus.native import make_native_router

            app.include_router(make_gallery_router(vault, authorize), prefix="/api/v1")
            app.include_router(
                make_native_router(vault, authorize), prefix="/api/v1/native"
            )
        with TestClient(app, base_url="http://test/api/v1/") as client:
            yield client
    finally:
        db.close()


def headers(library):
    return {"X-Corvus-Library-Id": library}


def provision(client, library):
    res = client.post("picture_sets", headers=headers(library), json={"name": "Camera"})
    assert res.status_code == 200, res.text
    return res.json()["picture_set"]["id"]


def upload(client, library, asset, color="red"):
    image = BytesIO()
    Image.new("RGB", (23, 17), color).save(image, "PNG")
    return client.post(
        "pictures/import",
        headers={**headers(library), "Idempotency-Key": asset},
        files={"file": ("photo.png", image.getvalue(), "image/png")},
    )


def result(client, library, task):
    res = client.get(
        "pictures/import/status", headers=headers(library), params={"task_id": task}
    )
    assert res.status_code == 200, res.text
    (row,) = res.json()["results"]
    assert row["status"] == "success"
    return row["picture_id"]


def member(client, library, set_id, picture):
    return client.post(
        f"picture_sets/{set_id}/members",
        headers=headers(library),
        json={"picture_ids": [picture]},
    )


def update(client, asset, library, version, state="published", **metadata):
    return client.put(
        f"corvus/publications/{asset}",
        headers=headers(library),
        json={"libraryId": library, "state": state, "version": version, **metadata},
    )


def test_import_restart_isolation_and_ordering(tmp_path):
    with catalog(tmp_path) as client:
        a, b = provision(client, "library-A"), provision(client, "library-B")
        assert a != b
        tombstone = {"libraryId": "library-A", "version": 1, "state": "deleted"}
        assert (
            client.put(
                "corvus/publications/asset-A",
                headers=headers("library-B"),
                json=tombstone,
            ).status_code
            == 409
        )
        assert (
            client.put("corvus/publications/asset-A", json=tombstone).status_code == 422
        )
        with ThreadPoolExecutor(max_workers=2) as pool:
            response = list(
                pool.map(lambda _: upload(client, "library-A", "asset-A"), range(2))
            )
        task, other = [r.json()["task_id"] for r in response]
        assert task == other
        aid = result(client, "library-A", task)
        assert upload(client, "library-A", "asset-A", "blue").status_code == 409
        assert upload(client, "library-B", "asset-A").status_code == 409
        assert update(client, "asset-A", "library-A", 1).status_code == 409
        orphan = tmp_path / ".corvus/objects/orphan.png"
        orphan.write_bytes(b"partial")
    # New FastAPI app, worker thread, SQLite connections and router. The first
    # process stopped between the import acknowledgement and set membership.
    with catalog(tmp_path) as client:
        assert not orphan.exists()
        assert provision(client, "library-A") == a
        assert upload(client, "library-A", "asset-A").json()["task_id"] == task
        assert result(client, "library-A", task) == aid
        assert (
            client.get(
                "pictures/import/status",
                params={"task_id": task},
                headers=headers("library-B"),
            ).status_code
            == 404
        )
        bid = result(
            client,
            "library-B",
            upload(client, "library-B", "asset-B").json()["task_id"],
        )
        assert aid != bid
        assert member(client, "library-B", b, aid).status_code == 404
        assert member(client, "library-A", a, aid).json()["added"] == 1
        assert member(client, "library-A", a, aid).json()["added"] == 0
        assert member(client, "library-B", b, bid).status_code == 200
        for _ in range(2):
            assert (
                client.post(
                    f"pictures/{aid}/tags",
                    headers=headers("library-A"),
                    json={"tag": "external-upload"},
                ).status_code
                == 200
            )
            assert update(client, "asset-A", "library-A", 1).json()["pictureId"] == aid
        assert (
            update(client, "asset-A", "library-A", 1, tags=["changed"]).status_code
            == 409
        )
        assert (
            update(client, "asset-A", "library-A", 2, tags=["frame"]).status_code == 200
        )
        assert update(client, "asset-A", "library-A", 1).status_code == 409
        assert update(client, "asset-B", "library-B", 1).status_code == 200
        assert update(client, "asset-B", "library-B", 2, "deleted").status_code == 200
        assert update(client, "asset-A", "library-A", 3, "deleted").status_code == 200
        assert list((tmp_path / ".corvus/objects").iterdir()) == []
        # SQLite normally reuses a deleted last rowid. Delayed picture writes
        # to an old ID must also stay closed when a new photo arrives.
        cid = result(
            client,
            "library-A",
            upload(client, "library-A", "asset-C").json()["task_id"],
        )
        assert cid > max(aid, bid)
        assert member(client, "library-A", a, aid).status_code == 404
    with catalog(tmp_path) as client:
        assert upload(client, "library-A", "asset-A").status_code == 410
        assert update(client, "asset-A", "library-A", 2).status_code == 409
        assert update(client, "asset-A", "library-A", 4).status_code == 410
        assert update(client, "asset-A", "library-A", 3, "deleted").status_code == 200
        # A tombstone can reach an empty vault before the import queue.
        assert update(client, "asset-X", "library-A", 2, "deleted").status_code == 200
        assert upload(client, "library-A", "asset-X").status_code == 410
        assert update(client, "asset-Z", "new-library", 3, "deleted").status_code == 200
        provision(client, "new-library")
        assert upload(client, "new-library", "asset-Z").status_code == 410


def test_concurrent_delete_and_import_then_recover_stale_files(tmp_path):
    from unittest.mock import patch

    with catalog(tmp_path) as client:
        provision(client, "device")
        with ThreadPoolExecutor(max_workers=2) as pool:
            importing = pool.submit(upload, client, "device", "race")
            deleting = pool.submit(update, client, "race", "device", 2, "deleted")
            assert importing.result().status_code in (200, 410)
            assert deleting.result().status_code == 200
        assert not list((tmp_path / ".corvus/objects").iterdir())
        assert upload(client, "device", "race").status_code == 410
        task = upload(client, "device", "crash").json()["task_id"]
        assert result(client, "device", task)
        # Simulate a stop after the durable tombstone but before file cleanup.
        with patch("pixlstash.corvus.publication._purge_files"):
            assert update(client, "crash", "device", 2, "deleted").status_code == 200
        assert list((tmp_path / ".corvus/objects").iterdir())
    with catalog(tmp_path) as client:
        assert not list((tmp_path / ".corvus/objects").iterdir())
        assert upload(client, "device", "crash").status_code == 410
