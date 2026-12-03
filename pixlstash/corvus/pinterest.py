"""Personal, read-only Pinterest source for the Corvus web application."""

import hashlib
import hmac
import json
import logging
import math
import os
import re
import secrets
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import urlencode, urlsplit

import httpx
from cryptography.fernet import Fernet, InvalidToken
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import RedirectResponse

from pixlstash.corvus.identity import workspace_return

API = "https://api.pinterest.com/v5"
SCOPES = {"boards:read", "pins:read"}
PRIVATE = {"Cache-Control": "private, no-store", "Referrer-Policy": "no-referrer"}


@dataclass(frozen=True)
class PinterestSettings:
    client_id: str
    client_secret: str = field(repr=False)
    redirect_uri: str
    encryption_key: str = field(repr=False)

    @classmethod
    def from_env(cls):
        values = [
            os.environ.get(f"CORVUS_PINTEREST_{name}", "").strip()
            for name in ("CLIENT_ID", "CLIENT_SECRET", "REDIRECT_URI", "ENCRYPTION_KEY")
        ]
        if not any(values):
            return None
        if not all(values):
            raise ValueError("Incomplete Pinterest settings")
        parts = urlsplit(values[2])
        if (
            parts.scheme != "https"
            or not parts.hostname
            or parts.query
            or parts.fragment
        ):
            raise ValueError("Pinterest requires a registered HTTPS redirect URI")
        return cls(*values)


class Pinterest:
    def __init__(self, path, settings, transport, workspace_origin=None):
        self.path = Path(path)
        self.settings = settings
        self.cipher = Fernet(settings.encryption_key)
        self.transport = transport
        self.workspace_origin = workspace_origin
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.db() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS pinterest_consent (
                iss TEXT NOT NULL, sub TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 0,
                pending TEXT, tokens BLOB, refresh_until REAL NOT NULL DEFAULT 0,
                retry_at REAL NOT NULL DEFAULT 0, PRIMARY KEY(iss,sub))""")

    @contextmanager
    def db(self):
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def marker(self, identity, version):
        binding = json.dumps(
            [identity.iss, identity.sub, identity.sid, version]
        ).encode()
        return hmac.new(
            self.settings.encryption_key.encode(), binding, "sha256"
        ).hexdigest()

    def row(self, identity):
        with self.db() as db:
            return db.execute(
                "SELECT * FROM pinterest_consent WHERE iss=? AND sub=?",
                (identity.iss, identity.sub),
            ).fetchone()

    def status(self, identity):
        row = self.row(identity)
        return {
            "enabled": True,
            "connected": bool(row and row["tokens"]),
            "view": self.marker(identity, row["version"] if row else 0),
        }

    def check_view(self, identity, view, connected=True):
        row = self.row(identity)
        expected = self.marker(identity, row["version"] if row else 0)
        if not hmac.compare_digest(view.encode(), expected.encode()):
            raise HTTPException(409, "Pinterest session changed")
        if connected and not (row and row["tokens"]):
            raise HTTPException(409, "Pinterest connection closed")
        return row

    def seal(self, payload):
        return self.cipher.encrypt(json.dumps(payload).encode()).decode()

    def unseal(self, value, ttl):
        try:
            return json.loads(self.cipher.decrypt(value.encode(), ttl=ttl))
        except (InvalidToken, ValueError, TypeError):
            raise HTTPException(400, "Invalid or expired Pinterest reference") from None

    def start(self, identity, view, set_id, return_to=None):
        destination = (
            workspace_return(return_to, self.workspace_origin)
            if return_to is not None
            else set_id
        )
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "INSERT OR IGNORE INTO pinterest_consent (iss,sub) VALUES (?,?)",
                (identity.iss, identity.sub),
            )
            row = self.check_view(identity, view, connected=False)
            if row and row["tokens"]:
                raise HTTPException(409, "Disconnect Pinterest before connecting again")
            version = (row["version"] if row else 0) + 1
            state = self.seal(
                [
                    "consent",
                    self.marker(identity, version),
                    destination,
                    secrets.token_hex(16),
                ]
            )
            db.execute(
                "UPDATE pinterest_consent SET version=?, pending=? WHERE iss=? AND sub=?",
                (
                    version,
                    hashlib.sha256(state.encode()).hexdigest(),
                    identity.iss,
                    identity.sub,
                ),
            )
        args = {
            "client_id": self.settings.client_id,
            "redirect_uri": self.settings.redirect_uri,
            "response_type": "code",
            "scope": ",".join(sorted(SCOPES)),
            "state": state,
        }
        return {
            "authorizationUrl": "https://www.pinterest.com/oauth/?" + urlencode(args),
            "view": self.marker(identity, version),
        }

    def http(self, method, path, **kwargs):
        try:
            with httpx.Client(
                transport=self.transport, timeout=8, trust_env=False
            ) as client:
                return client.request(method, API + path, **kwargs)
        except httpx.RequestError:
            raise HTTPException(503, "Pinterest temporarily unavailable") from None

    def token_request(self, form):
        resp = self.http(
            "POST",
            "/oauth/token",
            auth=(self.settings.client_id, self.settings.client_secret),
            data=form,
        )
        if resp.status_code == 429:
            raise limited(resp)
        if resp.status_code in (400, 401, 403):
            raise HTTPException(401, "Pinterest authorization expired")
        data = upstream_json(resp)
        scopes = str(data.get("scope", "")).replace(",", " ").split()
        if set(scopes) != SCOPES or str(data.get("token_type", "")).lower() != "bearer":
            raise HTTPException(502, "Unexpected Pinterest authorization")
        if not all(
            isinstance(data.get(k), str) and data[k]
            for k in ("access_token", "refresh_token")
        ):
            raise HTTPException(502, "Incomplete Pinterest credentials")
        try:
            expires_at = int(time.time()) + int(data["expires_in"])
        except (TypeError, KeyError, ValueError, OverflowError):
            raise HTTPException(502, "Invalid Pinterest token lifetime") from None
        return {
            "access": data["access_token"],
            "refresh": data["refresh_token"],
            "expires": expires_at,
        }

    def revoke_remote(self, tokens):
        accepted = True
        for key in ("refresh", "access"):
            try:
                reply = self.http(
                    "POST",
                    "/oauth/token/revoke",
                    auth=(self.settings.client_id, self.settings.client_secret),
                    data={"token": tokens[key]},
                )
                accepted &= reply.status_code == 200
            except HTTPException:
                accepted = False
        return accepted

    def callback(self, identity, state, code, error, check_session):
        pending = self.unseal(state, 600)
        if (
            not isinstance(pending, list)
            or len(pending) != 4
            or pending[0] != "consent"
        ):
            raise HTTPException(400, "Invalid Pinterest consent")
        _, view, destination, _ = pending
        row = self.check_view(identity, view, connected=False)
        digest = hashlib.sha256(state.encode()).hexdigest()
        with self.db() as db:
            changed = db.execute(
                """UPDATE pinterest_consent SET pending=NULL
                WHERE iss=? AND sub=? AND version=? AND pending=?""",
                (identity.iss, identity.sub, row["version"], digest),
            ).rowcount
        if not changed:
            raise HTTPException(400, "Consent already used")
        if isinstance(destination, str):
            result_url = (
                workspace_return(destination, self.workspace_origin) + "#pinterest="
            )
        else:
            path = f"/set/{destination}" if destination is not None else "/"
            result_url = path + "?pinterest="
        if error or not code:
            return RedirectResponse(
                result_url + "denied", status_code=303, headers=PRIVATE
            )
        tokens = self.token_request(
            {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": self.settings.redirect_uri,
                "continuous_refresh": "true",
            }
        )
        try:
            check_session()
        except HTTPException:
            self.revoke_remote(tokens)
            raise
        with self.db() as db:
            changed = db.execute(
                """UPDATE pinterest_consent SET tokens=?, retry_at=0
                WHERE iss=? AND sub=? AND version=? AND tokens IS NULL""",
                (self.seal(tokens), identity.iss, identity.sub, row["version"]),
            ).rowcount
        if not changed:
            self.revoke_remote(tokens)
            raise HTTPException(409, "Consent withdrawn")
        return RedirectResponse(result_url + "1", status_code=303, headers=PRIVATE)

    def disconnect(self, identity, view):
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = self.check_view(identity, view, connected=False)
            if row:
                db.execute(
                    """UPDATE pinterest_consent SET version=version+1, pending=NULL,
                    tokens=NULL, retry_at=0, refresh_until=0 WHERE iss=? AND sub=?""",
                    (identity.iss, identity.sub),
                )
        accepted = bool(
            row
            and row["tokens"]
            and self.revoke_remote(self.unseal(row["tokens"], None))
        )
        return {"connected": False, "remoteRevocationAccepted": accepted}

    def refresh(self, identity, view, previous):
        # A bounded SQLite lease serializes rotations across requests and processes.
        # No network request holds a DB transaction; disconnect wins immediately.
        deadline = time.monotonic() + 10
        while True:
            row = self.check_view(identity, view)
            check_delay(row)
            if row["tokens"] != previous:
                return self.unseal(row["tokens"], None)
            now = time.time()
            lease = now + 30
            with self.db() as db:
                locked = db.execute(
                    """UPDATE pinterest_consent SET refresh_until=?
                    WHERE iss=? AND sub=? AND version=? AND tokens=? AND refresh_until<?""",
                    (lease, identity.iss, identity.sub, row["version"], previous, now),
                ).rowcount
            if locked:
                break
            if time.monotonic() >= deadline:
                raise HTTPException(
                    503,
                    "Pinterest token refresh in progress",
                    headers={"Retry-After": "2"},
                )
            time.sleep(0.05)
        owner = (identity.iss, identity.sub, row["version"], previous, lease)
        match = "WHERE iss=? AND sub=? AND version=? AND tokens=? AND refresh_until=?"
        try:
            old = self.unseal(previous, None)
            tokens = self.token_request(
                {
                    "grant_type": "refresh_token",
                    "refresh_token": old["refresh"],
                    "scope": ",".join(sorted(SCOPES)),
                }
            )
            with self.db() as db:
                changed = db.execute(
                    "UPDATE pinterest_consent SET tokens=?, refresh_until=0 " + match,
                    (self.seal(tokens), *owner),
                ).rowcount
            if not changed:
                self.revoke_remote(tokens)
                raise HTTPException(409, "Pinterest connection changed")
            return tokens
        except HTTPException as exc:
            with self.db() as db:
                if exc.status_code == 401:
                    db.execute(
                        "UPDATE pinterest_consent SET tokens=NULL, version=version+1 "
                        + match,
                        owner,
                    )
                elif exc.status_code == 429:
                    delay = int(exc.headers["Retry-After"])
                    db.execute(
                        "UPDATE pinterest_consent SET retry_at=? " + match,
                        (time.time() + delay, *owner),
                    )
            raise
        finally:
            with self.db() as db:
                db.execute(
                    "UPDATE pinterest_consent SET refresh_until=0 " + match, owner
                )

    def read(self, identity, view, path, params):
        row = self.check_view(identity, view)
        check_delay(row)
        previous = row["tokens"]
        tokens = self.unseal(previous, None)
        if tokens["expires"] <= time.time() + 10:
            self.refresh(identity, view, previous)
            previous = self.check_view(identity, view)["tokens"]
            tokens = self.unseal(previous, None)

        def get(credentials):
            return self.http(
                "GET",
                path,
                params=params,
                headers={"Authorization": "Bearer " + credentials["access"]},
            )

        response = get(tokens)
        if response.status_code == 401:
            response = get(self.refresh(identity, view, previous))
        self.check_view(identity, view)
        if response.status_code == 429:
            exc = limited(response)
            with self.db() as db:
                db.execute(
                    """UPDATE pinterest_consent SET retry_at=max(retry_at,?)
                              WHERE iss=? AND sub=? AND version=?""",
                    (
                        time.time() + int(exc.headers["Retry-After"]),
                        identity.iss,
                        identity.sub,
                        row["version"],
                    ),
                )
            raise exc
        if response.status_code in (403, 404):
            raise HTTPException(404, "Pinterest resource unavailable")
        if response.status_code == 401:
            raise HTTPException(401, "Reconnect Pinterest")
        return upstream_json(response)

    def page(self, identity, view, board, ticket, cursor):
        self.check_view(identity, view)
        location = board or "public-boards"
        if board:
            if not ticket or self.unseal(ticket, 1800) != ["board", view, board]:
                raise HTTPException(404, "Pinterest board unavailable")
        params = {"page_size": 30}
        if cursor:
            bookmark = self.unseal(cursor, 1800)
            if (
                not isinstance(bookmark, list)
                or len(bookmark) != 4
                or bookmark[:3] != ["page", view, location]
            ):
                raise HTTPException(400, "Bookmark belongs to another selection")
            params["bookmark"] = bookmark[3]
        if board:
            info = self.read(identity, view, f"/boards/{board}", {})
            if info.get("privacy") != "PUBLIC" or info.get("id") != board:
                raise HTTPException(404, "Pinterest board unavailable")
            data = self.read(identity, view, f"/boards/{board}/pins", params)
        else:
            data = self.read(identity, view, "/boards", {**params, "privacy": "PUBLIC"})
        if not isinstance(data.get("items"), list):
            raise HTTPException(502, "Invalid Pinterest page")
        items = []
        for item in data["items"]:
            if not isinstance(item, dict) or not re.fullmatch(
                r"[0-9]+", str(item.get("id", ""))
            ):
                continue
            ref = str(item["id"])
            if board:
                if item.get("board_id", board) == board:
                    items.append(pin_card(ref, item))
            elif item.get("privacy") == "PUBLIC":
                items.append(
                    {
                        "id": ref,
                        "name": item.get("name") or ref,
                        "ticket": self.seal(["board", view, ref]),
                    }
                )
        next_cursor = (
            self.seal(["page", view, location, data["bookmark"]])
            if data.get("bookmark")
            else None
        )
        self.check_view(identity, view)
        return {"items": items, "bookmark": next_cursor}


def upstream_json(response):
    if response.status_code != 200:
        raise HTTPException(502, "Pinterest request failed")
    try:
        data = response.json()
    except ValueError:
        data = None
    if not isinstance(data, dict):
        raise HTTPException(502, "Invalid Pinterest response")
    return data


def limited(response):
    raw = response.headers.get("Retry-After", "60")
    try:
        delay = int(raw)
    except ValueError:
        try:
            delay = math.ceil(parsedate_to_datetime(raw).timestamp() - time.time())
        except (ValueError, TypeError, OverflowError):
            delay = 60
    return HTTPException(
        429, "Pinterest rate limit", headers={"Retry-After": str(max(1, delay))}
    )


def check_delay(row):
    delay = math.ceil(row["retry_at"] - time.time())
    if delay > 0:
        raise HTTPException(
            429, "Pinterest rate limit", headers={"Retry-After": str(delay)}
        )


def pin_card(ref, item):
    media = item.get("media") or {}
    if media.get("items"):
        media = media["items"][0]
    sizes = media.get("images") or {}
    preview = next(
        (
            sizes[size].get("url")
            for size in ("400x300", "150x150", "600x", "1200x")
            if sizes.get(size)
        ),
        None,
    )
    preview = preview or media.get("cover_image_url")
    if not isinstance(preview, str) or not re.match(
        r"^https://(?:[a-z0-9-]+\.)*pinimg\.com/", preview
    ):
        preview = None
    return {
        "id": ref,
        "title": item.get("title") or item.get("alt_text") or "Pin",
        "boardOwner": (item.get("board_owner") or {}).get("username"),
        "thumbnail": preview,
        "url": f"https://www.pinterest.com/pin/{ref}/",
    }


def create_pinterest_router(
    identity_dependency, db_path, settings=None, transport=None, workspace_origin=None
):
    router = APIRouter(prefix="/api/v1/pinterest", tags=["Pinterest"])
    source = None
    try:
        settings = settings or PinterestSettings.from_env()
        if settings:
            source = Pinterest(db_path, settings, transport, workspace_origin)
    except (OSError, sqlite3.Error, ValueError):
        logging.getLogger(__name__).error(
            "Pinterest disabled: check adapter settings and database access"
        )

    def enabled():
        if source is None:
            raise HTTPException(404, "Pinterest disabled")
        return source

    def revalidate(request, identity):
        active = identity_dependency(request)
        if (active.iss, active.sub, active.sid) != (
            identity.iss,
            identity.sub,
            identity.sid,
        ):
            raise HTTPException(401, "Session changed")

    @router.get("/status")
    def status(identity=Depends(identity_dependency)):
        if source is None:
            return {"enabled": False, "connected": False}
        return source.status(identity)

    @router.post("/consent")
    def consent(
        request: Request,
        view: str,
        set_id: int | None = Query(None, ge=1),
        returnTo: str | None = None,
        identity=Depends(identity_dependency),
    ):
        if len(request.query_params.getlist("returnTo")) > 1:
            raise HTTPException(400, "Ambiguous workspace return")
        return enabled().start(identity, view, set_id, returnTo)

    @router.get("/callback")
    def callback(
        request: Request,
        state: str,
        code: str | None = None,
        error: str | None = None,
        identity=Depends(identity_dependency),
    ):
        return enabled().callback(
            identity, state, code, error, lambda: revalidate(request, identity)
        )

    @router.delete("/connection")
    def disconnect(view: str, identity=Depends(identity_dependency)):
        return enabled().disconnect(identity, view)

    @router.get("/boards")
    def boards(
        request: Request,
        view: str,
        bookmark: str | None = None,
        identity=Depends(identity_dependency),
    ):
        result = enabled().page(identity, view, None, None, bookmark)
        revalidate(request, identity)
        return result

    @router.get("/boards/{board_id}/pins")
    def pins(
        request: Request,
        board_id: str,
        view: str,
        ticket: str,
        bookmark: str | None = None,
        identity=Depends(identity_dependency),
    ):
        if not re.fullmatch(r"[0-9]+", board_id):
            raise HTTPException(404, "Pinterest board unavailable")
        result = enabled().page(identity, view, board_id, ticket, bookmark)
        revalidate(request, identity)
        return result

    return router
