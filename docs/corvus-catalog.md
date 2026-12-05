# Corvus device catalog

The dedicated FastAPI entry point serves the PixlStash 2.0.4 Vue app. Media, Workflows and Models use the scoped catalog API. Open a published image or MP4 in the Lightbox to preview it and select an editor. One registered PixlStash vault holds every device collection. The desktop and stock server continue to use their existing 2.0.4 login and import API with ordinary vaults. Opening a marked device vault requires the dedicated entry point.

## Run

Use the fork's Python dependencies, Node 24 and a fresh directory on a local filesystem. Build the browser bundle and register the vault once.

```sh
(cd frontend && npm ci && npm run build)
python -m pixlstash.corvus.app --initialize --state-dir /srv/pixlstash/server --vault /srv/pixlstash/device-vault
```

Set the printed hub registration UUID as `CORVUS_PIXLSTASH_VAULT_UUID` in both services. Supply a high-entropy server-only `CORVUS_PIXLSTASH_TOKEN` to the publisher and this instance. Its operations are limited to catalog publication in this vault.

| Setting | Value |
| --- | --- |
| `CORVUS_MEDIA_OIDC_ISSUER`, `CORVUS_MEDIA_OIDC_AUDIENCE` | Keycloak realm URL and exchanged access token audience, shared with MediaWorker |
| `CORVUS_PIXLSTASH_CLIENT_ID`, `CORVUS_PIXLSTASH_CLIENT_SECRET` | Dedicated confidential client with code flow, PKCE S256 and standard token exchange to the MediaServer audience with `media:view` and optional role-bound `media:manage` for operators |
| `CORVUS_MEDIA_USER_CLIENTS` | Comma-separated authorized host BFF client IDs. Include the PixlStash client in MediaWorker's allowlist. |
| `CORVUS_MEDIA_URL` | Internal Worker origin, HTTPS or loopback HTTP |
| `CORVUS_PIXLSTASH_ORIGIN` | Public HTTPS origin registered with Keycloak. Callback `/auth/callback`, back-channel logout `/auth/backchannel-logout`, post-logout redirect `/`. |
| `CORVUS_PIXLSTASH_FRAME_ORIGINS` | Comma-separated exact trusted host origins allowed to embed the gallery |
| `CORVUS_PIXLSTASH_WORKSPACE_ORIGIN` | Optional MediaServer shell origin, included in the frame origins above. Configure the PixlStash workspace section’s `loginUrl` as `/auth/login` on the catalog origin. An anonymous iframe requests top-level login from its parent. The shell accepts `workspace.login` only from its active catalog frame and exact catalog origin. The BFF binds the validated shell return route, library and optional attempt to the OIDC transaction. Direct visits return to the local gallery or selected set. |

```sh
python -m pixlstash.corvus.app --state-dir /srv/pixlstash/server --vault /srv/pixlstash/device-vault --port 9538
```

Run one process per vault. Route the browser to the restricted entry point on its own origin or through the host BFF. The BFF checks its local session, replaces incoming credentials with the short-lived exchanged user Bearer and proxies the HTML, assets and API on the expected paths. A local PixlStash browser login uses an opaque Secure, HttpOnly, SameSite=Lax cookie. State, nonce, PKCE verifier and access tokens stay in process memory. Session duration is bounded by the exchanged token lifetime (up to 15 minutes). Configure signed Keycloak back-channel logout with session IDs. Keep callback query strings out of reverse-proxy logs.

User mutations require an allowed Origin and `X-Corvus-CSRF: 1`. Each catalog read or personal edit fetches `GET /v1/access/catalog` from MediaWorker with the verified user token. The response contains `libraries[{libraryId}]` and `assets[{assetId,libraryId,vaultUuid,pictureId,version}]`. An unavailable or malformed decision closes data access. Visibility requires a current grant, matching version, committed publication and device-set membership. Local owner credentials and pre-existing unmapped pictures grant no device access. Map legacy ownership explicitly through the host's trusted device registration and Worker publication.

## Browser and SDK

| URL or parameter | Behavior |
| --- | --- |
| `/`, `/set/{id}` | All authorized pictures or a device/personal collection. Opening a set checks current access and personal ownership before returning HTML. |
| `/workflows`, `/models` | The stock workflow library and model shelf. An optional decimal `set_id` preserves the selected collection. |
| `workspaceLibraryId=<UUID>` | Limits the gallery to that Worker library. |
| `attemptRef`, `filters` | An attempt requires its library. Supply PLM filters as a URL-encoded JSON object. The BFF intersects the current catalog decision with the paged Worker assets for that library and attempt, or workspace assets for global filters. Counts, search, metadata, thumbnails and originals use the same intersection. |
| `assetId=<Worker UUID>` | Opens the native Lightbox after validating the published picture against the selected set and scope. |
| `readonly=1` | Hides personal editing controls. |
| `embed=1&parentOrigin=<origin>` | Enables SDK actions for the exact registered frame parent. Select sends `{type:"media.select",assetId}` after rechecking the picture. Close sends `{type:"media.close"}`. The host checks both event origin and source window. |

The PixlStash BFF requests the optional `media:manage` scope for the signed-in user. Worker returns `editableLibraryIds` alongside the visible publications in `GET /v1/access/catalog`. The catalog intersects those IDs with the current view and token scope. `GET /api/v1/session` reports the resulting library grants to the UI. With `readonly=1` the writable set is empty. Operator changes to shared picture fields, workflows and models require the affected library grant on each write.

In **Global** → **All Pictures**, **Import** lets an operator choose an editable destination library for JPEG or PNG files. The client streams each file to `POST /api/v1/native/pictures/import?workspaceLibraryId=…&title=…` using its MIME type and a per-file `Idempotency-Key`. Poll `GET /api/v1/native/pictures/import/{assetId}` in the same context for the receipt. `DELETE /api/v1/native/pictures/{pictureId}` removes a published material through Worker. Both operations use the signed-in user's view and manage grants.

The selection bar edits tags, scores and set membership for the selected pictures. Picture scores and hearts belong to the picture in its library. Tags and user-created sets are personal. **New set** accepts a name, description, icon and colour. MediaWorker owns the device set and publication tags. Workflows and Models support scoped metadata edits and keep their favourites by issuer and subject.

For the workspace iframe, pass `returnTo` with the complete shell URL. Anonymous frames send `workspace.login` to their registered parent. The shell opens `/auth/login?returnTo=…` on the catalog origin. The code flow returns to the configured shell’s `/workspace/pixlstash` with its optional `libraryId`, `attemptRef`, `assetId`, `filters` and `readonly`. For a standalone SDK login tab, use `/auth/login?return_to=…` with the URL-encoded local gallery path and query.

The gallery reports an authorized personal set to the active workspace parent as `{type:"pixlstash.collection",libraryId,setId}`. The set ID is an exact decimal string. A device set or All media sends `setId: null`. All media in a global workspace sends `libraryId: null`. The shell records the selection in its current history entry. Browser Back reopens it through the same subject and library checks.

The restricted app exposes no stock admin, token creation, shared exports, MCP or unfiltered event stream. The embedded host must close its frame on logout. Pin the registered vault UUID at restore, replay Worker ACL revocations and deletion versions, then resume publication. Keep current `logout.db` and Pinterest consent state outside rollback of hub and vault snapshots. If the continuity of Pinterest state cannot be established, take the service offline, discard restored Pinterest credentials and require fresh consent before enabling the source.

## Workflows, Models and the editor

The full workspace embeds PixlStash with `embed=1`, its registered `parentOrigin` and a validated `returnTo` for `/workspace/pixlstash`. The device BFF marks this frame so all three native tabs are available. SDK pickers stay on Media. Workflows and Models also open directly on the catalog origin.

The full workspace frame requests the shell theme on mount with `{type:"pixlstash.theme.request"}`. Its registered parent answers and publishes changes with `{type:"workspace.theme",mode:"light"|"dark"}`. The frame verifies the sender window and origin and applies the native palette in memory. Standalone and picker windows use the catalog’s own theme setting.

Workflow cards are scoped to published source pictures. The model shelf reads the dedicated PixlStash hub and shows models referenced by visible pictures or assigned to accessible sets. Published sources, library access and the active attempt constrain those reads.

PixlStash uses its existing `media:view` session to resolve the picture, collection and attempt. The full workspace frame asks its registered parent for `{type:"pixlstash.editor.describe",requestId,libraryId,assetId}`. The shell checks the operator's current access with `GET /v1/workspace?section=comfyui&libraryId=…&assetId=…` and the active attempt. It replies with `{type:"workspace.editor.description",requestId,libraryId,assetId,editorWorkflow}`. Both sides verify the origin and window. A matching reply contains the installed workflow description or `null`.

Lightbox **Edit** sends `{type:"pixlstash.edit",libraryId,assetId}` after an explicit click. Opening a Workflows card also supplies its `workflowId` and `graphRef`. The installed image workflow has ID `worker:source-frame`. For a published MP4 the Lightbox plays the scoped original. **Open video in ComfyUI** selects the entire video and requires `worker:source-video`. **Open this frame in ComfyUI** pauses playback and adds the displayed frame time as integer `frameTimeMs`. Worker resolves that position on the same source. Workflow card selections use `workflowId` and `graphRef` without a time. An embedded PNG prompt without a hub entry has ID `embedded:<sha256>`. Distinct runnable variants of a stock workflow group use `<stock-id>@<sha256>`. The reference hashes the canonical UTF-8 API prompt, including its node IDs, inputs and links.

The editor BFF authenticates the operator and reads a selected historical prompt from `GET /api/v1/native/workflows/{workflowId}/editor-graph` with `workspaceLibraryId`, `assetId`, `graphRef` and optional `attemptRef`. The response binds the canonical `graphJson` string to those identifiers. Compatible prompts use the isolated picture loader, supported image operations and output nodes. The editor verifies the reference and starts the session with its own CSRF check. Picture Saver publishes the derived PNG in the source library and attempt with `MediaWorker.sourceAssetId`. The shell reopens it by UUID.

## Publication API

Paths below start with `/api/v1`. Worker sends the vault-bound Bearer and `X-Corvus-Library-Id` on every call.

| Request | Result |
| --- | --- |
| `POST /picture_sets` with `{name}` | Creates or renames the device set. Returns stable `picture_set.id`, `libraryId`, `vaultUuid`. |
| `POST /pictures/import` with multipart `file` and `Idempotency-Key: <assetId>` | Accepts JPEG or PNG. Returns durable `task_id`. Each asset has its own card even for identical bytes. |
| `POST /pictures/import` with multipart `video`, `file` and the same headers | For a video reference, `video` is JSON with `contentType:"video/mp4"`, `title`, `sha256`, `sizeBytes`, `width`, `height`. The digest and geometry describe the complete Worker asset. Supply a JPEG/PNG poster as `file`. The vault stores its WebP thumbnail. |
| `GET /pictures/import/status?task_id=…` | A completed single-file result includes `picture_id` and SHA-256. Restart preserves the result. |
| `POST /picture_sets/{id}/members` with `{picture_ids}`, `POST /pictures/{id}/tags` with `{tag}` | Stages verified device membership and a service tag. |
| `PUT /corvus/publications/{assetId}` | Takes `{libraryId,version,state}`, optionally `tags` and `attributes[{source,key,values}]`. State `published` makes a committed member eligible for Worker-authorized reads. State `deleted` records a terminal tombstone and removes original and thumbnail. |

Identical retries preserve the result. Conflicting inputs and stale versions receive 409. Pending images stay hidden. A terminal tombstone also wins if import arrives later. On opening the vault, the publisher removes abandoned files from its own object directory. Versioned updates leave personal annotations intact.

For video, Worker publishes a complete asset authorized for that library and context. An archive interval with narrower permissions needs its own scoped asset. On each original or Range request, the catalog checks visibility and streams `/v1/libraries/{libraryId}/assets/{assetId}/content` from Worker with the current viewer’s bearer and active attempt and filters. It checks the response against the published digest and size. The original stays in Worker.

The optional personal Pinterest source has its own authorization, scopes, encrypted connection state and release check. [Pinterest setup and acceptance](corvus-pinterest.md)

## Upgrade and rollback

Configure the role-bound OIDC scopes first, then deploy the Worker granting `editableLibraryIds` and serving the scoped material routes, then PixlStash. Revisions `0149_corvus_catalog_fields` and `0150_corvus_inventory_favourites` add the library-scoped fields and personal workflow/model favourites. Take a coordinated backup of the hub, vault and service state before replacing the catalog package.

To return to the `0148_corvus_catalog` release, stop the device catalog and run this command **with the package that supplies the rollback tool**. Use the existing state directory, vault path and registered UUID from that deployment.

```sh
python -m pixlstash.corvus.rollback --state-dir "$state_dir" --vault "$vault_path" --vault-uuid "$vault_uuid"
```

Start the 0148 package only after the command succeeds. It can continue serving and updating the compatible records. The tool takes the catalog writer lock and verifies the registered vault on the migration connection. In a single transaction Alembic renames the two added tables to `corvus_rollback_catalog_field` and `corvus_rollback_inventory_favourite` when present, and downgrades the schema. Repeating the command at 0148 is safe. To upgrade again, open the same vault with the package that supplies this tool or a compatible later version. Its migrations restore the archived rows. Keep the standard version and fingerprint checks enabled throughout.

## Checks

```sh
(cd frontend && npm run build && npm test -- src/corvus)
python -m pytest -q tests/test_corvus_*.py
```

The fork workflow **Corvus device catalog** builds the frontend, verifies that authorized documents on all four routes serve the upstream entry module and initializes a fresh CPU vault.

The device gallery opens `/ws/updates` on its own origin with the catalog session cookie. The first message and subsequent changes to that user's Worker decision emit `{"type":"catalog.invalidate"}`. The gallery clears its cached view and reloads from the authorized REST endpoints. The server rechecks the session and scoped decision every five seconds. Access denial, expiry or a failed decision closes the connection. The browser clears the view on disconnection and reconnects through its session check.
