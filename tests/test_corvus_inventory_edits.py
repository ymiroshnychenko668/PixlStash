"""Curating visible native cards across operator, viewer and library contexts."""

from tests.test_corvus_gallery import (
    native_inventory,
    provision,
    publish,
    seed_native_inventory,
)


def test_operator_updates_only_scoped_cards_and_model_metadata(tmp_path):
    from types import SimpleNamespace

    access = SimpleNamespace(
        iss="issuer",
        sub="editor",
        sid="s",
        assets=[],
        library_ids=["red", "other"],
        editable_library_ids=frozenset(["red"]),
    )
    with native_inventory(tmp_path, access, None) as (client, hub, vault):
        red, other = (provision(client, key) for key in access.library_ids)
        visible, foreign = (
            publish(client, "red", "frame", red),
            publish(client, "other", "hidden", other),
        )
        first, second = seed_native_inventory(hub, vault, red, other, visible, foreign)
        access.assets = [("frame", "red", visible, 1), ("hidden", "other", foreign, 1)]
        path = "native/workflows/" + first

        def patch(fields):
            return client.patch("native/models", json=fields)

        assert (
            client.patch(path, json={"name": "Cutting", "notes": "Calibrated"}).json()[
                "card"
            ]["name"]
            == "Cutting"
        )
        assert client.patch(path, json={"hidden": True}).json()["hidden"]
        assert first not in {
            card["id"] for card in client.get("native/workflows").json()["cards"]
        }
        assert first in {
            card["id"]
            for card in client.get("native/workflows?include_hidden=true").json()[
                "cards"
            ]
        }
        assert client.patch(path, json={"hidden": False}).is_success
        assert (
            client.patch(
                "native/workflows/" + second, json={"name": "Other"}
            ).status_code
            == 403
        )
        assert patch({"ids": [11, 12], "base_model": "Wrong"}).status_code == 403
        assert patch(
            {
                "ids": [11],
                "display_name": "Lens",
                "base_model": "SDXL",
                "trigger_words": ["QA", "QA"],
            }
        ).is_success
        assert patch({"ids": [11], "file_kind": "checkpoint"}).is_success

        access.editable_library_ids = frozenset()
        access.sub = "operator"  # A viewer may have an operator-looking login.
        assert client.patch(path, json={"name": "Denied"}).status_code == 403
        assert patch({"ids": [11], "display_name": "Denied"}).status_code == 403
        restored = client.get(path).json()
        assert (
            restored["card"]["name"],
            restored["card"]["catalogEditable"],
            restored["notes"],
        ) == ("Cutting", False, "Calibrated")
        row = next(
            row
            for row in client.get("native/checkpoints").json()["checkpoints"]
            if row["id"] == 11
        )
        assert (
            row["display_name"],
            row["base_model"],
            row["trigger_words"],
            row["catalogEditable"],
        ) == ("Lens", "SDXL", ["QA"], False)

        # Reusing the visible id in a stale grant from another library cannot
        # turn a viewer of the source workflow into an editor.
        access.editable_library_ids = frozenset(["other"])
        access.assets.append(("obsolete", "other", visible, 4))
        assert client.patch(path, json={"name": "Wrong library"}).status_code == 403
        access.assets = [("hidden", "other", foreign, 1)]
        assert client.patch(path, json={"name": "Gone"}).status_code == 404
        assert patch({"ids": [11], "display_name": "Gone"}).status_code == 404


def test_hide_and_personal_favourites_follow_the_scoped_inventory(tmp_path):
    from types import SimpleNamespace

    access = SimpleNamespace(
        iss="issuer",
        sub="editor",
        sid="session",
        assets=[],
        library_ids=["red", "other"],
        editable_library_ids=frozenset(["red"]),
    )
    with native_inventory(tmp_path, access, None) as (client, hub, vault):
        red, other = (provision(client, key) for key in access.library_ids)
        visible, hidden = (
            publish(client, "red", "frame", red),
            publish(client, "other", "hidden", other),
        )
        key, foreign_workflow = seed_native_inventory(
            hub, vault, red, other, visible, hidden
        )
        access.assets = [("frame", "red", visible, 1), ("hidden", "other", hidden, 1)]

        def hide(ids, hidden):
            return client.put(
                "native/models/hidden", json={"ids": ids, "hidden": hidden}
            )

        def mark(kind, keys, yes):
            return client.put(
                "native/favourites", json={"kind": kind, "keys": keys, "favourite": yes}
            )

        digest = "d" * 64
        assert hide([10, 11], True).json() == {"hidden_models": [10, 11]}
        assert hide([11, 12], False).status_code == 403
        assert hide([10], False).json() == {"hidden_models": [11]}
        assert mark("model", [digest], True).json()["model"] == [digest]
        assert mark("workflow", [key], True).json()["workflow"] == [key]
        assert mark("workflow", [key, foreign_workflow], False).status_code == 403
        assert mark("model", [digest, "e" * 64], False).status_code == 403
        assert mark("workflow", ["no-such-document"], True).status_code == 404
        access.editable_library_ids = frozenset()
        assert hide([11], False).status_code == 403
        assert mark("workflow", [key], False).status_code == 403
        access.sub = "viewer"
        assert client.get("native/favourites").json() == {
            "model": [],
            "workflow": [],
            "set": [],
        }
        assert any(
            m["id"] == 11 and m["hidden"]
            for m in client.get("native/adapters").json()["adapters"]
        )
        access.sub = "editor"
        access.assets = []
        assert client.get("native/favourites").json() == {
            "model": [],
            "workflow": [],
            "set": [],
        }
        access.assets = [("frame", "red", visible, 1)]
        access.editable_library_ids = frozenset(["red"])
        assert mark("model", [digest], False).json()["model"] == []
        assert mark("workflow", [key], False).json()["workflow"] == []
        assert hide([11], False).json() == {"hidden_models": []}
