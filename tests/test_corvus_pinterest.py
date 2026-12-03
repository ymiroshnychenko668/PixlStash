"""Pinterest OAuth, pages and revocation through the personal source's HTTP routes."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from cryptography.fernet import Fernet
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

from pixlstash.corvus.pinterest import PinterestSettings, create_pinterest_router

ROOT = "/api/v1/pinterest"
ALICE = {"x-user": "alice"}
BOB = {"x-user": "bob"}


class Provider:
    def __init__(self):
        self.revoked = []
        self.calls = []
        self.before = lambda req: None

    def __call__(self, req):
        self.calls.append(req)
        response = self.before(req)
        if response is not None:
            return response
        assert req.url.host == "api.pinterest.com"
        if req.url.path.startswith("/v5/oauth/"):
            assert req.headers["authorization"].startswith("Basic ")
            form = parse_qs(req.content.decode())
            if req.url.path.endswith("/revoke"):
                self.revoked.append(form["token"][0])
                return httpx.Response(200, json=None)
            owner = (
                form["code"][0]
                if "code" in form
                else form["refresh_token"][0].split(":")[0]
            )
            generation = form["grant_type"][0]
            return httpx.Response(
                200,
                json={
                    "scope": "boards:read,pins:read",
                    "token_type": "bearer",
                    "expires_in": 3600,
                    "access_token": owner + ":access:" + generation,
                    "refresh_token": owner + ":refresh:" + generation,
                },
            )
        owner = req.headers["authorization"].split()[1].split(":")[0]
        first = "bookmark" not in req.url.params
        if req.url.path == "/v5/boards":
            assert req.url.params["privacy"] == "PUBLIC"
            if not first:
                assert req.url.params["bookmark"] == owner + "-boards"
            data = {
                "items": [
                    {
                        "id": "123" if first else "456",
                        "name": owner + " board",
                        "privacy": "PUBLIC",
                    },
                    {"id": "321", "name": "hidden", "privacy": "SECRET"},
                ],
                "bookmark": owner + "-boards" if first else None,
            }
        elif req.url.path.endswith("/pins"):
            if not first:
                assert req.url.params["bookmark"] == owner + "-pins"
            data = {
                "items": [
                    {
                        "id": "98" if first else "99",
                        "board_id": "123",
                        "title": owner + " pin",
                        "board_owner": {"username": owner},
                        "media": {
                            "images": {
                                "150x150": {
                                    "url": "https://i.pinimg.com/150x150/thumb.jpg"
                                }
                            }
                        },
                    }
                ],
                "bookmark": owner + "-pins" if first else None,
            }
        else:
            data = {"id": req.url.path.rsplit("/", 1)[1], "privacy": "PUBLIC"}
        return httpx.Response(200, json=data)


@pytest.fixture
def harness(tmp_path):
    upstream = Provider()
    db = tmp_path / "personal.sqlite3"
    settings = PinterestSettings(
        "client",
        "secret",
        "https://pix.test" + ROOT + "/callback",
        Fernet.generate_key().decode(),
    )
    ended = set()

    def user(req: Request):
        name = req.headers["x-user"]
        sid = req.headers.get("x-sid", name + "-session")
        if sid in ended:
            raise HTTPException(401)
        return SimpleNamespace(
            iss=req.headers.get("x-issuer", "issuer"), sub=name, sid=sid
        )

    def new_client():
        app = FastAPI()
        app.include_router(
            create_pinterest_router(
                user, db, settings, httpx.MockTransport(upstream), "https://shell.test"
            )
        )
        return TestClient(app, follow_redirects=False)

    return SimpleNamespace(
        client=new_client(), reopen=new_client, upstream=upstream, db=db, ended=ended
    )


def start(client, actor, **options):
    status = client.get(ROOT + "/status", headers=actor).json()
    response = client.post(
        ROOT + "/consent",
        headers=actor,
        params={"view": status["view"], "set_id": 42, **options},
    )
    assert response.status_code == 200
    args = parse_qs(urlsplit(response.json()["authorizationUrl"]).query)
    assert args["scope"] == ["boards:read,pins:read"]
    assert args["redirect_uri"] == ["https://pix.test" + ROOT + "/callback"]
    return args["state"][0]


def connect(client, actor):
    response = client.get(
        ROOT + "/callback",
        headers=actor,
        params={"state": start(client, actor), "code": actor["x-user"]},
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/set/42?pinterest=1"
    assert response.headers["cache-control"] == "private, no-store"
    return client.get(ROOT + "/status", headers=actor).json()["view"]


def test_denied_consent_bound_to_user_session_issuer_and_consumed(harness):
    c = harness.client
    state = start(c, ALICE)
    params = {"state": state, "error": "access_denied"}
    for stranger in [
        BOB,
        {**ALICE, "x-sid": "other"},
        {**ALICE, "x-issuer": "alternate"},
    ]:
        assert (
            c.get(ROOT + "/callback", headers=stranger, params=params).status_code
            == 409
        )
    denied = c.get(ROOT + "/callback", headers=ALICE, params=params)
    assert denied.headers["location"] == "/set/42?pinterest=denied"
    assert (
        c.get(
            ROOT + "/callback", headers=ALICE, params={**params, "code": "late"}
        ).status_code
        == 400
    )
    assert not harness.upstream.calls
    assert c.get(ROOT + "/status", headers=ALICE).json()["connected"] is False


@pytest.mark.parametrize(
    "answer,marker", [({"error": "access_denied"}, "denied"), ({"code": "alice"}, "1")]
)
def test_consent_returns_to_the_bound_workspace(harness, answer, marker):
    c = harness.client
    route = "https://shell.test/workspace/pixlstash?libraryId=01234567-89ab-cdef-0123-456789abcdef&attemptRef=mill-8"
    view = c.get(ROOT + "/status", headers=ALICE).json()["view"]
    for target in (
        route.replace("shell.test", "other.test"),
        route + "&extra=1",
        route + "#pins",
    ):
        assert (
            c.post(
                ROOT + "/consent",
                headers=ALICE,
                params={"view": view, "returnTo": target},
            ).status_code
            == 400
        )
    state = start(c, ALICE, returnTo=route)
    callback = c.get(
        ROOT + "/callback",
        headers=ALICE,
        params={"state": state, **answer, "returnTo": "https://ignored.test/"},
    )
    assert callback.status_code == 303
    assert callback.headers["location"] == route + "#pinterest=" + marker
    assert c.get(ROOT + "/status", headers=ALICE).json()["connected"] is (
        "code" in answer
    )


def test_personal_pages_bound_to_account_session_board_and_consent(harness):
    c = harness.client
    alice = connect(c, ALICE)
    bob = connect(c, BOB)
    c = harness.reopen()
    boards = c.get(ROOT + "/boards", headers=ALICE, params={"view": alice}).json()
    (board,) = boards["items"]
    assert board["name"] == "alice board"
    assert boards["bookmark"] != "alice-boards"
    second = c.get(
        ROOT + "/boards",
        headers=ALICE,
        params={"view": alice, "bookmark": boards["bookmark"]},
    ).json()
    assert second["items"][0]["id"] == "456" and second["bookmark"] is None
    route = ROOT + "/boards/123/pins"
    args = {"view": alice, "ticket": board["ticket"]}
    page = c.get(route, headers=ALICE, params=args).json()
    (pin,) = page["items"]
    assert pin == {
        "id": "98",
        "title": "alice pin",
        "boardOwner": "alice",
        "url": "https://www.pinterest.com/pin/98/",
        "thumbnail": "https://i.pinimg.com/150x150/thumb.jpg",
    }
    assert (
        c.get(
            route, headers=ALICE, params={**args, "bookmark": page["bookmark"]}
        ).json()["items"][0]["id"]
        == "99"
    )
    assert c.get(route, headers=BOB, params={**args, "view": bob}).status_code == 404
    assert (
        c.get(route, headers={**ALICE, "x-sid": "fresh"}, params=args).status_code
        == 409
    )
    assert (
        c.get(ROOT + "/boards/456/pins", headers=ALICE, params=args).status_code == 404
    )
    assert (
        c.get(
            ROOT + "/boards",
            headers=BOB,
            params={"view": bob, "bookmark": boards["bookmark"]},
        ).status_code
        == 400
    )
    assert (
        c.get(
            route, headers=ALICE, params={**args, "bookmark": boards["bookmark"]}
        ).status_code
        == 400
    )
    for private in (b"alice:access", b"alice:refresh", b"alice pin", b"i.pinimg.com"):
        assert private not in harness.db.read_bytes()
    assert (
        c.delete(ROOT + "/connection", headers=BOB, params={"view": alice}).status_code
        == 409
    )
    assert c.delete(ROOT + "/connection", headers=ALICE, params={"view": alice}).json()[
        "remoteRevocationAccepted"
    ]
    assert set(harness.upstream.revoked) == {
        "alice:access:authorization_code",
        "alice:refresh:authorization_code",
    }
    assert c.get(route, headers=ALICE, params=args).status_code == 409
    assert (
        harness.reopen().get(ROOT + "/status", headers=ALICE).json()["connected"]
        is False
    )
    assert (
        c.get(ROOT + "/boards", headers=BOB, params={"view": bob}).json()["items"][0][
            "name"
        ]
        == "bob board"
    )


@pytest.mark.parametrize("status", [403, 404, "SECRET"])
def test_board_inaccessible_before_returning_pins(harness, status):
    c = harness.client
    view = connect(c, ALICE)
    ticket = c.get(ROOT + "/boards", headers=ALICE, params={"view": view}).json()[
        "items"
    ][0]["ticket"]
    harness.upstream.before = lambda req: (
        httpx.Response(200, json={"id": "123", "privacy": "SECRET"})
        if status == "SECRET"
        else httpx.Response(status)
    )
    res = c.get(
        ROOT + "/boards/123/pins",
        headers=ALICE,
        params={"view": view, "ticket": ticket},
    )
    assert res.status_code == 404
    assert not any(req.url.path.endswith("/pins") for req in harness.upstream.calls)


def test_retry_after_prevents_immediate_upstream_retry(harness):
    c = harness.client
    view = connect(c, ALICE)
    harness.upstream.before = lambda req: httpx.Response(
        429, headers={"retry-after": "90"}
    )
    previous = len(harness.upstream.calls)
    for _ in range(2):
        response = c.get(ROOT + "/boards", headers=ALICE, params={"view": view})
        assert response.status_code == 429
        assert int(response.headers["retry-after"]) in (89, 90)
    assert len(harness.upstream.calls) == previous + 1


def test_parallel_401s_rotate_once(harness):
    c = harness.client
    view = connect(c, ALICE)
    gate = Barrier(2)

    def expire(req):
        if req.headers.get("authorization") == "Bearer alice:access:authorization_code":
            gate.wait(timeout=5)
            return httpx.Response(401)

    harness.upstream.before = expire
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(
            pool.map(
                lambda _: c.get(ROOT + "/boards", headers=ALICE, params={"view": view}),
                range(2),
            )
        )
    assert [result.status_code for result in results] == [200, 200]
    assert (
        sum(
            b"grant_type=refresh_token" in req.content for req in harness.upstream.calls
        )
        == 1
    )


@pytest.mark.parametrize("late", ["page", "refresh", "callback", "logout"])
def test_disconnect_or_logout_discards_inflight_result(harness, late):
    c = harness.client
    if late == "callback":
        params = {"state": start(c, ALICE), "code": "alice"}
        view = c.get(ROOT + "/status", headers=ALICE).json()["view"]
    else:
        view = connect(c, ALICE)
    entered, release = Event(), Event()

    def hold(req):
        if late == "refresh" and req.url.path.endswith("/boards"):
            return httpx.Response(401)
        if req.url.path.endswith(("/boards", "/oauth/token")):
            entered.set()
            assert release.wait(timeout=5)

    harness.upstream.before = hold
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(
            c.get,
            ROOT + ("/callback" if late == "callback" else "/boards"),
            headers=ALICE,
            params=params if late == "callback" else {"view": view},
        )
        assert entered.wait(timeout=5)
        if late == "logout":
            harness.ended.add("alice-session")
        else:
            assert (
                c.delete(
                    ROOT + "/connection", headers=ALICE, params={"view": view}
                ).status_code
                == 200
            )
        release.set()
        response = pending.result(timeout=5)
    assert response.status_code == (401 if late == "logout" else 409)
    assert "alice board" not in response.text
    if late != "logout":
        assert not c.get(ROOT + "/status", headers=ALICE).json()["connected"]
    if late == "refresh":
        assert "alice:refresh:refresh_token" in harness.upstream.revoked
