"""Keycloak browser session and MediaWorker authorization for the device vault."""

import base64
from dataclasses import dataclass, field
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
from threading import Lock
import time
from urllib.parse import parse_qsl, urlencode, urlsplit

import jwt
import requests
from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, ConfigDict, Field

COOKIE = "__Host-pixlstash-session"
LOGIN_COOKIE = "__Host-pixlstash-login"
ACCESS_TOKEN = "urn:ietf:params:oauth:token-type:access_token"
LOGOUT_EVENT = "http://schemas.openid.net/event/backchannel-logout"
WORKSPACE_PAGES = {"/workflows", "/models"}
LIBRARY_UUID = r"[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}"


def endpoint(url, *, origin=False):
    parts = urlsplit(url)
    if (
        not parts.hostname
        or parts.username
        or parts.password
        or parts.fragment
        or parts.query
        or (origin and parts.path not in ("", "/"))
        or (
            parts.scheme != "https"
            and not (
                parts.scheme == "http"
                and parts.hostname in ("localhost", "127.0.0.1", "::1")
            )
        )
    ):
        raise ValueError("Expected an HTTPS endpoint or local loopback address")
    return url.rstrip("/")


@dataclass(frozen=True)
class Settings:
    issuer: str
    client: str
    secret: str = field(repr=False)
    audience: str
    clients: frozenset[str]
    worker: str
    origin: str
    parents: tuple[str, ...]
    vault_uuid: str
    publisher_key: str = field(repr=False)
    workspace_origin: str | None = None

    @classmethod
    def from_env(cls):
        def required(key):
            value = os.environ.get("CORVUS_" + key, "").strip()
            if not value:
                raise ValueError(f"Set CORVUS_{key} for the device vault")
            return value

        client = required("PIXLSTASH_CLIENT_ID")
        parents = tuple(
            endpoint(p.strip(), origin=True)
            for p in os.getenv("CORVUS_PIXLSTASH_FRAME_ORIGINS", "").split(",")
            if p.strip()
        )
        shell = os.getenv("CORVUS_PIXLSTASH_WORKSPACE_ORIGIN", "").strip()
        workspace_origin = endpoint(shell, origin=True) if shell else None
        if workspace_origin and workspace_origin not in parents:
            raise ValueError("The workspace origin must be a configured frame parent")
        clients = {
            p.strip()
            for p in os.getenv("CORVUS_MEDIA_USER_CLIENTS", "").split(",")
            if p.strip()
        }
        return cls(
            endpoint(required("MEDIA_OIDC_ISSUER")),
            client,
            required("PIXLSTASH_CLIENT_SECRET"),
            required("MEDIA_OIDC_AUDIENCE"),
            frozenset({client, *clients}),
            endpoint(required("MEDIA_URL")),
            endpoint(required("PIXLSTASH_ORIGIN"), origin=True),
            parents,
            required("PIXLSTASH_VAULT_UUID"),
            required("PIXLSTASH_TOKEN"),
            workspace_origin,
        )


def workspace_library(request):
    values = request.query_params.getlist("workspaceLibraryId")
    if not values:
        return None
    if len(values) != 1 or not re.fullmatch(LIBRARY_UUID, values[0]):
        raise HTTPException(404, "Library not found")
    return values[0]


def valid_filters(value):
    try:
        return isinstance(json.loads(value), dict)
    except (ValueError, RecursionError):
        return False


def workspace_return(target, origin):
    route = "/workspace/pixlstash"
    if (
        not origin
        or (target != origin + route and not target.startswith(origin + route + "?"))
        or "#" in target
    ):
        raise HTTPException(400, "Invalid workspace return")
    try:
        pairs = parse_qsl(
            urlsplit(target).query,
            strict_parsing=True,
            max_num_fields=5,
            keep_blank_values=True,
        )
    except ValueError:
        raise HTTPException(400, "Invalid workspace query")
    values = dict(pairs)
    library = values.get("libraryId", "")
    attempt = values.get("attemptRef", "")
    if (
        len(values) != len(pairs)
        or values.keys() - {"libraryId", "attemptRef", "assetId", "readonly", "filters"}
        or ("libraryId" in values and not re.fullmatch(LIBRARY_UUID, library))
        or ("assetId" in values and not re.fullmatch(LIBRARY_UUID, values["assetId"]))
        or ("readonly" in values and values["readonly"] != "1")
        or ("filters" in values and not valid_filters(values["filters"]))
        or (
            "attemptRef" in values
            and (
                not library
                or not attempt
                or len(attempt) > 200
                or not attempt.isprintable()
            )
        )
    ):
        raise HTTPException(400, "Invalid workspace context")
    return origin + route + ("?" + urlencode(pairs) if pairs else "")


def local_gallery_return(target, settings):
    """Keep only local, typed gallery deep links across the OIDC round trip."""
    path, _, query = target.partition("?")
    if path not in WORKSPACE_PAGES and not re.fullmatch(r"/(?:set/[1-9][0-9]*)?", path):
        raise HTTPException(400, "Invalid return path")
    try:
        pairs = parse_qsl(
            query, strict_parsing=True, keep_blank_values=True, max_num_fields=12
        )
    except ValueError:
        raise HTTPException(400, "Invalid gallery query") from None
    values = dict(pairs)
    if len(values) != len(pairs):
        raise HTTPException(400, "Ambiguous gallery query")
    for key, value in pairs:
        if key in {"assetId", "workspaceLibraryId"}:
            valid = re.fullmatch(LIBRARY_UUID, value)
        elif key == "attemptRef":
            valid = (
                "workspaceLibraryId" in values
                and value.isprintable()
                and 0 < len(value) <= 200
            )
        elif key in {"readonly", "embed"}:
            valid = value == "1"
        elif key == "filters":
            valid = valid_filters(value)
        elif key == "parentOrigin":
            valid = values.get("embed") == "1" and value in settings.parents
        elif key == "set_id":
            valid = (
                path in WORKSPACE_PAGES
                and re.fullmatch(r"[1-9][0-9]{0,18}", value)
                and int(value) < 2**63
            )
        elif key == "workflow":
            valid = path == "/workflows" and re.fullmatch(
                r"[A-Za-z0-9][A-Za-z0-9:_-]{0,127}(?:@[0-9a-f]{64})?", value
            )
        elif key == "model":
            valid = path == "/models" and re.fullmatch(r"[1-9][0-9]{0,18}", value)
        elif key == "overlay":
            valid = re.fullmatch(r"[1-9][0-9]{0,18}", value)
        elif key == "returnTo":
            workspace_return(value, settings.workspace_origin)
            valid = True
        else:
            valid = False
        if not valid:
            raise HTTPException(400, "Invalid gallery query")
    return path + ("?" + urlencode(pairs) if pairs else "")


class AssetSummary(BaseModel):
    id: str


class AssetPage(BaseModel):
    items: list[AssetSummary]
    total: int = Field(ge=0)
    offset: int = Field(ge=0)


@dataclass(frozen=True)
class Identity:
    iss: str
    sub: str
    sid: str
    token: str = field(repr=False)
    expires: int
    can_manage: bool


@dataclass(frozen=True)
class Scope:
    iss: str
    sub: str
    sid: str
    library_ids: frozenset[str]
    assets: tuple[tuple[str, str, int, int], ...]
    editable_library_ids: frozenset[str] = frozenset()


def require_catalog_edit(access, library_id=None):
    if not access.editable_library_ids or (
        library_id is not None and library_id not in access.editable_library_ids
    ):
        raise HTTPException(403, "Catalog editing is not permitted")


class Library(BaseModel):
    model_config = ConfigDict(strict=True)
    libraryId: str


class Asset(BaseModel):
    model_config = ConfigDict(strict=True)
    assetId: str
    libraryId: str
    vaultUuid: str
    pictureId: int = Field(gt=0)
    version: int = Field(gt=0)


class Decision(BaseModel):
    model_config = ConfigDict(strict=True)
    libraries: list[Library]
    editableLibraryIds: list[str] = Field(default_factory=list)
    assets: list[Asset]


def remote(method, url, *, scoped_resource=False, optional_section=False, **kwargs):
    try:
        result = requests.request(
            method, url, timeout=(2, 5), allow_redirects=False, **kwargs
        )
        if optional_section and result.status_code == 403:
            return None
        if scoped_resource and result.status_code == 400:
            raise HTTPException(400, "Invalid catalog context")
        if scoped_resource and result.status_code in (403, 404):
            raise HTTPException(404, "Media context not found")
        if result.status_code in (400, 401, 403):
            raise HTTPException(403 if result.status_code == 403 else 401)
        if result.status_code != 200:
            raise HTTPException(503, "Authorization service unavailable")
        payload = result.json()
        if not isinstance(payload, dict):
            raise ValueError
        return payload
    except (requests.RequestException, ValueError):
        raise HTTPException(503, "Authorization service unavailable") from None


class IdentityProvider:
    def __init__(self, settings, revocations):
        self.settings = settings
        self.oidc = settings.issuer + "/protocol/openid-connect"
        self.keys = jwt.PyJWKClient(self.oidc + "/certs", timeout=3)
        # One process per registered vault. Restart invalidates sessions and pending logins.
        self.sessions = {}
        self.logins = {}
        # Exchanged bearer tokens can be presented by host gateways again after
        # a restart. Remember a logout until every token for that sid has expired.
        self.revocations = revocations
        with sqlite3.connect(revocations) as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS logout (sid TEXT PRIMARY KEY, until REAL NOT NULL)"
            )
            db.execute("DELETE FROM logout WHERE until <= ?", (time.time(),))
            self.revoked = {
                sid: (until, True)
                for sid, until in db.execute("SELECT sid,until FROM logout")
            }
        self.lock = Lock()

    def verified(self, token, audience, required):
        if not isinstance(token, str) or not token or len(token) > 16384:
            raise HTTPException(401)
        try:
            key = self.keys.get_signing_key_from_jwt(token)
            return jwt.decode(
                token,
                key.key,
                algorithms=["RS256"],
                issuer=self.settings.issuer,
                audience=audience,
                options={"require": ["iss", "aud", "iat", *required]},
            )
        except jwt.PyJWKClientConnectionError:
            raise HTTPException(503, "Identity provider unavailable") from None
        except (jwt.PyJWTError, TypeError, ValueError):
            raise HTTPException(401) from None

    def access(self, token):
        claims = self.verified(
            token, self.settings.audience, ["exp", "azp", "sub", "sid"]
        )
        if (
            not isinstance(claims["azp"], str)
            or claims["azp"] not in self.settings.clients
            or claims.get("typ") != "Bearer"
            or not isinstance(claims.get("scope"), str)
            or "media:view" not in claims["scope"].split()
            or not isinstance(claims["sid"], str)
            or not claims["sid"]
            or not isinstance(claims["sub"], str)
            or not claims["sub"]
            or type(claims["iat"]) is not int
            or type(claims["exp"]) is not int
            or not 0 < claims["exp"] - claims["iat"] <= 900
        ):
            raise HTTPException(401)
        return Identity(
            claims["iss"],
            claims["sub"],
            claims["sid"],
            token,
            claims["exp"],
            "media:manage" in claims["scope"].split(),
        )

    def prune(self):
        now = time.time()
        for table in (self.logins, self.sessions, self.revoked):
            for key in [key for key, (expires, _) in table.items() if expires <= now]:
                del table[key]

    def user(self, request: Request):
        authorization = request.headers.get("Authorization")
        actor = None
        if authorization is not None:
            scheme, _, token = authorization.partition(" ")
            if scheme.lower() != "bearer":
                raise HTTPException(401)
            actor = self.access(token)
        return self.check_session(request, actor)

    def check_session(self, request, actor):
        with self.lock:
            self.prune()
            if "authorization" not in request.headers:
                session = self.sessions.get(request.cookies.get(COOKIE))
                if session is None or (actor is not None and session[1] != actor):
                    raise HTTPException(401)
                actor = session[1]
            if actor.expires <= time.time() or actor.sid in self.revoked:
                raise HTTPException(401)
            return actor

    def authorize(self, request: Request):
        user = self.user(request)
        raw = remote(
            "GET",
            self.settings.worker + "/v1/access/catalog",
            headers={"Authorization": f"Bearer {user.token}"},
        )
        try:
            decision = Decision.model_validate(raw)
        except ValueError:
            raise HTTPException(503, "Invalid catalog decision") from None
        libraries = frozenset(row.libraryId for row in decision.libraries)
        library = workspace_library(request)
        if library is not None:
            if library not in libraries:
                raise HTTPException(404, "Library not found")
            libraries = frozenset({library})
        editable = libraries.intersection(decision.editableLibraryIds)
        if not user.can_manage or "readonly" in request.query_params:
            editable = frozenset()
        # The stock client uses POST for three batched reads. All catalog
        # mutations see only libraries with a current Worker management grant.
        read_post = request.url.path.rstrip("/") in {
            "/api/v1/native/pictures/thumbnails",
            "/api/v1/native/pictures/tags/bulk_fetch",
            "/api/v1/native/picture_sets/membership",
        }
        if request.scope["type"] == "http" and request.method not in {
            "GET",
            "HEAD",
            "OPTIONS",
        }:
            if not (request.method == "POST" and read_post):
                if not editable:
                    raise HTTPException(403, "Catalog editing is not permitted")
                libraries = editable
        attempts = request.query_params.getlist("attemptRef")
        filters = request.query_params.getlist("filters")
        context = {}
        if attempts:
            if (
                len(attempts) != 1
                or not library
                or not (0 < len(attempts[0]) <= 200 and attempts[0].isprintable())
            ):
                raise HTTPException(404, "Attempt not found")
            context["attemptRef"] = attempts[0]
        if filters:
            if len(filters) != 1 or not valid_filters(filters[0]):
                raise HTTPException(400, "Invalid filters")
            context["filters"] = filters[0]
        matching_assets = (
            self.context_assets(user, library, context) if context else None
        )
        assets = tuple(
            (a.assetId, a.libraryId, a.pictureId, a.version)
            for a in decision.assets
            if a.vaultUuid == self.settings.vault_uuid
            and a.libraryId in libraries
            and (matching_assets is None or a.assetId in matching_assets)
        )
        # Logout or account switching can finish while the Worker is answering.
        self.check_session(request, user)
        return Scope(user.iss, user.sub, user.sid, libraries, assets, editable)

    def context_assets(self, user, library, context):
        base = "/v1/libraries/" + library if library else "/v1/workspace"
        ids = set()
        offset = 0
        while True:
            raw = remote(
                "GET",
                self.settings.worker + base + "/assets",
                headers={"Authorization": f"Bearer {user.token}"},
                scoped_resource=True,
                params={**context, "offset": offset, "limit": 500},
            )
            try:
                page = AssetPage.model_validate(raw)
            except ValueError:
                raise HTTPException(503, "Invalid media selection") from None
            if offset != page.offset or (not page.items and offset < page.total):
                raise HTTPException(503, "Invalid media page")
            ids.update(item.id for item in page.items)
            offset += len(page.items)
            if offset >= page.total:
                return ids

    def editor_section(self, request, access, library_id, asset_id):
        actor = self.user(request)
        if (actor.iss, actor.sub, actor.sid) != (access.iss, access.sub, access.sid):
            raise HTTPException(401)
        if not actor.can_manage:
            return None
        params = {"section": "comfyui", "libraryId": library_id, "assetId": asset_id}
        if attempt := request.query_params.get("attemptRef"):
            params["attemptRef"] = attempt
        registry = remote(
            "GET",
            self.settings.worker + "/v1/workspace",
            headers={"Authorization": f"Bearer {actor.token}"},
            params=params,
            scoped_resource=True,
            optional_section=True,
        )
        self.check_session(request, actor)
        if registry is None:
            return None
        sections = registry.get("sections")
        if not isinstance(sections, list) or not all(
            isinstance(row, dict) for row in sections
        ):
            raise HTTPException(503, "Invalid workspace registry")
        return next((row for row in sections if row.get("id") == "comfyui"), None)

    def publisher(self, request: Request):
        supplied = request.headers.get("Authorization", "").encode()
        expected = ("Bearer " + self.settings.publisher_key).encode()
        if not hmac.compare_digest(expected, supplied):
            raise HTTPException(401)

    def token(self, fields):
        return remote(
            "POST",
            self.oidc + "/token",
            data=fields,
            auth=(self.settings.client, self.settings.secret),
        )

    def router(self):
        router = APIRouter()
        callback = self.settings.origin + "/auth/callback"

        @router.get("/auth/login")
        def login(request: Request, return_to: str = "/", returnTo: str | None = None):
            if any(
                len(request.query_params.getlist(key)) > 1
                for key in ("return_to", "returnTo")
            ):
                raise HTTPException(400, "Ambiguous return target")
            if returnTo is not None:
                if "return_to" in request.query_params:
                    raise HTTPException(400, "Ambiguous return target")
                return_to = workspace_return(returnTo, self.settings.workspace_origin)
            else:
                return_to = local_gallery_return(return_to, self.settings)
            state, browser, nonce, verifier = (
                secrets.token_urlsafe(32) for _ in range(4)
            )
            challenge = base64.urlsafe_b64encode(
                hashlib.sha256(verifier.encode()).digest()
            ).rstrip(b"=")
            with self.lock:
                self.prune()
                if len(self.logins) >= 4096:
                    raise HTTPException(429)
                self.logins[state] = (
                    time.time() + 300,
                    (browser, nonce, verifier, return_to),
                )
            response = RedirectResponse(
                self.oidc
                + "/auth?"
                + urlencode(
                    {
                        "client_id": self.settings.client,
                        "redirect_uri": callback,
                        "response_type": "code",
                        "scope": "openid media:view media:manage",
                        "state": state,
                        "nonce": nonce,
                        "code_challenge": challenge.decode(),
                        "code_challenge_method": "S256",
                    }
                )
            )
            response.set_cookie(
                LOGIN_COOKIE,
                browser,
                secure=True,
                httponly=True,
                samesite="lax",
                max_age=300,
            )
            return response

        @router.get("/auth/callback")
        def complete(request: Request, state: str, code: str | None = None):
            with self.lock:
                self.prune()
                pending = self.logins.pop(state, None)
            if (
                not pending
                or pending[1][0] != request.cookies.get(LOGIN_COOKIE)
                or not code
            ):
                raise HTTPException(401)
            _, nonce, verifier, return_to = pending[1]
            grant = self.token(
                {
                    "grant_type": "authorization_code",
                    "code": code,
                    "redirect_uri": callback,
                    "code_verifier": verifier,
                }
            )
            claims = self.verified(
                grant.get("id_token"),
                self.settings.client,
                ["exp", "nonce", "sub", "sid"],
            )
            if (
                claims["nonce"] != nonce
                or claims.get("azp", self.settings.client) != self.settings.client
            ):
                raise HTTPException(401)
            granted_scope = grant.get("scope", "")
            if not isinstance(grant.get("access_token"), str) or not isinstance(
                granted_scope, str
            ):
                raise HTTPException(401)
            exchange = self.token(
                {
                    "grant_type": "urn:ietf:params:oauth:grant-type:token-exchange",
                    "subject_token": grant["access_token"],
                    "subject_token_type": ACCESS_TOKEN,
                    "requested_token_type": ACCESS_TOKEN,
                    "scope": (
                        "media:view media:manage"
                        if "media:manage" in granted_scope.split()
                        else "media:view"
                    ),
                    "audience": self.settings.audience,
                }
            )
            actor = self.access(exchange.get("access_token"))
            if (actor.sub, actor.sid) != (claims["sub"], claims["sid"]):
                raise HTTPException(401)
            handle = secrets.token_urlsafe(32)
            with self.lock:
                self.prune()
                if actor.sid in self.revoked:
                    raise HTTPException(401)
                self.sessions.pop(request.cookies.get(COOKIE), None)
                self.sessions[handle] = (actor.expires, actor)
            response = RedirectResponse(return_to, 303)
            response.delete_cookie(LOGIN_COOKIE, secure=True, httponly=True)
            response.set_cookie(
                COOKIE,
                handle,
                secure=True,
                httponly=True,
                samesite="lax",
                max_age=max(0, int(actor.expires - time.time())),
            )
            return response

        @router.get("/api/v1/session")
        def session(request: Request):
            access = self.authorize(request)
            result = {
                "iss": access.iss,
                "sub": access.sub,
                "sid": access.sid,
                "editableLibraryIds": sorted(access.editable_library_ids),
                "allLibrariesEditable": bool(access.library_ids)
                and access.editable_library_ids == access.library_ids,
            }
            if self.settings.workspace_origin:
                result["workspaceOrigin"] = self.settings.workspace_origin
            return result

        @router.post("/auth/logout")
        def logout(request: Request):
            from fastapi.responses import JSONResponse

            actor = self.user(request)
            self.end_session(actor.sid)
            response = JSONResponse(
                {
                    "logoutUrl": self.oidc
                    + "/logout?"
                    + urlencode(
                        {
                            "client_id": self.settings.client,
                            "post_logout_redirect_uri": self.settings.origin + "/",
                        }
                    )
                }
            )
            response.delete_cookie(COOKIE, secure=True, httponly=True)
            return response

        @router.post("/auth/backchannel-logout")
        def backchannel(logout_token: str = Form()):
            claims = self.verified(
                logout_token, self.settings.client, ["jti", "events", "sid"]
            )
            if (
                "nonce" in claims
                or not isinstance(claims["events"], dict)
                or claims["events"].get(LOGOUT_EVENT) != {}
                or not isinstance(claims["sid"], str)
                or not claims["sid"]
                or type(claims["iat"]) is not int
                or time.time() - claims["iat"] > 120
            ):
                raise HTTPException(401)
            self.end_session(claims["sid"])
            return {}

        return router

    def end_session(self, sid):
        with self.lock:
            self.prune()
            until = time.time() + 900
            with sqlite3.connect(self.revocations) as db:
                db.execute("DELETE FROM logout WHERE until <= ?", (time.time(),))
                db.execute(
                    "INSERT OR REPLACE INTO logout(sid,until) VALUES (?,?)",
                    (sid, until),
                )
            self.revoked[sid] = (until, True)
            for key in [k for k, (_, u) in self.sessions.items() if u.sid == sid]:
                del self.sessions[key]
