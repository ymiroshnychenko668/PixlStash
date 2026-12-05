"""Restricted FastAPI entry point for a single MediaWorker-managed PixlStash vault."""

import argparse
from functools import partial
from html import escape
from contextlib import ExitStack, contextmanager
import os
import re
from pathlib import Path
import sqlite3
from urllib.parse import urlencode

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    Response,
)
from fastapi.staticfiles import StaticFiles

from pixlstash.corvus.editor import editor_sources
from pixlstash.corvus.gallery import make_gallery_router, read_asset, read_set
from pixlstash.corvus.identity import (
    LIBRARY_UUID,
    WORKSPACE_PAGES,
    IdentityProvider,
    Settings,
    local_gallery_return,
    workspace_return,
)
from pixlstash.corvus.native import make_native_router
from pixlstash.corvus.native_material import make_native_material_router
from pixlstash.corvus.native_workspace import make_native_workspace_router
from pixlstash.corvus.pinterest import create_pinterest_router
from pixlstash.corvus.publication import create_publication_router
from pixlstash.corvus.updates import register_updates
from pixlstash.corvus.video import worker_video


def create_app(vault, identity, state_dir, frontend=None):
    settings = identity.settings
    if settings.vault_uuid != vault.library_uuid:
        raise ValueError(
            "Configured publisher vault UUID differs from the hub registration"
        )
    frontend = frontend or Path(__file__).resolve().parents[1] / "frontend" / "dist"
    app = FastAPI(title="PixlStash device catalog", docs_url=None, redoc_url=None)
    app.include_router(identity.router())
    register_updates(app, identity)
    app.include_router(
        create_publication_router(vault, identity.publisher), prefix="/api/v1"
    )
    video_reader = partial(worker_video, identity)
    app.include_router(
        make_native_router(vault, identity.authorize, video_reader),
        prefix="/api/v1/native",
    )
    app.include_router(
        make_gallery_router(vault, identity.authorize, video_reader), prefix="/api/v1"
    )
    app.include_router(
        make_native_material_router(vault, identity), prefix="/api/v1/native"
    )
    app.include_router(
        create_pinterest_router(
            identity.user,
            state_dir / "pinterest.db",
            workspace_origin=settings.workspace_origin,
        )
    )

    @app.middleware("http")
    async def boundary(request: Request, call_next):
        path = request.url.path
        try:
            # Authenticate before FastAPI's multipart spooler receives a file.
            if (
                path.rstrip("/") == "/api/v1/pictures/import"
                or request.headers.get("X-Corvus-Library-Id") is not None
            ):
                identity.publisher(request)
            elif (
                request.method not in {"GET", "HEAD", "OPTIONS"}
                and path != "/auth/backchannel-logout"
            ):
                if (
                    request.headers.get("origin")
                    not in (settings.origin, *settings.parents)
                    or request.headers.get("x-corvus-csrf") != "1"
                ):
                    raise HTTPException(403, "Invalid request origin or CSRF header")
            response = await call_next(request)
        except HTTPException as error:
            response = JSONResponse(
                {"detail": error.detail}, status_code=error.status_code
            )
        response.headers["Cache-Control"] = "private, no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; img-src 'self' https://*.pinimg.com; style-src 'self' 'unsafe-inline'; "
            "object-src 'none'; base-uri 'none'; frame-ancestors 'self' "
            + " ".join(settings.parents)
        )
        return response

    @app.get("/auth/workspace.js")
    def workspace_script():
        return Response(
            "if (window.parent !== window) window.parent.postMessage("
            "{type:'workspace.login'}, document.documentElement.dataset.workspaceOrigin);",
            media_type="application/javascript",
        )

    def editor_workflow(request, access, set_id, *, asset_id=None):
        if request.query_params.get("readonly") == "1":
            return None
        for source in editor_sources(
            vault,
            access,
            set_id,
            asset_id=asset_id or request.query_params.get("assetId"),
        ):
            # Historical picture prompts use the image loader. The video
            # workflow belongs to the deployed editor and is described by the shell.
            if source.get("format") == "MP4":
                continue
            section = identity.editor_section(
                request, access, source["libraryId"], source["assetId"]
            )
            if section is None:
                continue
            workflow = section.get("editorWorkflow")
            if workflow is None:
                continue
            if (
                not isinstance(workflow, dict)
                or not isinstance(workflow.get("name"), str)
                or not isinstance(workflow.get("graph"), dict)
                or not workflow["graph"]
            ):
                raise HTTPException(503, "Invalid editor workflow")
            return {**source, "name": workflow["name"], "graph": workflow["graph"]}
        return None

    app.include_router(
        make_native_workspace_router(
            vault, identity.authorize, state_dir / "hub.db", editor_workflow
        ),
        prefix="/api/v1/native",
    )

    @app.get("/api/v1/corvus/pictures/{picture_id:int}/editor")
    def editor_for_picture(
        request: Request, picture_id: int, set_id: int | None = None
    ):
        access = identity.authorize(request)
        sources = editor_sources(vault, access, set_id, picture_id=picture_id)
        if not sources:
            raise HTTPException(404, "Picture not found")
        source = sources[0]
        section = (
            identity.editor_section(
                request, access, source["libraryId"], source["assetId"]
            )
            if request.query_params.get("readonly") != "1"
            else None
        )
        video = source.get("format") == "MP4"
        available = section is not None and (
            not video
            or (section.get("editorWorkflow") or {}).get("workflowId")
            == "worker:source-video"
        )
        return {
            "assetId": source["assetId"],
            "libraryId": source["libraryId"],
            "available": available,
            **({"format": "MP4"} if video else {}),
        }

    @app.get("/models")
    @app.get("/workflows")
    @app.get("/")
    @app.get("/set/{set_id:int}")
    def gallery(request: Request, set_id: int | None = None):
        query = request.query_params
        if request.url.path in WORKSPACE_PAGES:
            if query.get("readonly") == "1":
                raise HTTPException(403, "This picker is read-only")
            if "set_id" in query and (
                len(query.getlist("set_id")) != 1
                or not re.fullmatch(r"[1-9][0-9]{0,18}", query["set_id"])
            ):
                raise HTTPException(404, "Collection not found")
        parent = settings.workspace_origin
        if "parentOrigin" in query:
            if (
                query.getlist("embed") != ["1"]
                or len(query.getlist("parentOrigin")) != 1
                or query["parentOrigin"] not in settings.parents
            ):
                raise HTTPException(400, "Invalid embedding origin")
            parent = query["parentOrigin"]
        workspace_frame = False
        if "returnTo" in query:
            if len(query.getlist("returnTo")) != 1:
                raise HTTPException(400, "Ambiguous workspace return")
            workspace_return(query["returnTo"], settings.workspace_origin)
            workspace_frame = (
                parent == settings.workspace_origin
                and query.getlist("embed") == ["1"]
                and query.getlist("parentOrigin") == [settings.workspace_origin]
            )
        if (
            request.url.path in WORKSPACE_PAGES
            and query.get("embed") == "1"
            and not workspace_frame
        ):
            raise HTTPException(403, "This frame is a media picker")
        try:
            access = identity.authorize(request)
        except HTTPException as error:
            if error.status_code == 401 and not request.headers.get("Authorization"):
                if parent and request.headers.get("sec-fetch-dest") == "iframe":
                    return HTMLResponse(
                        '<!doctype html><html data-workspace-origin="'
                        + escape(parent, quote=True)
                        + '"><head><meta charset="utf-8"><title>PixlStash</title></head>'
                        '<body><script src="/auth/workspace.js"></script></body></html>',
                        status_code=401,
                    )
                fields = {
                    "workspaceLibraryId",
                    "attemptRef",
                    "assetId",
                    "readonly",
                    "embed",
                    "parentOrigin",
                    "returnTo",
                    "overlay",
                    "workflow",
                    "model",
                    "set_id",
                    "filters",
                }
                params = [(k, v) for k, v in query.multi_items() if k in fields]
                path = local_gallery_return(
                    request.url.path + ("?" + urlencode(params) if params else ""),
                    settings,
                )
                return RedirectResponse(
                    "/auth/login?" + urlencode({"return_to": path}), 303
                )
            raise
        profile = '<meta name="pixlstash-profile" content="corvus">'
        if workspace_frame:
            profile += '<meta name="pixlstash-workspace-frame" content="1">'
        if query.get("embed") == "1" and parent:
            profile += (
                '<meta name="pixlstash-parent-origin" content="'
                + escape(parent, quote=True)
                + '">'
            )
        if "assetId" in query:
            if len(query.getlist("assetId")) != 1 or not re.fullmatch(
                LIBRARY_UUID, query["assetId"]
            ):
                raise HTTPException(404, "Asset not found")
            card = read_asset(vault, access, query["assetId"], set_id)
            profile += f'<meta name="pixlstash-picture-id" content="{int(card["id"])}">'
        elif set_id is not None:
            read_set(vault, access, set_id)
        html = frontend / "index.html"
        if not html.is_file():
            raise HTTPException(503, "Build the PixlStash frontend")
        return HTMLResponse(
            html.read_text(encoding="utf-8").replace("<head>", "<head>" + profile, 1)
        )

    # Public assets compiled with the official UI. The vault is never a static mount.
    @app.get("/{name}")
    def public_asset(name: str):
        if (
            name
            not in {
                "favicon.ico",
                "Logo.png",
                "Empty.png",
                "EmptyTrash.png",
                "Watermark.png",
            }
            or not (frontend / name).is_file()
        ):
            raise HTTPException(404)
        return FileResponse(frontend / name)

    if (frontend / "assets").is_dir():
        app.mount("/assets", StaticFiles(directory=frontend / "assets"))
    return app


@contextmanager
def registered_device_vault(state_dir, root, expected_uuid=None):
    from pixlstash.hub.bootstrap import bootstrap_hub, registered_vault_path

    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    if state_dir == root or state_dir.is_relative_to(root):
        raise ValueError("Keep server state outside the vault")
    with ExitStack() as stack:
        # Hold a separate SQLite writer lock for the lifespan of the process.
        # The vault DB itself remains available to the gallery and publisher.
        writer = sqlite3.connect(root / ".corvus-writer.lock", timeout=0)
        stack.callback(writer.close)
        writer.execute("BEGIN EXCLUSIVE")
        hub = bootstrap_hub(str(root), str(state_dir / "hub.db"))
        stack.callback(hub.hub.close)
        stack.callback(hub.engine.close)
        if Path(hub.library.path).resolve() != root or (
            expected_uuid is not None and hub.library.uuid != expected_uuid
        ):
            raise ValueError(
                "The active hub registration does not match the configured device vault"
            )
        yield registered_vault_path(hub.hub, hub.library, hub)


@contextmanager
def open_device_vault(state_dir, root, expected_uuid=None):
    from pixlstash.vault import Vault

    with registered_device_vault(state_dir, root, expected_uuid) as registration:
        (root / ".corvus-device-vault").touch(mode=0o600, exist_ok=True)
        vault = Vault(
            registration,
            disable_background_workers=True,
            daily_snapshots_enabled=False,
            force_cpu=True,
            corvus_catalog=True,
        )
        try:
            yield vault
        finally:
            vault.close()


def main():
    import uvicorn

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", required=True, type=Path)
    parser.add_argument("--vault", required=True, type=Path)
    parser.add_argument(
        "--initialize",
        action="store_true",
        help="Register the dedicated vault, print its UUID and exit",
    )
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=9537)
    args = parser.parse_args()
    os.umask(0o077)
    settings = None if args.initialize else Settings.from_env()
    state_dir, root = args.state_dir.resolve(), args.vault.resolve()
    if (
        args.initialize
        and root.exists()
        and any(path.name != ".corvus-writer.lock" for path in root.iterdir())
        and not (root / ".corvus-device-vault").exists()
    ):
        parser.error("Initialize an empty dedicated vault")
    if not args.initialize and not (root / ".corvus-device-vault").is_file():
        parser.error("Initialize the dedicated vault first")
    with open_device_vault(
        state_dir, root, settings.vault_uuid if settings else None
    ) as vault:
        if args.initialize:
            print(vault.library_uuid)
            return
        app = create_app(
            vault, IdentityProvider(settings, state_dir / "logout.db"), state_dir
        )
        # OAuth callbacks contain one-time credentials in the query string.
        uvicorn.run(app, host=args.host, port=args.port, access_log=False)


if __name__ == "__main__":
    main()
