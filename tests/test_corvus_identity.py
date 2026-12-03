from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
import base64
import hashlib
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
        app = create_app(vault, oidc, tmp_path)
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
    assert client.get("/set/200", headers=viewer).status_code == 404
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


def test_pkce_login_logout_and_replay(device, monkeypatch):
    client, oidc, signed, store = device
    login = client.get("/auth/login", params={"return_to": "/set/2"})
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
    response = client.get("/auth/callback", params=args)
    assert response.status_code == 303 and response.headers["Location"] == "/set/2"
    assert client.get("/auth/callback", params=args).status_code == 401
    assert client.get("/api/v1/session").json()["sub"] == "operator"
    assert client.post("/auth/logout").status_code == 403
    assert (
        client.post(
            "/auth/backchannel-logout", data={"logout_token": id_token}
        ).status_code
        == 401
    )
    logout = signed(aud="pixlstash", events={auth.LOGOUT_EVENT: {}}, jti="logout-id")
    assert (
        client.post(
            "/auth/backchannel-logout", data={"logout_token": logout}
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
            "/auth/login", params={"return_to": "https://elsewhere.example"}
        ).status_code
        == 400
    )
