# My Pinterest boards

In the Corvus gallery, **Мои доски Pinterest** opens a personal source. Connect the account, approve read access in Pinterest, then return to the gallery. Only public boards owned by the connected account or shared with it as a collaborator appear. Pins link back to Pinterest and display the board owner when provided. Pages and thumbnails stay out of the device vault, search and exports.

## Enable the adapter

The consent link opens Pinterest in the current top-level tab. The workspace passes its registered `/workspace/pixlstash` route, library and optional attempt as `returnTo` on the catalog frame. The BFF validates this against `CORVUS_PIXLSTASH_WORKSPACE_ORIGIN` and binds it to the single-use consent state. On acceptance or denial, the shell reopens the same device and attempt with the Pinterest tab selected. A standalone visit returns directly to the catalog collection.

Set these variables on the PixlStash Corvus server. Keep the client secret and encryption key in server-side secret storage.

| Variable | Value |
| --- | --- |
| `CORVUS_PINTEREST_CLIENT_ID` | Registered Pinterest app ID |
| `CORVUS_PINTEREST_CLIENT_SECRET` | App secret |
| `CORVUS_PINTEREST_REDIRECT_URI` | Exact registered HTTPS URL ending in `/api/v1/pinterest/callback` on the origin hosting the user's PixlStash session |
| `CORVUS_PINTEREST_ENCRYPTION_KEY` | Persistent Fernet key generated with `cryptography.fernet.Fernet.generate_key()` |

The adapter requests `boards:read` and `pins:read`. It binds a single-use, ten-minute consent state to the current issuer, subject and session. The server keeps encrypted access and refresh tokens and consent versions in `<state-dir>/pinterest.db`. Keep the current consent database independent of vault snapshot rollbacks. If its continuity is unknown, start with an empty consent database and obtain fresh authorizations. Configure reverse proxies to omit query strings for OAuth callbacks.

The browser uses `/api/v1/pinterest/status`, `POST /consent`, `GET /callback`, `DELETE /connection`, `GET /boards` and `GET /boards/{id}/pins` under the same prefix. Supply the status response's `view` for mutations and page reads. Pin requests also require the board's `ticket`. Supply the previous page's `bookmark` for the next page. A `429` carries `Retry-After` in seconds. All requests require the current Corvus session. Browser mutations require the same-origin and CSRF checks of the Corvus server.

## Pinterest release acceptance

Confirm app approval and the registered callback in the Pinterest developer dashboard. Pinterest offers Trial for integration testing and recommends Standard for production rate limits. Verify the consent flow and display rules with a real account on its own public board and a public group board. [Access tiers](https://developers.pinterest.com/docs/key-concepts/access-tiers/) · [Developer guidelines](https://policy.pinterest.com/en/developer-guidelines) · [Board and pin schema](https://github.com/pinterest/api-description/blob/5c6c1fc9a6dbdee1df537f3f805f09262c496917/v5/openapi.yaml)

Disconnect deletes local credentials before requesting revocation of both tokens. Pinterest requires two-factor authentication on the app owner's account. A successful revoke response acknowledges the request. Verify that the revoked token fails a protected read or check its status in Pinterest's Token Debugger. The UI links to the user's connected-app settings if further action is needed. [OAuth and token revocation](https://developers.pinterest.com/docs/getting-started/set-up-authentication-and-authorization/) · [Manage connected apps](https://help.pinterest.com/en/article/connect-to-other-apps-with-pinterest)
