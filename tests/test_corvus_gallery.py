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
