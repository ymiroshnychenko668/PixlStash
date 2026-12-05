"""Notify a catalog browser when its own Worker authorization snapshot changes."""

import asyncio
from collections import Counter

from fastapi import HTTPException, WebSocket, WebSocketDisconnect
from starlette.concurrency import run_in_threadpool

from pixlstash.corvus.identity import COOKIE

CHECK_INTERVAL = 5


def register_updates(app, identity):
    connections = Counter()

    @app.websocket("/ws/updates")
    async def updates(socket: WebSocket):
        if (
            socket.headers.get("origin") != identity.settings.origin
            or not socket.cookies.get(COOKIE)
            or "authorization" in socket.headers
        ):
            await socket.close(code=1008)
            return
        try:
            actor = identity.user(socket)
        except HTTPException:
            await socket.close(code=1008)
            return
        key = (actor.iss, actor.sub, actor.sid)
        if connections[key] >= 4 or connections.total() >= 128:
            await socket.close(code=1013)
            return
        connections[key] += 1
        try:
            previous = None
            while True:
                scope = await run_in_threadpool(identity.authorize, socket)
                snapshot = (
                    scope.library_ids,
                    scope.editable_library_ids,
                    frozenset(scope.assets),
                )
                if previous is None:
                    await socket.accept()
                if snapshot != previous:
                    message = {"type": "catalog.invalidate"}
                    if (
                        previous
                        and snapshot[:2] == previous[:2]
                        and previous[2] < snapshot[2]
                    ):
                        message["additionsOnly"] = True
                    await socket.send_json(message)
                    previous = snapshot
                try:
                    message = await asyncio.wait_for(socket.receive(), CHECK_INTERVAL)
                except TimeoutError:
                    continue
                if message["type"] != "websocket.disconnect":
                    await socket.close(code=1008)
                break
        except HTTPException as error:
            await socket.close(code=1008 if error.status_code in (401, 403) else 1013)
        except WebSocketDisconnect:
            pass
        finally:
            connections[key] -= 1
            if not connections[key]:
                del connections[key]
