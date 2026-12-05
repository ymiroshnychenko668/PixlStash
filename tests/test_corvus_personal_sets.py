from types import SimpleNamespace

from tests.test_corvus_publication import catalog, provision


def test_personal_set_appearance_persists_through_name_only_edit(tmp_path):
    access = SimpleNamespace(
        iss="issuer", sub="owner", sid="session", assets=[], library_ids=["A"]
    )
    fields = {
        "description": "Print samples",
        "set_icon": "mdi-camera",
        "set_color": "#039be5",
    }
    with catalog(tmp_path, lambda: access) as client:
        device = provision(client, "A")
        payload = {"libraryId": "A", "name": "Samples"}
        created = client.post("native/picture_sets", json={**payload, **fields})
        assert created.status_code == 200
        path = "native/picture_sets/" + created.json()["picture_set"]["id"]
        assert (
            client.patch(path, json={**payload, "name": "Renamed"}).status_code == 200
        )
        info = client.get(path, params={"info": True}).json()
        assert info["name"] == "Renamed"
        assert {key: info[key] for key in fields} == fields

        access.sub = "other"
        assert client.get(path, params={"info": True}).status_code == 404
        assert client.patch(path, json={**payload, **fields}).status_code == 404
        assert (
            client.patch(f"native/picture_sets/{device}", json=payload).status_code
            == 403
        )
