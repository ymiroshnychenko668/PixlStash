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
            scope.editable_library_ids.clear()
            assert not c.get(path + "/catalog-metadata", params=params).json()[
                "catalogEditable"
            ]
            assert c.patch(path, json={"description": "Other"}).status_code == 403
            assert worker_asset["caption"] == "Caption"
            scope.assets.clear()
            assert c.get(path + "/catalog-metadata", params=params).status_code == 404
    finally:
        db.close()
