from types import SimpleNamespace

from fastapi import HTTPException

from tests.test_corvus_publication import (
    catalog,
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
        ).json() == [{"id": picture, "tags": [{"id": None, "tag": "camera"}]}]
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
