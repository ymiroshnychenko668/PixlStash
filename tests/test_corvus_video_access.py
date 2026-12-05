import hashlib
from io import BytesIO
import json
import sqlite3
from types import SimpleNamespace
from uuid import uuid4

from fastapi.testclient import TestClient
from PIL import Image
import pytest
import requests

from pixlstash.corvus import identity
from tests.test_corvus_gallery import publish
from tests.test_corvus_identity import device as device
from tests.test_corvus_publication import member, provision, result, update
from tests.test_corvus_video_publication import poster, reference, upload


CONTENT = b"synthetic bytes of a published recording"
SHA = hashlib.sha256(CONTENT).hexdigest()
ATTEMPT = "print-28"
FILTERS = '{"plm":{"project":["demo"]}}'


@pytest.fixture
def recording(device, monkeypatch):
    client, provider, sign, _ = device
    library, asset, frame = (str(uuid4()) for _ in range(3))
    video = reference() | {"sizeBytes": len(CONTENT), "sha256": SHA}
    with TestClient(
        client.app,
        base_url=provider.settings.origin + "/api/v1/",
        headers={"Authorization": "Bearer publisher"},
    ) as publisher:
        collection = provision(publisher, library)
        task = upload(publisher, library, asset, poster(), json.dumps(video)).json()[
            "task_id"
        ]
        picture = result(publisher, library, task)
        member(publisher, library, collection, picture).raise_for_status()
        update(publisher, asset, library, 1).raise_for_status()
        photo = publish(publisher, library, frame, collection)

    viewer = sign(sub="viewer", sid="viewer-session")
    editor = sign(scope="media:view media:manage")
    other = sign(sub="other", sid="other-session")
    state = SimpleNamespace(
        client=client,
        provider=provider,
        viewer=viewer,
        editor=editor,
        other=other,
        library=library,
        asset=asset,
        frame=frame,
        picture=picture,
        photo=photo,
        granted=True,
        workflow="worker:source-video",
        descriptions=[],
    )
    base = provider.settings.worker

    def decision(method, url, *, headers, params=None, **kwargs):
        assert method == "GET"
        token = headers["Authorization"].removeprefix("Bearer ")
        assert token in (viewer, editor, other)
        if url == base + "/v1/access/catalog":
            permitted = state.granted and token != other
            assets = [
                dict(
                    assetId=key,
                    libraryId=library,
                    vaultUuid="vault",
                    pictureId=id_,
                    version=1,
                )
                for key, id_ in ((asset, picture), (frame, photo))
            ]
            return {
                "libraries": [{"libraryId": library}] if permitted else [],
                "assets": assets if permitted else [],
            }
        if url == base + f"/v1/libraries/{library}/assets":
            assert kwargs["scoped_resource"]
            visible = (
                params.get("attemptRef", ATTEMPT) == ATTEMPT
                and params.get("filters", FILTERS) == FILTERS
            )
            items = [{"id": asset}, {"id": frame}] if visible else []
            return {"items": items, "offset": 0, "total": len(items)}
        assert url == base + "/v1/workspace"
        assert token == editor and params["libraryId"] == library
        assert params["section"] == "comfyui" and params["assetId"] in (asset, frame)
        state.descriptions.append(params)
        return {
            "sections": [
                {"id": "comfyui", "editorWorkflow": {"workflowId": state.workflow}}
            ]
        }

    monkeypatch.setattr(identity, "remote", decision)
    return state


class ResponseBody(BytesIO):
    """Count reads even after the proxy has closed the upstream body."""

    reads = 0

    def read(self, *args):
        self.reads += 1
        return super().read(*args)

    def release_conn(self):
        self.close()


def serve(monkeypatch, recording):
    upstream = SimpleNamespace(
        status=200,
        data=CONTENT,
        overrides={},
        calls=[],
        bodies=[],
    )

    def request(method, url, *, headers, params, stream, timeout, allow_redirects):
        expected = f"{recording.provider.settings.worker}/v1/libraries/{recording.library}/assets/{recording.asset}/content"
        assert url == expected and allow_redirects is False and stream
        assert timeout
        upstream.calls.append((method, headers, params))
        response = requests.Response()
        response.status_code = upstream.status
        response.headers.update(
            {
                "Content-Type": "video/mp4",
                "Content-Length": str(len(upstream.data)),
                "X-Corvus-Media-Sha256": SHA,
                **upstream.overrides,
            }
        )
        response.raw = ResponseBody(upstream.data)
        upstream.bodies.append(response.raw)
        return response

    monkeypatch.setattr(requests, "request", request)
    return upstream


def test_video_reads_and_ranges_use_only_the_callers_scoped_bearer(
    recording, monkeypatch
):
    r = recording
    upstream = serve(monkeypatch, r)
    user = r.provider.access(r.viewer)
    r.provider.sessions["viewer-handle"] = (user.expires, user)
    cookie = {"Cookie": f"{identity.COOKIE}=viewer-handle; irrelevant=not-for-worker"}
    context = {
        "workspaceLibraryId": r.library,
        "attemptRef": ATTEMPT,
        "filters": FILTERS,
    }
    source = f"/api/v1/native/pictures/{r.picture}.mp4"
    legacy = f"/api/v1/pictures/{r.picture}/original"
    worker_context = {"attemptRef": ATTEMPT, "filters": FILTERS}
    worker_headers = {
        "Authorization": "Bearer " + r.viewer,
        "Accept-Encoding": "identity",
    }

    for thumb in (
        f"/api/v1/native/pictures/thumbnails/{r.picture}.webp",
        f"/api/v1/pictures/{r.picture}/thumbnail",
    ):
        response = r.client.get(thumb, headers=cookie, params=context)
        assert (
            response.status_code == 200
            and response.headers["Content-Type"] == "image/webp"
        )
        with Image.open(BytesIO(response.content)) as image:
            assert (
                image.format == "WEBP"
                and image.mode == "RGB"
                and image.size == (48, 32)
            )
    assert not upstream.calls
    for path in (source, legacy):
        for method in ("GET", "HEAD"):
            response = r.client.request(method, path, headers=cookie, params=context)
            assert response.status_code == 200
            assert response.content == (CONTENT if method == "GET" else b"")
            assert response.headers["Content-Type"] == "video/mp4"
            assert response.headers["Content-Length"] == str(len(CONTENT))
            assert response.headers["Accept-Ranges"] == "bytes"
            assert response.headers["Cache-Control"] == "private, no-store"
            assert upstream.calls[-1] == (method, worker_headers, worker_context)
            assert upstream.bodies[-1].closed
            if method == "HEAD":
                assert not upstream.bodies[-1].reads

    upstream.status, upstream.data = 206, CONTENT[3:9]
    part = f"bytes 3-8/{len(CONTENT)}"
    upstream.overrides = {"Content-Range": part}
    for path in (source, legacy):
        response = r.client.get(
            path, headers=cookie | {"Range": "bytes=3-8"}, params=context
        )
        assert response.status_code == 206 and response.content == CONTENT[3:9]
        assert (
            response.headers["Content-Range"] == part
            and response.headers["Content-Length"] == "6"
        )
        assert upstream.calls[-1] == (
            "GET",
            worker_headers | {"Range": "bytes=3-8"},
            worker_context,
        )

    upstream.status, upstream.data = 416, b""
    unsatisfied = r.client.get(
        source, headers=cookie | {"Range": "bytes=10000-"}, params=context
    )
    assert unsatisfied.status_code == 416 and unsatisfied.content == b""
    assert unsatisfied.headers["Content-Range"] == f"bytes */{len(CONTENT)}"
    assert upstream.bodies[-1].closed and not upstream.bodies[-1].reads


def test_changed_or_redirected_video_source_never_delivers_bytes(
    recording, monkeypatch
):
    r = recording
    upstream = serve(monkeypatch, r)
    source = f"/api/v1/native/pictures/{r.picture}.mp4"
    viewer = {"Authorization": "Bearer " + r.viewer}
    for status, overrides, expected in (
        (200, {"Content-Type": "image/png"}, 503),
        (200, {"X-Corvus-Media-Sha256": "f" * 64}, 503),
        (200, {"Content-Length": "100000"}, 503),
        (206, {"Content-Range": "bytes 0-5/7"}, 503),
        (307, {"Location": "https://other.example/video"}, 503),
        (403, {}, 404),
    ):
        upstream.status, upstream.overrides = status, overrides
        response = r.client.get(source, headers=viewer)
        assert response.status_code == expected and CONTENT not in response.content
        assert "location" not in response.headers
        assert upstream.bodies[-1].closed and not upstream.bodies[-1].reads

    # Logout can complete between the catalog decision and the first video byte.
    fetch = requests.request

    def end_session_after_fetch(*args, **kwargs):
        response = fetch(*args, **kwargs)
        r.provider.end_session("viewer-session")
        return response

    upstream.status, upstream.overrides = 200, {}
    monkeypatch.setattr(requests, "request", end_session_after_fetch)
    response = r.client.get(source, headers=viewer)
    assert response.status_code == 401 and CONTENT not in response.content
    assert upstream.bodies[-1].closed and not upstream.bodies[-1].reads


def test_scoped_video_denials_precede_source_and_metadata(
    recording, monkeypatch, tmp_path
):
    r = recording
    upstream = serve(monkeypatch, r)
    source = f"/api/v1/native/pictures/{r.picture}.mp4"
    card = f"/api/v1/native/pictures/{r.picture}/metadata"
    editor = f"/api/v1/corvus/pictures/{r.picture}/editor"
    viewer = {"Authorization": "Bearer " + r.viewer}
    other = {"Authorization": "Bearer " + r.other}
    with sqlite3.connect(tmp_path / "vault.db") as conn:
        conn.execute("UPDATE picture SET score=4, favourite=1 WHERE id=?", (r.picture,))
    metadata = r.client.get(card, headers=viewer).json()
    assert (
        metadata["format"] == "mp4"
        and metadata["favourite"] is True
        and metadata["score"] == 4
    )
    for path in (
        source,
        f"/api/v1/pictures/{r.picture}/original",
        card,
        editor,
        f"/api/v1/pictures/{r.picture}/thumbnail",
    ):
        for credential, context in (
            (other, {}),
            (viewer, {"workspaceLibraryId": str(uuid4())}),
            (viewer, {"workspaceLibraryId": r.library, "attemptRef": "other-print"}),
            (
                viewer,
                {
                    "workspaceLibraryId": r.library,
                    "filters": '{"plm":{"project":["other"]}}',
                },
            ),
        ):
            assert (
                r.client.get(path, headers=credential, params=context).status_code
                == 404
            )
        assert r.client.get(path).status_code == 401
    assert (
        r.client.get(source.replace(".mp4", ".png"), headers=viewer).status_code == 404
    )
    r.granted = False
    for path in (source, card, editor):
        assert r.client.get(path, headers=viewer).status_code == 404
    assert not upstream.calls


def test_only_video_workflow_enables_a_video_editor(recording, monkeypatch):
    r = recording
    upstream = serve(monkeypatch, r)
    editor = {"Authorization": "Bearer " + r.editor}
    viewer = {"Authorization": "Bearer " + r.viewer}
    video = f"/api/v1/corvus/pictures/{r.picture}/editor"
    photo = f"/api/v1/corvus/pictures/{r.photo}/editor"
    expected = {"libraryId": r.library, "assetId": r.asset, "format": "MP4"}
    assert r.client.get(video, headers=viewer).json() == expected | {"available": False}
    assert r.client.get(
        video, headers=editor, params={"readonly": "1"}
    ).json() == expected | {"available": False}
    assert not r.descriptions
    assert r.client.get(video, headers=editor).json() == expected | {"available": True}
    r.workflow = "worker:source-frame"
    assert r.client.get(video, headers=editor).json() == expected | {"available": False}
    assert r.client.get(photo, headers=editor).json() == {
        "libraryId": r.library,
        "assetId": r.frame,
        "available": True,
    }
    assert [item["assetId"] for item in r.descriptions] == [r.asset, r.asset, r.frame]
    assert not upstream.calls
