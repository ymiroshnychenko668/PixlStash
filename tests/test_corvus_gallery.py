import base64
import hashlib
import json
from io import BytesIO
from contextlib import contextmanager
from types import SimpleNamespace

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from PIL import Image, PngImagePlugin
import pytest

from pixlstash.corvus.gallery import make_gallery_router
from pixlstash.corvus.native_workspace import make_native_workspace_router
from pixlstash.corvus.publication import create_publication_router
from pixlstash.database import VaultDatabase
from pixlstash.hub.db import HubDatabase
from pixlstash.hub.workflow_versions import insert_version
from pixlstash.services.workflow_hash import structural_hash
from pixlstash.corvus.workflow_prompt import portable_prompt

from tests.test_corvus_publication import (
    catalog,
    headers,
    member,
    provision,
    result,
    update,
    upload,
)


def publish(client, library, asset, collection, **metadata):
    task = upload(client, library, asset).json()["task_id"]
    picture = result(client, library, task)
    assert member(client, library, collection, picture).is_success
    assert update(client, asset, library, 1, **metadata).is_success
    return picture


def test_issuer_subject_and_current_publication_bound_before_search_and_delivery(
    tmp_path,
):
    scope = SimpleNamespace(
        iss="issuer", sub="alice", sid="s1", assets=[], library_ids=["A"]
    )
    with catalog(tmp_path, lambda: scope) as c:
        a, b = provision(c, "A"), provision(c, "B")
        assert a != b
        assert c.get("picture_sets").json() == [
            {"id": a, "name": "Camera", "libraryId": "A", "personal": 0}
        ]
        assert c.get(f"picture_sets/{b}").status_code == 404
        assert c.get("pictures", params={"set_id": a}).json()["total"] == 0
        attr = [{"source": "plm", "key": "part", "values": ["nut"]}]
        aid = publish(c, "A", "first", a, tags=["first"], attributes=attr)
        aid2 = publish(c, "A", "second", a, tags=["second"])
        bid = publish(c, "B", "other", b, tags=["foreign"])
        assert aid != bid
        # Identical PNGs have independent cards. The Worker decision is the
        # source of truth even before a local deletion/version update arrives.
        scope.assets = [
            ("first", "A", aid, 1),
            ("second", "A", aid2, 1),
            ("other", "B", bid, 1),
        ]
        page = c.get("pictures", params={"limit": 1}).json()
        assert page["total"] == 2
        assert [i["id"] for i in page["items"]] == [aid2]
        assert page["tagFacets"] == [
            {"tag": "first", "count": 1},
            {"tag": "second", "count": 1},
        ]
        assert page["attributeFacets"] == [
            {"source": "plm", "key": "part", "value": "nut", "count": 1}
        ]
        assert (
            c.get(
                "pictures", params={"source": "plm", "key": "part", "value": "nut"}
            ).json()["total"]
            == 1
        )
        assert c.get("pictures", params={"q": "foreign"}).json()["total"] == 0
        assert c.get("pictures", params={"set_id": b}).status_code == 404
        assert (
            c.get(f"pictures/{aid}/original", headers={"Range": "bytes=0-3"}).content
            == b"\x89PNG"
        )
        for endpoint in ("original", "thumbnail"):
            assert (
                c.get(
                    f"pictures/{aid}/{endpoint}", headers={"Range": "bytes=0-1"}
                ).status_code
                == 206
            )
            denied = c.get(f"pictures/{bid}/{endpoint}", headers={"Range": "bytes=0-1"})
            assert denied.status_code == 404 and "content-range" not in denied.headers

        tag_url = f"pictures/{aid}/tags"
        assert c.put(tag_url, json={"tags": ["private", "private"]}).json() == {
            "userTags": ["private"]
        }
        assert c.put(f"pictures/{bid}/tags", json={"tags": []}).status_code == 404
        scope.sub = "bob"
        assert c.get(f"pictures/{aid}").json()["userTags"] == []
        assert c.get("pictures", params={"tag": "private"}).json()["total"] == 0
        assert c.put(tag_url, json={"tags": ["mine"]}).is_success
        scope.sub, scope.iss = "alice", "other-issuer"
        assert c.get(f"pictures/{aid}").json()["userTags"] == []
        scope.iss = "issuer"
        assert update(c, "first", "A", 2, tags=["new-service-tag"]).is_success
        assert c.get(f"pictures/{aid}").status_code == 404
        scope.assets = [("first", "A", aid, 2)]
        assert c.get(f"pictures/{aid}").json()["userTags"] == ["private"]
        assert c.get(f"pictures/{aid}").json()["serviceTags"] == ["new-service-tag"]

        scope.library_ids = ["A", "B"]
        for invalid in [
            ("first", "B", aid, 2),
            ("first", "A", bid, 2),
            ("first", "A", aid, 3),
        ]:
            scope.assets = [invalid]
            assert c.get("pictures").json()["total"] == 0
            assert c.get(f"pictures/{aid}/thumbnail").status_code == 404
        scope.assets = [("other", "B", bid, 1)]
        assert c.get(f"pictures/{bid}").json()["userTags"] == []
        assert update(c, "other", "B", 2, "deleted").is_success
        assert c.get(f"pictures/{bid}/original").status_code == 404


def test_worker_outage_denies_all_gallery_routes(tmp_path):
    def unavailable():
        raise HTTPException(503, "Worker unavailable")

    with catalog(tmp_path, unavailable) as c:
        for path in [
            "picture_sets",
            "picture_sets/1",
            "pictures",
            "pictures/1",
            "pictures/1/thumbnail",
            "pictures/1/original",
        ]:
            assert c.get(path).status_code == 503
        assert c.put("pictures/1/tags", json={"tags": []}).status_code == 503


def test_private_collection_removal_preserves_the_published_device_picture(tmp_path):
    scope = SimpleNamespace(
        iss="issuer", sub="alice", sid="session", assets=[], library_ids=["A"]
    )
    with catalog(tmp_path, lambda: scope) as c:
        device = provision(c, "A")
        picture = publish(c, "A", "photo", device)
        scope.assets = [("photo", "A", picture, 1)]
        private = c.post(
            "corvus/collections", json={"libraryId": "A", "name": "For review"}
        ).json()["id"]
        membership = f"corvus/collections/{private}/members/{picture}"
        assert c.put(membership).status_code == 204
        assert c.put(membership).status_code == 204
        assert c.get("pictures", params={"set_id": private}).json()["total"] == 1
        assert c.put(f"pictures/{picture}/tags", json={"tags": ["keep"]}).is_success
        scope.sub = "bob"
        assert c.get(f"picture_sets/{private}").status_code == 404
        assert c.get("pictures", params={"set_id": private}).status_code == 404
        assert c.delete(membership).status_code == 404
        scope.sub = "alice"
        assert c.delete(membership).status_code == 204
        assert c.get("pictures", params={"set_id": private}).json()["total"] == 0
        assert c.get("pictures", params={"set_id": device}).json()["items"][0][
            "userTags"
        ] == ["keep"]
        assert (
            c.delete(f"corvus/collections/{device}/members/{picture}").status_code
            == 403
        )
        scope.library_ids = []
        assert c.get("picture_sets").json() == []
        assert c.get(f"picture_sets/{private}").status_code == 404
        assert c.put(membership).status_code == 404


def test_native_grid_lightbox_sidebar_and_asset_share_one_authorized_view(tmp_path):
    scope = SimpleNamespace(
        iss="issuer", sub="owner", sid="one", assets=[], library_ids=["A"]
    )
    with catalog(tmp_path, lambda: scope) as c:
        device = provision(c, "A")
        other_set = provision(c, "B")
        picture = publish(
            c,
            "A",
            "blue",
            device,
            tags=["camera"],
            attributes=[{"source": "plm", "key": "part", "values": ["nut"]}],
        )
        second = publish(c, "A", "red", device)
        foreign = publish(c, "B", "hidden", other_set)
        scope.assets = [
            ("blue", "A", picture, 1),
            ("red", "A", second, 1),
            ("hidden", "B", foreign, 1),
        ]
        private = c.post(
            "corvus/collections", json={"libraryId": "A", "name": "Personal"}
        ).json()["id"]
        assert c.put(f"corvus/collections/{private}/members/{picture}").is_success
        assert c.put(f"pictures/{picture}/tags", json={"tags": ["my blue"]}).is_success

        assert {sort["key"] for sort in c.get("native/sort_mechanisms").json()} == {
            "DATE",
            "IMPORTED_AT",
            "IMAGE_SIZE",
        }
        assert c.get("native/pictures/stats").json() == {
            "total": 2,
            "tagged": 1,
            "untagged": 1,
            "avg_tags_per_image": 2.0,
            "total_tags": 2,
            "top_tags": [{"tag": "camera", "count": 1}, {"tag": "my blue", "count": 1}],
        }
        bulk = c.post(
            "native/pictures/tags/bulk_fetch", json={"picture_ids": [picture, foreign]}
        ).json()
        assert [row["id"] for row in bulk] == [picture]
        assert bulk[0]["tags"][0] == {"id": None, "tag": "camera"}
        assert bulk[0]["tags"][1]["tag"] == "my blue" and bulk[0]["tags"][1]["id"]
        assert c.get("native/pictures/count").json() == {"count": 2}
        filtered = {"tag": ["camera", "my blue"], "format": ["jpeg", "png"]}
        assert c.get("native/pictures/count", params=filtered).json() == {"count": 1}
        assert c.get(
            "native/pictures/count", params={**filtered, "rejected_tag": "camera"}
        ).json() == {"count": 0}
        assert c.get("native/pictures/count", params={"format": "mp4"}).json() == {
            "count": 0
        }
        assert c.get(
            "native/pictures/count",
            params={"source": "plm", "key": "part", "value": "nut"},
        ).json() == {"count": 1}
        assert c.get("native/pictures/count", params={"key": "part"}).status_code == 422
        cards = c.get(
            "native/pictures", params={"id": [picture, foreign], "fields": "grid"}
        ).json()
        assert [card["id"] for card in cards] == [picture]
        assert c.get("native/tags", params={"set_id": private}).json() == [
            {"tag": "camera", "count": 1},
            {"tag": "my blue", "count": 1},
        ]
        assert c.get("native/pictures/count", params={"set_id": private}).json() == {
            "count": 1
        }
        sets = c.get("native/picture_sets").json()
        assert {s["id"]: s["picture_count"] for s in sets} == {
            str(private): 1,
            str(device): 2,
        }
        nested = c.get(f"native/picture_sets/{private}").json()
        assert nested["set"]["name"] == "Personal"
        assert [p["id"] for p in nested["pictures"]] == [picture]
        assert (
            c.get("native/pictures/count", params={"tag": "my blue"}).json()["count"]
            == 1
        )
        stream = c.get("native/pictures/stream", params={"batch_limit": 1}).json()
        assert stream["done"] is False and stream["next_offset"] == 1
        assert stream["pictures"][0]["id"] == second
        last = c.get(
            "native/pictures/stream", params={"batch_limit": 1, "offset": 1}
        ).json()
        assert last["done"] and last["next_offset"] == 2
        assert last["pictures"][0]["id"] == picture
        assert last["pictures"][0]["file_path"] == "photo.png"
        assert last["pictures"][0]["format"] == "png"
        assert (
            c.get(
                "native/pictures/search",
                params={
                    "query": "my blue",
                    "threshold": "0.1",
                    "top_n": 10000,
                    "set_id": private,
                },
            ).json()[0]["id"]
            == picture
        )

        metadata = c.get(f"native/pictures/{picture}/metadata").json()
        assert {t["tag"] for t in metadata["tags"]} == {"camera", "my blue"}
        batch = c.post(
            "native/pictures/thumbnails", json={"ids": [picture, foreign]}
        ).json()
        assert set(batch) == {str(picture)}
        assert (
            c.get("native" + batch[str(picture)]["thumbnail"]).headers["content-type"]
            == "image/webp"
        )
        assert (
            c.get(
                f"native/pictures/{picture}.png", headers={"Range": "bytes=0-3"}
            ).content
            == b"\x89PNG"
        )
        assert c.get(f"native/pictures/{picture}.jpg").status_code == 404
        assert (
            c.get("corvus/assets/blue", params={"set_id": private}).json()["id"]
            == picture
        )
        assert c.get("corvus/assets/red", params={"set_id": private}).status_code == 404
        for path in (
            f"native/pictures/{foreign}.png",
            f"native/pictures/thumbnails/{foreign}.webp",
            f"native/pictures/{foreign}/metadata",
            f"native/picture_sets/{other_set}",
            "corvus/assets/hidden",
        ):
            assert c.get(path).status_code == 404

        scope.sub = "other"
        assert c.get("native/tags").json() == [{"tag": "camera", "count": 1}]
        assert c.get("native/pictures/stats").json()["top_tags"] == [
            {"tag": "camera", "count": 1}
        ]
        assert (
            c.get("native/pictures/stats", params={"set_id": private}).status_code
            == 404
        )
        assert c.post(
            "native/pictures/tags/bulk_fetch", json={"picture_ids": [picture, foreign]}
        ).json() == [
            {"id": picture, "libraryId": "A", "tags": [{"id": None, "tag": "camera"}]}
        ]
        assert c.get("native/pictures/search", params={"query": "my blue"}).json() == []
        assert (
            c.get("native/pictures/stream", params={"set_id": private}).status_code
            == 404
        )
        assert (
            c.get("native/pictures/count", params={"set_id": private}).status_code
            == 404
        )
        assert c.get(f"native/picture_sets/{private}").status_code == 404
        assert (
            c.get("corvus/assets/blue", params={"set_id": private}).status_code == 404
        )
        scope.library_ids = []
        assert c.get("native/pictures/count").json() == {"count": 0}
        assert c.get(f"native/pictures/{picture}.png").status_code == 404


def test_native_personal_edits_survive_republication_and_restart(tmp_path):
    scope = SimpleNamespace(
        iss="issuer", sub="alice", sid="session", assets=[], library_ids=["A", "B"]
    )
    with catalog(tmp_path, lambda: scope) as c:
        device_a, device_b = provision(c, "A"), provision(c, "B")
        picture = publish(c, "A", "first", device_a, tags=["camera"])
        foreign = publish(c, "B", "second", device_b, tags=["camera"])
        scope.assets = [("first", "A", picture, 1), ("second", "B", foreign, 1)]

        created = c.post(
            "native/picture_sets", json={"name": "Inspection", "libraryId": "A"}
        ).json()["picture_set"]
        private = created["id"]
        assert (
            private == created["setId"]
            and created["personal"] is True
            and created["libraryId"] == "A"
        )
        members = f"native/picture_sets/{private}/members"
        query = {"picture_ids": [picture], "include_deleted": True}
        assert (
            c.post(members, json={"picture_ids": [picture, foreign]}).status_code == 404
        )
        assert (
            private not in c.post("native/picture_sets/membership", json=query).json()
        )
        assert c.post(members, json={"picture_ids": [picture, picture]}).json() == {
            "added": 1,
            "status": "success",
        }
        assert c.post(members, json={"picture_ids": [picture]}).json()["added"] == 0
        assert (
            c.post(f"native/picture_sets/{device_a}/members", json=query).status_code
            == 403
        )
        assert (
            c.delete(f"native/picture_sets/{device_a}/members/{picture}").status_code
            == 403
        )

        path = f"native/pictures/{picture}/tags"
        assert c.post(path, json={"tag": "camera"}).status_code == 403
        tag = "проверка / тепла"
        response = c.post(path, json={"tag": tag}).json()
        assert (
            response["status"] == "success"
            and next(t for t in response["tags"] if t["tag"] == "camera")["id"] is None
        )
        token = next(t for t in response["tags"] if t["tag"] == tag)["id"]
        assert c.post(path, json={"tag": tag}).json() == response
        scope.sub = "bob"
        own = c.post(path, json={"tag": tag}).json()["tags"]
        bob_token = next(t for t in own if t["tag"] == tag)["id"]
        assert bob_token != token
        assert c.delete(f"{path}/{token}").status_code == 404
        assert c.delete(f"{members}/{picture}").status_code == 404
        assert c.post(members, json=query).status_code == 404
        assert c.post("native/picture_sets/membership", json=query).json() == {
            str(device_a): [picture]
        }

    with catalog(tmp_path, lambda: scope) as c:
        assert update(c, "first", "A", 1, tags=["camera"]).is_success
        scope.sub = "alice"
        assert (
            c.get(f"native/pictures/{picture}/metadata").json()["tags"]
            == response["tags"]
        )
        assert c.post("native/picture_sets/membership", json=query).json() == {
            private: [picture],
            str(device_a): [picture],
        }
        assert c.delete(f"{members}/{picture}").json() == {"status": "success"}
        assert c.post("native/picture_sets/membership", json=query).json() == {
            str(device_a): [picture]
        }
        assert c.delete(f"{path}/{token}").json()["tags"] == [
            {"tag": "camera", "id": None}
        ]
        scope.sub = "bob"
        assert c.get(f"native/pictures/{picture}/metadata").json()["tags"] == own
        scope.library_ids = ["B"]
        assert c.post(path, json={"tag": "denied"}).status_code == 404
        assert c.delete(f"{path}/{bob_token}").status_code == 404
        assert c.post("native/picture_sets/membership", json=query).json() == {}
        assert (
            c.post(
                "native/picture_sets", json={"name": "Blocked", "libraryId": "A"}
            ).status_code
            == 404
        )


@contextmanager
def native_inventory(tmp_path, scope, worker_workflow):
    vault = SimpleNamespace(
        db=VaultDatabase(str(tmp_path / "vault.db")),
        library_uuid="vault",
        image_root=tmp_path,
    )
    try:
        with HubDatabase(str(tmp_path / "hub.db")) as hub:
            app = FastAPI()
            app.include_router(
                create_publication_router(vault, lambda: None), prefix="/api/v1"
            )
            app.include_router(
                make_gallery_router(vault, lambda: scope), prefix="/api/v1"
            )
            app.include_router(
                make_native_workspace_router(
                    vault, lambda: scope, hub.path, worker_workflow
                ),
                prefix="/api/v1/native",
            )
            with TestClient(app, base_url="http://localhost/api/v1/") as c:
                yield c, hub, vault
    finally:
        vault.db.close()


def seed_native_inventory(hub, vault, red, other, visible, hidden):
    imported = "manual:" + "1" * 32
    foreign = "manual:" + "2" * 32
    recipe = "a" * 64
    checkpoint, lora, secret = [k * 64 for k in "cde"]
    with hub.transaction() as conn:
        conn.executemany(
            "INSERT INTO workflow_document(workflow_id,document,origin,created_at) VALUES (?,'private prompt','import','2026')",
            [(imported,), (foreign,)],
        )
        conn.execute(
            "INSERT INTO workflow_topology VALUES (?,'v1',2,'2026')",
            (recipe,),
        )
        conn.execute(
            "INSERT INTO workflow_recipe VALUES (?,?,'v1',2,'2026')",
            (recipe, recipe),
        )
        conn.execute(
            "INSERT INTO workflow_recipe_asset VALUES (?,'checkpoint_sha256',?)",
            (recipe, checkpoint),
        )
        for i, digest, kind, filename in (
            (10, checkpoint, "checkpoint", "folder/check.safetensors"),
            (11, lora, "adapter", r"C:\operator\lens.safetensors"),
            (12, secret, "adapter", "secret.safetensors"),
        ):
            conn.execute(
                """INSERT INTO model(id,sha256,file_kind,filename,file_size,display_name,provenance,kind) VALUES(?,?,?,?,?,'private name','scanned','lora')""",
                (i, digest, kind, filename, 42),
            )
        conn.execute(
            "INSERT INTO model_folder(id,kind,path,host_path,owner,movable) VALUES(19,'user','/private/owner','/dev/private','secret owner','no')"
        )
        conn.executemany(
            "INSERT INTO model_file(model_id,model_folder_id,relpath,state) VALUES (?,19,'private-path-' || ?,'present')",
            [(i, i) for i in (10, 11, 12)],
        )

    def seed(session):
        conn = session.connection()
        conn.exec_driver_sql(
            "UPDATE picture SET run_workflow_id=?, workflow_structural_hash=? WHERE id=?",
            (imported, recipe, visible),
        )
        conn.exec_driver_sql(
            "UPDATE picture SET run_workflow_id=? WHERE id=?",
            (foreign, hidden),
        )
        conn.exec_driver_sql(
            "INSERT INTO adapter_attachment(adapter_sha256,entity_type,entity_id) VALUES (?,'set',?)",
            [(lora, red), (secret, other)],
        )
        session.commit()

    vault.db.run_task(seed)
    return imported, foreign


def test_native_workflows_models_and_folders_use_only_current_picture_grants(tmp_path):
    scope = SimpleNamespace(
        iss="issuer", sub="alice", sid="s", assets=[], library_ids=["red"]
    )
    source = {}

    def worker_workflow(request, access, set_id, *, asset_id=None):
        return source.get(access.sub)

    with native_inventory(tmp_path, scope, worker_workflow) as (c, hub, vault):
        red, other = provision(c, "red"), provision(c, "private")
        visible = publish(c, "red", "frame", red)
        hidden = publish(c, "private", "other", other)
        scope.assets = [
            ("frame", "red", visible, 1),
            ("other", "private", hidden, 1),
        ]
        assert c.get("native/workflows").json() == {
            "editorSources": [
                {"assetId": "frame", "libraryId": "red", "pictureId": visible}
            ],
            "cards": [],
            "hidden": 0,
            "one_offs": 0,
        }
        assert c.get("native/checkpoints").json()["checkpoints"] == []
        assert c.get("native/adapters").json()["adapters"] == []
        assert c.get("native/model-folders").json()["folders"] == []
        assert "SDXL 1.0" in c.get("native/models/base-models").json()["base_models"]

        own_set = c.post(
            "corvus/collections", json={"libraryId": "red", "name": "My shelf"}
        ).json()["id"]
        assert (
            c.put(f"corvus/collections/{own_set}/members/{visible}").status_code == 204
        )
        imported, foreign = seed_native_inventory(
            hub, vault, own_set, other, visible, hidden
        )
        source["alice"] = {
            "name": "Edit source",
            "graph": {
                "1": {
                    "class_type": "PixlStashPictureLoader",
                    "inputs": {"picture_ids": "1"},
                },
                "2": {
                    "class_type": "PixlStashPictureSaver",
                    "inputs": {
                        "images": ["1", 0],
                        "filename_prefix": "frame",
                        "save_workflow": False,
                    },
                },
            },
            "assetId": "frame",
            "pictureId": visible,
            "libraryId": "red",
        }
        cards = c.get("native/workflows", params={"set_id": red}).json()["cards"]
        assert len(cards) == 2
        assert {row["id"] for row in cards if not row.get("editorSource")} == {imported}
        card = next(row for row in cards if row.get("editorSource"))
        assert card["editorSource"] == {
            "workflowId": card["id"],
            "graphRef": digest(source["alice"]["graph"]),
            "assetId": "frame",
            "pictureId": visible,
            "libraryId": "red",
        }
        detail = c.get("native/workflows/" + imported).json()
        assert detail["card"]["picture_count"] == 1
        assert [p["picture_id"] for p in detail["card"]["covers"]] == [visible]
        assert "private prompt" not in json.dumps(detail)
        assert c.get(f"native/workflows/{imported}/pictures").json() == [visible]
        assert c.get(f"native/workflows/{foreign}/pictures").status_code == 404
        assert c.get(f"native/workflows/{card['id']}/pictures").json() == []
        assert (
            c.get(
                "native/adapters", params=[("set_id", red), ("set_id", other)]
            ).status_code
            == 404
        )
        assert c.get("native/workflows/" + foreign).status_code == 404
        assert c.get("native/workflows/" + card["id"]).json()["editorNodeTypes"] == [
            "PixlStashPictureLoader",
            "PixlStashPictureSaver",
        ]
        assert c.get("native/workflows", params={"set_id": other}).status_code == 404
        models = (
            c.get("native/checkpoints").json()["checkpoints"]
            + c.get("native/adapters").json()["adapters"]
        )
        assert [m["filename"] for m in models] == [
            "check.safetensors",
            "lens.safetensors",
        ]
        assert models[0]["pictures_verified"] == 1
        assert all(
            word not in json.dumps(models)
            for word in ("secret", "operator", "private name", "private-path")
        )
        folder = c.get("native/model-folders", params={"set_id": own_set}).json()[
            "folders"
        ]
        assert [(r["file_count"], r["present_bytes"]) for r in folder] == [(2, 84)]
        assert all(
            word not in json.dumps(folder) for word in ("owner", "private", "secret")
        )
        scope.sub = "bob"
        assert c.get("native/adapters").json() == {"adapters": []}
        assert (
            c.get("native/model-folders", params={"set_id": own_set}).status_code == 404
        )
        assert c.get("native/workflows/" + card["id"]).status_code == 404
        scope.assets = []
        for route, key in (
            ("workflows", "cards"),
            ("adapters", "adapters"),
            ("checkpoints", "checkpoints"),
            ("model-folders", "folders"),
        ):
            assert c.get("native/" + route).json()[key] == []


def digest(prompt):
    return hashlib.sha256(
        json.dumps(
            prompt, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode()
    ).hexdigest()


def test_selected_graph_replays_exact_published_prompt_or_pinned_revision(tmp_path):
    scope = SimpleNamespace(
        iss="issuer", sub="alice", sid="s", assets=[], library_ids=["red"]
    )
    default = {
        "1": {"class_type": "PixlStashPictureLoader", "inputs": {"picture_ids": "1"}},
        "2": {
            "class_type": "PixlStashPictureSaver",
            "inputs": {
                "images": ["1", 0],
                "filename_prefix": "frame",
                "save_workflow": False,
            },
        },
    }
    inverse = {
        "8": default["1"],
        "9": {"class_type": "ImageInvert", "inputs": {"image": ["8", 0]}},
        "10": {
            "class_type": "PixlStashPictureSaver",
            "inputs": {
                "images": ["9", 0],
                "filename_prefix": "frame",
                "save_workflow": True,
            },
        },
    }
    preview = {
        "21": default["1"],
        "26": {"class_type": "PreviewImage", "inputs": {"images": ["21", 0]}},
    }
    ids = {}

    def registry(request, access, set_id, *, asset_id=None):
        asset = asset_id or request.query_params.get("assetId", "derived")
        if (
            access.sub == "alice"
            and asset in ids
            and request.headers.get("Authorization") == "Bearer operator"
        ):
            return {
                "graph": default,
                "name": "Edit",
                "pictureId": ids[asset],
                "assetId": asset,
                "libraryId": "red",
            }

    with native_inventory(tmp_path, scope, registry) as (c, hub, vault):
        original = provision(c, "red")
        lineage = [
            {"source": "MediaWorker", "key": "origin", "values": ["comfyui-derived"]},
            {"source": "MediaWorker", "key": "sourceAssetId", "values": ["frame"]},
        ]
        ids["frame"] = publish(c, "red", "frame", original)
        ids["other"] = publish(c, "red", "other", original)
        ids["revision"] = publish(c, "red", "revision", original, attributes=lineage)
        png = BytesIO()
        chunks = PngImagePlugin.PngInfo()
        chunks.add_text(
            "prompt",
            json.dumps(
                {
                    **inverse,
                    "9": {**inverse["9"], "_meta": {"title": "private metadata"}},
                }
            ),
        )
        Image.new("RGB", (22, 12)).save(png, "PNG", pnginfo=chunks)
        task = c.post(
            "pictures/import",
            headers={**headers("red"), "Idempotency-Key": "derived"},
            files={"file": ("result.png", png.getvalue(), "image/png")},
        ).json()["task_id"]
        ids["derived"] = result(c, "red", task)
        assert member(c, "red", original, ids["derived"]).is_success
        assert update(c, "derived", "red", 1, attributes=lineage).is_success
        scope.assets = [(asset, "red", pid, 1) for asset, pid in ids.items()]

        manual = "manual:" + "a" * 32
        with hub.transaction() as conn:
            conn.execute(
                "INSERT INTO workflow_document(workflow_id,document,origin,created_at) VALUES (?,?,'import','2026')",
                (manual, json.dumps(default)),
            )
            insert_version(
                conn,
                manual,
                1,
                '{"nodes":[],"links":[]}',
                json.dumps(preview),
                "import",
            )
            insert_version(conn, manual, 2, json.dumps(default), None, "run")

        def pin(session):
            session.connection().exec_driver_sql(
                "UPDATE picture SET run_workflow_id=?,run_workflow_version=1 WHERE id=?",
                (manual, ids["revision"]),
            )
            session.commit()

        vault.db.run_task(pin)
        query = {"workspaceLibraryId": "red", "assetId": "frame", "set_id": original}
        c.headers["Authorization"] = "Bearer operator"
        cards = c.get("native/workflows", params=query).json()["cards"]
        assert len(cards) == 3
        cards_by_ref = {card["editorSource"]["graphRef"]: card for card in cards}
        assert cards_by_ref[digest(preview)]["id"] == manual
        for prompt in [inverse, preview, default]:
            ref = digest(prompt)
            card = cards_by_ref[ref]
            route = f"native/workflows/{card['id']}/editor-graph"
            read = c.get(route, params={**query, "graphRef": ref})
            assert read.json() == {
                "graphRef": ref,
                "workflowId": card["id"],
                "assetId": "frame",
                "libraryId": "red",
                "graphJson": json.dumps(
                    prompt, sort_keys=True, separators=(",", ":"), ensure_ascii=False
                ),
            }
            if prompt != default:
                assert (
                    c.get(
                        route, params={**query, "graphRef": digest(default)}
                    ).status_code
                    == 404
                )
                assert (
                    c.get(
                        route, params={**query, "assetId": "other", "graphRef": ref}
                    ).status_code
                    == 404
                )
            assert (
                c.get(
                    route,
                    params={**query, "workspaceLibraryId": "other", "graphRef": ref},
                ).status_code
                == 404
            )
            assert (
                c.get(
                    route, params={**query, "set_id": 852, "graphRef": ref}
                ).status_code
                == 404
            )

        route = f"native/workflows/{cards_by_ref[digest(inverse)]['id']}/editor-graph"
        bound = {**query, "graphRef": digest(inverse)}
        assert (
            c.get(
                route, params={k: v for k, v in bound.items() if k != "assetId"}
            ).status_code
            == 404
        )
        # A list with no selected picture can have a different default source.
        unbound = c.get(
            "native/workflows", params={"workspaceLibraryId": "red"}
        ).json()["cards"]
        assert {card["editorSource"]["assetId"] for card in unbound} == {
            "frame",
            "derived",
        }
        c.headers["Authorization"] = "Bearer readonly"
        viewer = c.get("native/workflows", params=query).json()
        assert viewer["editorSources"] == [
            {"assetId": "frame", "libraryId": "red", "pictureId": ids["frame"]}
        ]
        assert {card["editorSource"]["graphRef"] for card in viewer["cards"]} == {
            digest(inverse),
            digest(preview),
        }
        assert "graphJson" not in json.dumps(viewer)
        assert c.get(route, params=bound).status_code == 404
        del c.headers["Authorization"]
        assert c.get(route, params=bound).status_code == 401
        c.headers["Authorization"] = "Bearer operator"
        # The same hub card can hold runs from multiple actual revisions.
        # Distinct node IDs can share the stock structural hash (it ignores IDs).
        different = {
            "41": preview["21"],
            "46": {"class_type": "PreviewImage", "inputs": {"images": ["41", 0]}},
        }
        assert structural_hash(different) == structural_hash(preview)
        ids["revision2"] = publish(c, "red", "revision2", original, attributes=lineage)
        scope.assets.append(("revision2", "red", ids["revision2"], 1))
        with hub.transaction() as conn:
            insert_version(conn, manual, 3, json.dumps(different), None, "run")

        def pin_other(session):
            session.connection().exec_driver_sql(
                "UPDATE picture SET run_workflow_id=?,run_workflow_version=3 WHERE id=?",
                (manual, ids["revision2"]),
            )
            session.commit()

        vault.db.run_task(pin_other)
        multiple = c.get("native/workflows", params=query).json()["cards"]
        for prompt in (preview, different):
            ref = digest(prompt)
            card = next(
                card for card in multiple if card["editorSource"]["graphRef"] == ref
            )
            assert card["id"] == manual + "@" + ref
            exact = f"native/workflows/{card['id']}/editor-graph"
            response = c.get(exact, params={**query, "graphRef": ref})
            assert json.loads(response.json()["graphJson"]) == prompt
            assert (
                c.get(exact, params={**query, "graphRef": digest(default)}).status_code
                == 404
            )
        assert (
            c.get(
                f"native/workflows/{manual}/editor-graph",
                params={**query, "graphRef": digest(preview)},
            ).status_code
            == 404
        )
        scope.sub = "bob"
        assert c.get(route, params=bound).status_code == 404
        scope.sub = "alice"
        for removed in ("derived", "frame"):
            scope.assets = [
                (asset, "red", pid, 1) for asset, pid in ids.items() if asset != removed
            ]
            assert c.get(route, params=bound).status_code == 404

        # The protected parent relation does not bridge two print attempts.
        attempt = {
            "source": "MediaWorker",
            "key": "attemptRef",
            "values": ["different-attempt"],
        }
        assert update(c, "derived", "red", 2, attributes=[*lineage, attempt]).is_success
        scope.assets = [
            (asset, "red", pid, 2 if asset == "derived" else 1)
            for asset, pid in ids.items()
        ]
        assert c.get(route, params=bound).status_code == 404


@pytest.mark.parametrize(
    "changed",
    [
        {"class_type": "LoadImage", "inputs": {"image": "elsewhere"}},
        {"class_type": "PixlStashPictureLoader", "inputs": {"picture_ids": "5"}},
        {
            "class_type": "PixlStashPictureLoader",
            "inputs": {"picture_ids": "1", "token": "other"},
        },
        {"class_type": "ImageInvert", "inputs": {"image": ["9", 0]}},
        {"class_type": "ImageInvert", "inputs": {"image": ["1", 0]}},
        {"class_type": "ImageInvert", "inputs": {"image": ["2", 0]}},
        {"class_type": "ImageInvert", "inputs": {"image": ["2", False]}},
    ],
)
def test_private_cpu_prompt_refuses_unknown_nodes_and_invalid_links(changed):
    assert (
        portable_prompt(
            {
                "1": changed,
                "2": {"class_type": "PreviewImage", "inputs": {"images": ["1", 0]}},
            }
        )
        is None
    )


def test_external_source_prompt_matches_mediaworker_acceptance_png(tmp_path):
    # The externally published 3x2 blue PNG contains the actual Comfy API prompt.
    png = base64.b64decode(
        b"iVBORw0KGgoAAAANSUhEUgAAAAMAAAACCAIAAAASFvFNAAABCXRFWHRwcm9tcHQAeyIxMSI6"
        b"eyJjbGFzc190eXBlIjoiUGl4bFN0YXNoUGljdHVyZUxvYWRlciIsImlucHV0cyI6eyJwaWN0"
        b"dXJlX2lkcyI6IjEifX0sIjI1Ijp7ImNsYXNzX3R5cGUiOiJJbWFnZUludmVydCIsImlucHV0"
        b"cyI6eyJpbWFnZSI6WyIxMSIsMF19fSwiMzkiOnsiY2xhc3NfdHlwZSI6IlBpeGxTdGFzaFBp"
        b"Y3R1cmVTYXZlciIsImlucHV0cyI6eyJmaWxlbmFtZV9wcmVmaXgiOiJmcmFtZSIsImltYWdl"
        b"cyI6WyIyNSIsMF0sInNhdmVfd29ya2Zsb3ciOmZhbHNlfX19ZpgoNgAAACt0RVh0VGl0bGUA"
        b"Q29tcGFjdCBQTE0yIHdvcmtzcGFjZSB3b3JrZmxvdyBwcm9vZnUV0yMAAAAPSURBVHicY2Bg"
        b"+A9DMBYANd4F++KWYJ4AAAAASUVORK5CYII="
    )
    assert (
        hashlib.sha256(png).hexdigest()
        == "3e92fcabea56453f35da7be90f626797bf4ba003ce8905f6cbd40b8cfe78b456"
    )
    scope = SimpleNamespace(
        iss="issuer", sub="a", sid="s", assets=[], library_ids=["blue"]
    )
    asset = "blue-frame"
    ref = "fad24495832b0eab0daa41f5919557807f687493d26c787f8e3d2842f1977878"

    def registry(request, access, set_id, *, asset_id=None):
        if (
            asset_id == asset
            and request.headers.get("Authorization") == "Bearer operator"
        ):
            return {
                "assetId": asset,
                "pictureId": scope.assets[0][2],
                "libraryId": "blue",
                "name": "Edit",
                "graph": {
                    "1": {
                        "class_type": "PixlStashPictureLoader",
                        "inputs": {"picture_ids": "1"},
                    },
                    "2": {"class_type": "PreviewImage", "inputs": {"images": ["1", 0]}},
                },
            }

    with native_inventory(tmp_path, scope, registry) as (client, _, _vault):
        device_set = provision(client, "blue")
        task = client.post(
            "pictures/import",
            headers={**headers("blue"), "Idempotency-Key": asset},
            files={"file": ("source.png", png, "image/png")},
        ).json()["task_id"]
        pid = result(client, "blue", task)
        assert member(client, "blue", device_set, pid).is_success
        assert update(client, asset, "blue", 1).is_success
        scope.assets.append((asset, "blue", pid, 1))
        query = {"workspaceLibraryId": "blue", "assetId": asset, "set_id": device_set}
        response = client.get("native/workflows", params=query).json()
        (card,) = response["cards"]
        source = {"assetId": asset, "pictureId": pid, "libraryId": "blue"}
        assert response["editorSources"] == [source]
        key = "embedded:" + ref
        assert card["editorSource"] == {**source, "workflowId": key, "graphRef": ref}
        detail = client.get("native/workflows/" + key, params=query).json()
        assert detail["editorNodeTypes"] == [
            "ImageInvert",
            "PixlStashPictureLoader",
            "PixlStashPictureSaver",
        ]
        assert (
            client.get(
                "native/workflows/" + key + "/editor-graph",
                params={**query, "graphRef": ref},
                headers={"Authorization": "Bearer viewer"},
            ).status_code
            == 404
        )
        reply = client.get(
            "native/workflows/" + key + "/editor-graph",
            params={**query, "graphRef": ref},
            headers={"Authorization": "Bearer operator"},
        )
        raw = reply.json()["graphJson"]
        assert hashlib.sha256(raw.encode("utf-8")).hexdigest() == ref
        with Image.open(BytesIO(png)) as image:
            assert raw == image.info["prompt"]
