"""Stream a published video from its owning MediaWorker under the viewer's grant."""

from contextlib import ExitStack
import re

import requests
from fastapi import HTTPException
from fastapi.responses import Response, StreamingResponse

from pixlstash.corvus.identity import LIBRARY_UUID


class _VideoStream(StreamingResponse):
    def __init__(self, upstream, chunks, headers):
        self.upstream = upstream
        super().__init__(
            chunks,
            status_code=upstream.status_code,
            media_type="video/mp4",
            headers=headers,
        )

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            self.upstream.close()


def worker_video(identity, request, access, row):
    library, asset = row["library_id"], row["asset_id"]
    if not all(re.fullmatch(LIBRARY_UUID, key) for key in (library, asset)):
        raise HTTPException(404, "Video not found")
    actor = identity.user(request)
    if (actor.iss, actor.sub, actor.sid) != (access.iss, access.sub, access.sid):
        raise HTTPException(401)
    headers = {"Authorization": f"Bearer {actor.token}", "Accept-Encoding": "identity"}
    if "range" in request.headers:
        headers["Range"] = request.headers["range"]
    params = {
        key: request.query_params[key]
        for key in ("attemptRef", "filters")
        if key in request.query_params
    }
    url = f"{identity.settings.worker}/v1/libraries/{library}/assets/{asset}/content"
    try:
        upstream = requests.request(
            request.method,
            url,
            headers=headers,
            params=params,
            stream=True,
            timeout=(2, 15),
            allow_redirects=False,
        )
    except requests.RequestException:
        raise HTTPException(503, "Video source unavailable") from None
    with ExitStack() as cleanup:
        cleanup.callback(upstream.close)
        identity.check_session(request, actor)
        status = upstream.status_code
        if status in (401, 403, 404):
            raise HTTPException(401 if status == 401 else 404, "Video unavailable")
        size = row["size_bytes"]
        if status == 416:
            return Response(
                status_code=416, headers={"Content-Range": f"bytes */{size}"}
            )
        if (
            status not in (200, 206)
            or upstream.headers.get("Content-Type") != "video/mp4"
            or upstream.headers.get("X-Corvus-Media-Sha256") != row["sha256"]
        ):
            raise HTTPException(503, "Video source does not match its publication")
        response_headers = {"Accept-Ranges": "bytes"}
        length = size
        if status == 206:
            value = upstream.headers.get("Content-Range", "")
            match = re.fullmatch(r"bytes (\d{1,19})-(\d{1,19})/(\d{1,19})", value)
            if not match:
                raise HTTPException(503, "Invalid video range")
            first, last, total = map(int, match.groups())
            if total != size or not 0 <= first <= last < size:
                raise HTTPException(503, "Invalid video range")
            response_headers["Content-Range"] = value
            length = last - first + 1
        if upstream.headers.get("Content-Length") != str(length):
            raise HTTPException(503, "Invalid video length")
        response_headers["Content-Length"] = str(length)
        if request.method == "HEAD":
            return Response(
                status_code=status, media_type="video/mp4", headers=response_headers
            )

        def body():
            for block in upstream.iter_content(64 * 1024):
                identity.check_session(request, actor)
                yield block

        stream = _VideoStream(upstream, body(), response_headers)
        cleanup.pop_all()  # The response now owns the open upstream connection.
        return stream
