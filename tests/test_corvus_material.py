from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
from pixlstash.corvus.native_material import make_native_material_router
from pixlstash.corvus.publication import create_publication_router
from pixlstash.database import VaultDatabase
from tests.test_corvus_gallery import publish
from tests.test_corvus_publication import provision


def test_material_description_and_curation_follow_the_current_worker_decision(
    tmp_path, monkeypatch
):
    db = VaultDatabase(str(tmp_path / "vault.db"))
    vault = SimpleNamespace(db=db, library_uuid="vault-one", image_root=tmp_path)
    scope = SimpleNamespace(
        iss="issuer",
        sub="subject",
        sid="session",
        assets=[],
        library_ids=["A", "B"],
        editable_library_ids={"A"},
    )
    actor = SimpleNamespace(
        iss=scope.iss, sub=scope.sub, sid=scope.sid, token="test-personal-token"
    )
    identity = SimpleNamespace(
        authorize=lambda: scope,
        user=lambda request: actor,
        check_session=lambda request, user: user,
        settings=SimpleNamespace(worker="https://worker.test"),
    )
    worker_asset = {"id": "first", "caption": "Original"}

    def worker(method, url, *, headers, params, **options):
        assert url == "https://worker.test/v1/libraries/A/assets/first"
        assert headers == {"Authorization": "Bearer test-personal-token"}
        assert params == {"attemptRef": "print-1"}
        if method == "DELETE":
            return {"assetId": "first", "state": "deleted"}
        if method == "PATCH":
            worker_asset.update(options["json"])
        return worker_asset

    monkeypatch.setattr("pixlstash.corvus.native_material.remote", worker)
    app = FastAPI()
    app.include_router(create_publication_router(vault, lambda: None), prefix="/api/v1")
    app.include_router(
        make_native_material_router(vault, identity), prefix="/api/v1/native"
    )
    try:
        with TestClient(app, base_url="http://test/api/v1/") as c:
            first = publish(c, "A", "first", provision(c, "A"))
            second = publish(c, "B", "second", provision(c, "B"))
            scope.assets = [("first", "A", first, 1), ("second", "B", second, 1)]
            path = f"native/pictures/{first}"
            params = {"attemptRef": "print-1"}
            assert (
                c.get(path + "/catalog-metadata", params=params).json()["description"]
                == "Original"
            )
            saved = c.patch(path, params=params, json={"description": "Caption"})
            assert saved.status_code == 200, saved.text
            assert saved.json()["description"] == worker_asset["caption"] == "Caption"
            assert (
                c.get(path + "/catalog-metadata", params=params).json()["description"]
                == "Caption"
            )
            scores = {"scores": {str(first): 4}}
            fav = {"picture_ids": [first], "favourite": True}
            assert c.post("native/pictures/apply-scores", json=scores).json()[
                "updated_ids"
            ] == [first]
            assert c.post("native/pictures/favourite", json=fav).json()[
                "updated_ids"
            ] == [first]
            scores["scores"][str(second)] = 1
            fav["picture_ids"].append(second)
            assert (
                c.post("native/pictures/apply-scores", json=scores).status_code == 403
            )
            assert c.post("native/pictures/favourite", json=fav).status_code == 403
            stored = db.run_immediate_read_task(
                lambda s: (
                    s.connection()
                    .exec_driver_sql(
                        "SELECT score,favourite FROM picture WHERE id IN (?,?) ORDER BY id",
                        (first, second),
                    )
                    .all()
                )
            )
            assert stored == [(4, 1), (None, 0)]
            metadata = c.get(path + "/catalog-metadata", params=params).json()
            assert metadata["score"] == 4
            assert metadata["favourite"]
            assert (
                c.delete(f"native/pictures/{second}", params=params).status_code == 403
            )
            assert c.delete(path, params=params).json() == {
                "assetId": "first",
                "state": "deleted",
            }
            scope.editable_library_ids.clear()
            assert c.delete(path, params=params).status_code == 403
            assert not c.get(path + "/catalog-metadata", params=params).json()[
                "catalogEditable"
            ]
            assert c.patch(path, json={"description": "Other"}).status_code == 403
            assert worker_asset["caption"] == "Caption"
            scope.assets.clear()
            assert c.get(path + "/catalog-metadata", params=params).status_code == 404
    finally:
        db.close()


def test_catalog_import_stream_and_status_use_the_selected_library(monkeypatch):
    library = "01234567-89ab-4cde-8f01-23456789abcd"
    asset = "fedcba98-7654-4321-8abc-def123456789"
    scope = SimpleNamespace(
        iss="I", sub="S", sid="session", editable_library_ids={library}, assets=[]
    )
    actor = SimpleNamespace(
        iss=scope.iss, sub=scope.sub, sid=scope.sid, token="manager-jwt"
    )
    identity = SimpleNamespace(
        authorize=lambda request=None: scope,
        user=lambda request: actor,
        check_session=lambda request, user: user,
        settings=SimpleNamespace(worker="https://worker.test"),
    )
    events = []
    import httpx

    async def handle(request):
        assert request.headers["Authorization"] == "Bearer manager-jwt"
        assert request.url.path == f"/v1/libraries/{library}/catalog-imports"
        assert dict(request.url.params) == {"title": "sample.jpg", "attemptRef": "job"}
        assert request.headers["Idempotency-Key"] == "photo-1"
        assert await request.aread() == b"JPEG fixture bytes"
        events.append("upload")
        return httpx.Response(202, json={"assetId": asset, "state": "queued"})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    monkeypatch.setattr(
        "pixlstash.corvus.native_material.httpx.AsyncClient", lambda **kwargs: client
    )

    def status(method, url, *, headers, params, scoped_resource):
        assert (method, url) == (
            "GET",
            f"https://worker.test/v1/libraries/{library}/catalog-imports/{asset}",
        )
        assert headers == {"Authorization": "Bearer manager-jwt"} and params == {
            "attemptRef": "job"
        }
        return {"assetId": asset, "state": "published", "pictureId": 12}

    monkeypatch.setattr("pixlstash.corvus.native_material.remote", status)
    app = FastAPI()
    app.include_router(
        make_native_material_router(None, identity), prefix="/api/v1/native"
    )
    with TestClient(app) as c:
        params = {"workspaceLibraryId": library, "attemptRef": "job"}
        target = "/api/v1/native/pictures/import"
        headers = {"Content-Type": "image/jpeg", "Idempotency-Key": "photo-1"}

        def post():
            return c.post(
                target,
                params={**params, "title": "sample.jpg"},
                headers=headers,
                content=b"JPEG fixture bytes",
            )

        accepted = post()
        assert accepted.status_code == 202, accepted.text
        assert accepted.json() == {"assetId": asset, "state": "queued"}
        hidden = c.get(f"{target}/{asset}", params=params).json()
        assert hidden == {"assetId": asset, "state": "published", "visible": False}

        def freshly_published(request):
            assert request.query_params["workspaceLibraryId"] == library
            assert request.query_params["filters"] == '{"Test":{"kind":["photo"]}}'
            return SimpleNamespace(
                **{**vars(scope), "assets": [(asset, library, 12, 1)]}
            )

        identity.authorize = freshly_published
        raced = c.get(
            f"{target}/{asset}",
            params={**params, "filters": '{"Test":{"kind":["photo"]}}'},
        ).json()
        assert raced["pictureId"] == 12 and raced["visible"] is True
        scope.assets = [(asset, library, 12, 1)]
        visible = c.get(f"{target}/{asset}", params=params).json()
        assert visible["pictureId"] == 12 and visible["visible"] is True
        headers["Content-Type"] = "image/webp"
        assert post().status_code == 415
        scope.editable_library_ids.clear()
        assert post().status_code == 403
        assert c.get(f"{target}/{asset}", params=params).status_code == 403
        assert events == ["upload"]
