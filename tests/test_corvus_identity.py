from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
import base64
import hashlib
import sqlite3
import time

from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import HTTPException
from fastapi.testclient import TestClient
import jwt
import pytest

from pixlstash.corvus import identity as auth
from pixlstash.corvus.app import create_app
from pixlstash.database import VaultDatabase


@pytest.fixture
def device(tmp_path, monkeypatch):
    settings = auth.Settings(
        "https://id.example/realms/media",
        "pixlstash",
        "test-client-secret",
        "media",
        frozenset({"pixlstash", "host"}),
        "https://worker.example",
        "https://catalog.example",
        ("https://host.example",),
        "vault",
        "publisher",
        "https://host.example",
    )
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    store = tmp_path / "logout.db"
    oidc = auth.IdentityProvider(settings, store)
    monkeypatch.setattr(
        oidc.keys,
        "get_signing_key_from_jwt",
        lambda _: SimpleNamespace(key=key.public_key()),
    )

    def signed(**claims):
        now = int(time.time())
        payload = dict(
            iss=settings.issuer,
            sub="operator",
            sid="session",
            aud="media",
            azp="host",
            scope="media:view",
            typ="Bearer",
            iat=now,
            exp=now + 300,
        )
        return jwt.encode(
            {**payload, **claims}, key, algorithm="RS256", headers={"kid": "current"}
        )

    db = VaultDatabase(str(tmp_path / "vault.db"))
    vault = SimpleNamespace(db=db, image_root=tmp_path, library_uuid="vault")
    try:
        frontend = tmp_path / "frontend"
        frontend.mkdir()
        (frontend / "corvus.html").write_text("<main>Gallery</main>")
        app = create_app(vault, oidc, tmp_path, frontend)
        with TestClient(
            app, base_url=settings.origin, follow_redirects=False
        ) as client:
            yield client, oidc, signed, store
    finally:
        db.close()


def test_vault_boundary_and_worker_decision(device, monkeypatch):
    client, oidc, signed, _ = device
    token = signed()
    viewer = {"Authorization": "Bearer " + token}
    for path in (
        "check-session",
        "libraries",
        "login",
        "tokens",
        "pictures/1/download",
        "export",
        "mcp",
    ):
        assert client.get("/api/v1/" + path).status_code in (404, 405)
    assert client.get("/api/v1/pictures").status_code == 401
    assert (
        client.get("/api/v1/pictures", headers={"X-Corvus-Sub": "operator"}).status_code
        == 401
    )
    assert (
        client.get(
            "/api/v1/pictures", headers={"Authorization": "Bearer publisher"}
        ).status_code
        == 401
    )
    assert (
        client.post(
            "/api/v1/pictures/import", headers=viewer, data=b"ignored"
        ).status_code
        == 401
    )
    assert (
        client.post(
            "/api/v1/picture_sets",
            headers={**viewer, "X-Corvus-Library-Id": "one"},
            json={"name": "other"},
        ).status_code
        == 401
    )
    assert (
        client.put(
            "/api/v1/pictures/1/tags",
            headers={**viewer, "Origin": "https://other.example", "X-Corvus-CSRF": "1"},
            json={"tags": []},
        ).status_code
        == 403
    )
    service = {"Authorization": "Bearer publisher", "X-Corvus-Library-Id": "one"}
    one = client.post(
        "/api/v1/picture_sets", headers=service, json={"name": "Camera"}
    ).json()["picture_set"]["id"]
    client.post(
        "/api/v1/picture_sets",
        headers={**service, "X-Corvus-Library-Id": "two"},
        json={"name": "Camera"},
    ).raise_for_status()

    def decision(method, url, headers):
        assert (method, url, headers) == (
            "GET",
            oidc.settings.worker + "/v1/access/catalog",
            viewer,
        )
        return {"libraries": [{"libraryId": "one"}], "assets": []}

    monkeypatch.setattr(auth, "remote", decision)
    assert [
        r["id"] for r in client.get("/api/v1/picture_sets", headers=viewer).json()
    ] == [one]
    assert client.get("set/200", headers=viewer).status_code == 404
    assert client.get("/api/v1/pictures", headers=viewer).json()["total"] == 0
    for claim in (
        {"sid": ""},
        {"scope": "openid"},
        {"aud": "other"},
        {"azp": "publisher"},
        {"iss": "https://other.example"},
        {"typ": "ID"},
        {"exp": int(time.time()) + 1600},
    ):
        assert (
            client.get(
                "/api/v1/session",
                headers={"Authorization": "Bearer " + signed(**claim)},
            ).status_code
            == 401
        )
    monkeypatch.setattr(auth, "remote", lambda *a, **kw: {"assets": []})
    assert client.get("/api/v1/pictures", headers=viewer).status_code == 503

    def unavailable(*args, **kwargs):
        raise HTTPException(503)

    monkeypatch.setattr(auth, "remote", unavailable)
    assert client.get("/api/v1/pictures/1/original", headers=viewer).status_code == 503
    assert (
        client.get("/api/v1/pinterest/status", headers=viewer).json()["enabled"]
        is False
    )


def test_restored_collection_requires_current_owner_and_workspace_library(
    device, monkeypatch, tmp_path
):
    from tests.test_corvus_gallery import publish
    from tests.test_corvus_publication import provision

    client, oidc, signed, _ = device
    lib_a = "01234567-89ab-cdef-0123-456789abcdef"
    lib_b = "01234567-89ab-cdef-0123-456789abcde0"
    with TestClient(
        client.app,
        base_url=oidc.settings.origin + "/api/v1/",
        headers={"Authorization": "Bearer publisher"},
    ) as publisher:
        set_a = provision(publisher, lib_a)
        set_b = provision(publisher, lib_b)
        photo = publish(publisher, lib_b, "sample", set_b, tags=["foreign"])

    libraries = [lib_a, lib_b]
    monkeypatch.setattr(
        auth,
        "remote",
        lambda *a, **kw: {
            "libraries": [{"libraryId": library} for library in libraries],
            "assets": [
                {
                    "assetId": "sample",
                    "libraryId": lib_b,
                    "vaultUuid": "vault",
                    "pictureId": photo,
                    "version": 1,
                }
            ],
        },
    )
    alice = {"Authorization": "Bearer " + signed(sub="alice")}
    bob = {"Authorization": "Bearer " + signed(sub="bob")}
    edit = {**alice, "Origin": oidc.settings.origin, "X-Corvus-CSRF": "1"}
    scope_a, scope_b = {"workspaceLibraryId": lib_a}, {"workspaceLibraryId": lib_b}
    # The next SQLite rowid cannot be represented exactly by a JS Number.
    with sqlite3.connect(tmp_path / "vault.db") as db:
        db.execute(
            "INSERT INTO pictureset(id,name,locked) VALUES (?, 'Padding', 0)", (2**53,)
        )
    created = client.post(
        "/api/v1/corvus/collections",
        headers=edit,
        json={"libraryId": lib_a, "name": "Private"},
        params=scope_a,
    ).json()
    personal = created["id"]
    assert personal == 9007199254740993
    assert created["setId"] == str(personal)
    doc = f"/set/{personal}"

    def read(path, actor, params):
        return client.request("GET", path, headers=actor, params=params)

    for path, query in [
        (doc, {}),
        (f"/api/v1/picture_sets/{personal}", {}),
        ("/api/v1/pictures", {"set_id": personal}),
    ]:
        assert read(path, alice, query).status_code == 200
        assert read(path, alice, {**query, **scope_a}).status_code == 200
        assert read(path, alice, {**query, **scope_b}).status_code == 404
        assert read(path, bob, {**query, **scope_a}).status_code == 404
    sets = client.get("/api/v1/picture_sets", headers=alice, params=scope_a).json()
    assert {s["id"] for s in sets} == {set_a, personal}
    assert created in sets
    set_url = f"/api/v1/picture_sets/{personal}"
    assert read(set_url, alice, scope_a).json() == created
    assert "setId" not in read(set_url, alice, {}).json()
    overflow = 2**63
    assert read(f"/set/{overflow}", alice, scope_a).status_code == 404
    assert (
        read("/api/v1/pictures", alice, {**scope_a, "set_id": overflow}).status_code
        == 404
    )
    rows = client.get("/api/v1/pictures", headers=alice, params=scope_a).json()
    assert rows["items"] == rows["tagFacets"] == [] and rows["total"] == 0
    assert (
        client.get("/api/v1/pictures", headers=alice, params=scope_b).json()["total"]
        == 1
    )
    for suffix in ("", "/original", "/thumbnail"):
        assert (
            client.get(
                f"/api/v1/pictures/{photo}{suffix}", headers=alice, params=scope_a
            ).status_code
            == 404
        )
    assert (
        client.put(
            f"/api/v1/pictures/{photo}/tags",
            json={"tags": []},
            headers=edit,
            params=scope_a,
        ).status_code
        == 404
    )
    assert (
        client.post(
            "/api/v1/corvus/collections",
            json={"libraryId": lib_b, "name": "Wrong"},
            headers=edit,
            params=scope_a,
        ).status_code
        == 404
    )
    assert (
        client.delete(
            f"/api/v1/corvus/collections/{personal}/members/{photo}",
            headers=edit,
            params=scope_b,
        ).status_code
        == 404
    )
    for invalid in (
        {"workspaceLibraryId": ""},
        {"workspaceLibraryId": "x"},
        [("workspaceLibraryId", lib_b), ("workspaceLibraryId", lib_a)],
    ):
        assert read(doc, alice, invalid).status_code == 404
    assert (
        client.get("/api/v1/session", headers=alice).json()["workspaceOrigin"]
        == oidc.settings.workspace_origin
    )
    libraries.remove(lib_a)
    assert read(doc, alice, scope_a).status_code == 404
    assert client.get("/", params=scope_a, headers=alice).status_code == 404


@pytest.mark.parametrize("credential", ["cookie", "bearer"])
@pytest.mark.parametrize("change", ["logout", "expiry"])
def test_catalog_rechecks_session_when_worker_answers(
    device, monkeypatch, credential, change
):
    client, oidc, signed, _ = device
    token = signed()
    actor = oidc.access(token)
    if credential == "cookie":
        oidc.sessions["handle"] = (actor.expires, actor)
        headers = {"Cookie": auth.COOKIE + "=handle"}
    else:
        headers = {"Authorization": "Bearer " + token}

    def decision(*args, **kwargs):
        if change == "logout":
            oidc.end_session(actor.sid)
        else:
            monkeypatch.setattr(auth.time, "time", lambda: actor.expires)
        return {"libraries": [{"libraryId": "one"}], "assets": []}

    monkeypatch.setattr(auth, "remote", decision)
    assert client.get("/api/v1/picture_sets", headers=headers).status_code == 401


@pytest.mark.parametrize(
    "return_to",
    [
        {"return_to": "/set/2"},
        {"return_to": "/set/2?workspaceLibraryId=01234567-89ab-cdef-0123-456789abcdef"},
        {
            "returnTo": "https://host.example/workspace/pixlstash?libraryId=01234567-89ab-cdef-0123-456789abcdef&attemptRef=mill-17"
        },
    ],
)
def test_pkce_login_logout_and_replay(device, monkeypatch, return_to):
    client, oidc, signed, store = device
    login = client.get("auth/login", params=return_to)
    auth_params = parse_qs(urlsplit(login.headers["Location"]).query)
    assert auth_params["code_challenge_method"] == ["S256"]
    assert (
        "HttpOnly" in login.headers["set-cookie"]
        and "Secure" in login.headers["set-cookie"]
    )
    id_token = signed(
        typ="ID", aud="pixlstash", azp="pixlstash", nonce=auth_params["nonce"][0]
    )

    def exchange(data):
        if data["grant_type"] == "authorization_code":
            challenge = (
                base64.urlsafe_b64encode(
                    hashlib.sha256(data["code_verifier"].encode()).digest()
                )
                .decode()
                .rstrip("=")
            )
            assert challenge == auth_params["code_challenge"][0]
            return {"id_token": id_token, "access_token": "initial"}
        assert data["audience"] == "media" and data["subject_token"] == "initial"
        return {"access_token": signed(azp="pixlstash")}

    monkeypatch.setattr(oidc, "token", exchange)
    args = {"code": "code", "state": auth_params["state"][0]}
    response = client.get("auth/callback", params=args)
    assert response.status_code == 303 and response.headers["Location"] == next(
        iter(return_to.values())
    )
    assert client.get("auth/callback", params=args).status_code == 401
    assert client.get("/api/v1/session").json()["sub"] == "operator"
    assert client.post("auth/logout").status_code == 403
    assert (
        client.post(
            "auth/backchannel-logout", data={"logout_token": id_token}
        ).status_code
        == 401
    )
    logout = signed(aud="pixlstash", events={auth.LOGOUT_EVENT: {}}, jti="logout-id")
    assert (
        client.post(
            "auth/backchannel-logout", data={"logout_token": logout}
        ).status_code
        == 200
    )
    assert client.get("/api/v1/session").status_code == 401
    assert "session" in auth.IdentityProvider(oidc.settings, store).revoked
    assert (
        client.get(
            "/api/v1/session", headers={"Authorization": "Bearer " + signed()}
        ).status_code
        == 401
    )
    assert (
        client.get(
            "auth/login", params={"return_to": "https://elsewhere.example"}
        ).status_code
        == 400
    )


def test_unsigned_catalog_iframe_requests_top_level_login(device):
    client, oidc, *_ = device
    for path in (
        "/",
        "/set/24",
        "/set/24?workspaceLibraryId=01234567-89ab-cdef-0123-456789abcdef",
    ):
        page = client.request("GET", path, headers={"Sec-Fetch-Dest": "iframe"})
        assert page.status_code == 401
        assert "location" not in page.headers
        assert 'data-workspace-origin="https://host.example"' in page.text
        assert 'src="/auth/workspace.js"' in page.text
        direct = client.request("GET", path, headers={"Sec-Fetch-Dest": "document"})
        assert direct.status_code == 303
        assert parse_qs(urlsplit(direct.headers["location"]).query)["return_to"] == [
            path
        ]
    script = client.get("auth/workspace.js")
    assert script.status_code == 200
    assert "window.parent !== window" in script.text
    assert "document.documentElement.dataset.workspaceOrigin" in script.text


def test_workspace_rejects_untrusted_and_ambiguous_returns(device):
    client, *_ = device
    base = "https://host.example/workspace/pixlstash"
    uid = "01234567-89ab-cdef-0123-456789abcdef"
    for target in (
        "/",
        "https://other.example/workspace/pixlstash?libraryId=" + uid,
        "https://host.example@outside.example/workspace/pixlstash?libraryId=" + uid,
        base + "/other?libraryId=" + uid,
        base + "?attemptRef=job",
        base + "?libraryId=" + uid + "#fragment",
        base + "?libraryId=wrong",
        base + "?libraryId=" + uid + "&libraryId=" + uid,
        base + "?libraryId=" + uid + "&returnTo=elsewhere",
        base + "?libraryId=" + uid + "&attemptRef=%0a",
    ):
        assert client.get("auth/login", params={"returnTo": target}).status_code == 400
    for params in (
        [("returnTo", base + "?libraryId=" + uid), ("return_to", "/")],
        [("returnTo", base + "?libraryId=" + uid), ("returnTo", "/")],
    ):
        assert client.get("auth/login", params=params).status_code == 400


def test_catalog_updates_recheck_only_the_connected_users_decision(device, monkeypatch):
    from threading import Event
    from starlette.websockets import WebSocketDisconnect
    from pixlstash.corvus import updates

    client, oidc, signed, _ = device
    monkeypatch.setattr(updates, "CHECK_INTERVAL", 0.03)
    url = "wss://catalog.example/ws/updates"
    origin = {"Origin": oidc.settings.origin}
    actors = {}
    for subject in ["alice", "bob"]:
        token = signed(sub=subject, sid=subject)
        actor = oidc.access(token)
        actors["Bearer " + token] = subject
        oidc.sessions["cookie-" + subject] = (actor.expires, actor)

    version = 1
    bob_checked = Event()

    def decision(method, url, headers):
        subject = actors[headers["Authorization"]]
        if subject == "bob" and version == 2:
            bob_checked.set()
        return {
            "libraries": [{"libraryId": subject}],
            "assets": [
                {
                    "assetId": "picture",
                    "vaultUuid": "vault",
                    "libraryId": "alice",
                    "pictureId": 9,
                    "version": version,
                }
            ],
        }

    monkeypatch.setattr(auth, "remote", decision)
    notice = {"type": "catalog.invalidate"}

    def headers(subject):
        return {**origin, "Cookie": auth.COOKIE + "=cookie-" + subject}

    with client.websocket_connect(url, headers=headers("alice")) as alice:
        with client.websocket_connect(url, headers=headers("bob")) as bob:
            assert alice.receive_json() == bob.receive_json() == notice
            version = 2
            assert alice.receive_json() == notice
            assert bob_checked.wait(3)
            oidc.end_session("bob")
            denied = bob.receive()
            assert denied["type"] == "websocket.close" and denied["code"] == 1008
            oidc.end_session("alice")
            assert alice.receive()["code"] == 1008
    for invalid in (
        origin,
        {**headers("alice"), "Origin": "https://foreign.example"},
        {**headers("alice"), "Authorization": "Bearer " + signed()},
    ):
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect(url, headers=invalid):
                pytest.fail("Untrusted socket admitted")
