"""FastAPI authentication routes. Authlib owns the OIDC code/PKCE/nonce/JWT flow."""
from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path
from urllib.parse import urlencode, urlsplit

from authlib.integrations.starlette_client import OAuth
from fastapi import Depends, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from starlette.concurrency import run_in_threadpool

from .auth_store import AuthError, DEFAULT_SETTINGS, safe_next

LOG = logging.getLogger(__name__)
FLOW_COOKIE = "ps_oidc_flow"
ERROR_KEYS = {"oidc_failed", "no_access", "config_changed", "rate_limited"}


def production():
    return os.environ.get("STUDIO_PRODUCTION", "0") == "1"


def allow_http():
    return not production() and os.environ.get("OIDC_ALLOW_INSECURE_HTTP", "0") == "1"


def validate_url(value, *, callback=False):
    if not isinstance(value, str) or len(value) > 2048 or any(ord(c) <= 32 for c in value) or "\\" in value:
        raise AuthError("invalid_url")
    try:
        url = urlsplit(value)
        _ = url.port
    except ValueError:
        raise AuthError("invalid_url") from None
    if (not url.hostname or url.username or url.password or url.query or url.fragment
            or (url.scheme != "https" and not (allow_http() and url.scheme == "http"))):
        raise AuthError("invalid_url")
    if callback and url.path != "/auth/oidc/callback":
        raise AuthError("callback_path")
    return value


def validate_settings(payload, current):
    if not isinstance(payload, dict) or set(payload) - (set(DEFAULT_SETTINGS) | {"clear_client_secret"}):
        raise AuthError("invalid_input")
    cfg = {**current, **{k: v for k, v in payload.items() if k in DEFAULT_SETTINGS}}
    if cfg["login_mode"] not in ("local", "both", "oidc"):
        raise AuthError("invalid_input")
    for key in ("auto_redirect", "auto_provision"):
        if type(cfg[key]) is not bool:
            raise AuthError("invalid_input")
    if "clear_client_secret" in payload and type(payload["clear_client_secret"]) is not bool:
        raise AuthError("invalid_input")
    # Blank secret means unchanged, never return it to the browser.
    if not payload.get("client_secret"):
        cfg["client_secret"] = current["client_secret"]
    if payload.get("clear_client_secret"):
        cfg["client_secret"] = ""
    for key in ("provider_name", "issuer", "client_id", "client_secret", "redirect_uri", "scopes", "groups_claim", "token_endpoint_auth_method"):
        if not isinstance(cfg[key], str) or len(cfg[key]) > (4096 if key == "client_secret" else 2048):
            raise AuthError("invalid_input")
        if key != "client_secret":
            cfg[key] = cfg[key].strip()
    if not 1 <= len(cfg["provider_name"]) <= 80 or not 1 <= len(cfg["groups_claim"]) <= 100:
        raise AuthError("invalid_input")
    if cfg["token_endpoint_auth_method"] not in ("client_secret_basic", "client_secret_post"):
        raise AuthError("invalid_input")
    if "openid" not in cfg["scopes"].split() or "offline_access" in cfg["scopes"].split():
        raise AuthError("invalid_scopes")
    if cfg["issuer"]:
        validate_url(cfg["issuer"])
    if cfg["redirect_uri"]:
        validate_url(cfg["redirect_uri"], callback=True)
        allowed = {s.strip().rstrip("/") for s in os.environ.get("STUDIO_ALLOWED_ORIGINS", "").split(",") if s.strip()}
        if allowed and origin(cfg["redirect_uri"]) not in allowed:
            raise AuthError("origin_mismatch")
    if cfg["login_mode"] != "local" and not all(cfg[k] for k in ("issuer", "client_id", "redirect_uri")):
        raise AuthError("incomplete")
    if cfg["login_mode"] != "local" and not (os.environ.get("OIDC_CLIENT_SECRET") or cfg["client_secret"]):
        raise AuthError("incomplete")
    if cfg["auto_redirect"] and cfg["login_mode"] == "local":
        raise AuthError("invalid_input")
    return cfg


def origin(url):
    parsed = urlsplit(str(url))
    return parsed.scheme + "://" + parsed.netloc


def same_origin(request):
    supplied = request.headers.get("origin")
    allowed = {s.strip().rstrip("/") for s in os.environ.get("STUDIO_ALLOWED_ORIGINS", "").split(",") if s.strip()}
    if not supplied or supplied == "null" or supplied != origin(request.url) or (allowed and supplied not in allowed) or (production() and not allowed):
        raise HTTPException(403, "ux.auth_origin_mismatch")
    if request.headers.get("sec-fetch-site") not in (None, "same-origin", "none"):
        raise HTTPException(403, "ux.auth_origin_mismatch")


async def body_json(request):
    same_origin(request)
    if request.headers.get("content-type", "").split(";")[0] != "application/json":
        raise HTTPException(415, "ux.auth_invalid_input")
    body = await limited_body(request)
    try:
        value = json.loads(body)
    except (ValueError, UnicodeError):
        raise HTTPException(400, "ux.auth_invalid_input") from None
    if not isinstance(value, dict):
        raise HTTPException(400, "ux.auth_invalid_input")
    return value


async def limited_body(request):
    data = bytearray()
    async for chunk in request.stream():
        data.extend(chunk)
        if len(data) > 16384:
            raise HTTPException(413, "ux.auth_invalid_input")
    request._body = bytes(data)
    return request._body


class OidcQueryLogRedactor:
    """Keep callback codes/state and sign-in next targets out of ASGI access logs."""
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http" or scope.get("path") not in ("/auth/oidc/start", "/auth/oidc/callback"):
            return await self.app(scope, receive, send)
        downstream_scope = dict(scope)

        async def send_without_query(message):
            if message.get("type") == "http.response.start":
                # Uvicorn logs the original scope after the response completes.
                # The router keeps its separate copy with the real query intact.
                scope["query_string"] = b""
            await send(message)

        return await self.app(downstream_scope, receive, send_without_query)


def install(context):
    app, store = context["app"], context["AUTH"]
    app.add_middleware(OidcQueryLogRedactor)
    cookie, lifetime = context["COOKIE_NAME"], context["SESSION_MAX_AGE"]
    require_admin = context["require_admin"]

    def api_admin(request: Request):
        user = store.session_user(request.cookies.get(cookie, ""))
        if not user:
            raise HTTPException(401, "ux.auth_sign_in")
        if user["role"] != "admin":
            raise HTTPException(403, "ux.auth_admin_required")
        return user

    # Limit simultaneous expensive Argon2 work per process.
    password_slots = asyncio.Semaphore(4)

    @app.exception_handler(AuthError)
    async def auth_error(request, exc):
        return JSONResponse({"ok": False, "detail": exc.key, "error": exc.key}, status_code=exc.status,
                            headers={"Cache-Control": "no-store"})

    def recovery(request):
        return os.environ.get("AUTH_RECOVERY_LOCAL_LOGIN", "0") == "1" and request.query_params.get("local") == "1"

    def secure(request):
        return production() or request.url.scheme == "https"

    def set_session(response, request, token):
        response.set_cookie(cookie, token, max_age=lifetime, httponly=True,
                            secure=secure(request), samesite="lax", path="/")
        response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "no-referrer"

    def rate(request, label, maximum=10):
        ip = request.client.host if request.client else "unknown"
        if not store.allow_attempt(label + ":" + ip, maximum=maximum):
            raise AuthError("rate_limited", 429)

    async def oidc_client(cfg):
        cfg = store.effective_settings(cfg)
        if not all(cfg[k] for k in ("issuer", "client_id", "client_secret", "redirect_uri")):
            raise AuthError("incomplete")
        validate_url(cfg["issuer"])
        validate_url(cfg["redirect_uri"], callback=True)
        oauth = OAuth()
        client = oauth.register(
            "studio", client_id=cfg["client_id"], client_secret=cfg["client_secret"],
            server_metadata_url=cfg["issuer"].rstrip("/") + "/.well-known/openid-configuration",
            client_kwargs={"scope": cfg["scopes"], "code_challenge_method": "S256",
                           "token_endpoint_auth_method": cfg["token_endpoint_auth_method"],
                           "timeout": 10.0, "follow_redirects": False},
        )
        metadata = await client.load_server_metadata()
        if metadata.get("issuer") != cfg["issuer"]:
            raise AuthError("issuer_mismatch")
        for key in ("authorization_endpoint", "token_endpoint", "jwks_uri"):
            validate_url(metadata.get(key))
        if metadata.get("userinfo_endpoint"):
            validate_url(metadata["userinfo_endpoint"])
        # Fail closed if S256 is explicitly unsupported. Some IdPs omit this field.
        if "code_challenge_methods_supported" in metadata and "S256" not in metadata["code_challenge_methods_supported"]:
            raise AuthError("pkce_required")
        algorithms = [a for a in metadata.get("id_token_signing_alg_values_supported", ["RS256"])
                      if a in {"RS256", "RS384", "RS512", "PS256", "PS384", "PS512", "ES256", "ES384", "ES512", "EdDSA"}]
        if not algorithms:
            raise AuthError("oidc_failed")
        client.server_metadata["id_token_signing_alg_values_supported"] = algorithms
        return client, metadata

    @app.get("/auth/assets/{asset}", include_in_schema=False)
    def auth_asset(asset: str):
        if asset not in ("auth-admin.js", "auth-login.js"):
            raise HTTPException(404)
        return FileResponse(Path(__file__).parent / asset, media_type="application/javascript",
                            headers={"Cache-Control": "no-cache"})

    @app.get("/login")
    def login_page(request: Request):
        cfg = store.settings()
        manual = request.query_params.get("manual") == "1" or recovery(request)
        error = request.query_params.get("error", "")
        error = error if error in ERROR_KEYS else ""
        target = safe_next(request.query_params.get("next", "/"))
        if (cfg["login_mode"] == "oidc" or (cfg["login_mode"] == "both" and cfg["auto_redirect"])) and not manual and not error:
            return RedirectResponse("/auth/oidc/start?" + urlencode({"next": target}), status_code=303,
                                    headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})
        response = context["_render_page"]("login.html")
        options = {"local": cfg["login_mode"] in ("local", "both") or recovery(request),
                   "oidc": cfg["login_mode"] != "local", "provider": cfg["provider_name"],
                   "next": target, "recovery": recovery(request), "error": "ux.auth_" + error if error else ""}
        html = response.body.decode().replace("<!--AUTH_OPTIONS-->", '<script id="auth-options" type="application/json">' + context["_script_json"](options) + '</script>')
        return HTMLResponse(html, headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})

    @app.post("/login")
    async def login(request: Request):
        same_origin(request)
        rate(request, "password")
        cfg = store.settings()
        if cfg["login_mode"] == "oidc" and not recovery(request):
            raise AuthError("local_disabled", 403)
        await limited_body(request)
        try:
            form = await request.form()
            name, password = form.get("username", ""), form.get("password", "")
            if not isinstance(name, str) or not isinstance(password, str):
                raise ValueError()
        except Exception:
            raise AuthError("invalid_input") from None
        if not store.allow_attempt("username:" + name.strip().lower(), maximum=20):
            raise AuthError("rate_limited", 429)
        async with password_slots:
            result = await run_in_threadpool(store.authenticate_local, name, password, lifetime,
                                             recovery(request))
        if not result:
            raise AuthError("invalid_credentials", 401)
        uid, token = result
        previous = request.cookies.get(cookie)
        if previous:
            store.revoke_session(previous)
        user = store.session_user(token)
        if not user:
            raise AuthError("invalid_credentials", 401)
        response = JSONResponse({"ok": True, "role": user["role"], "redirect": safe_next(str(form.get("next", "/")))})
        set_session(response, request, token)
        return response

    @app.post("/logout")
    def logout(request: Request):
        same_origin(request)
        store.revoke_session(request.cookies.get(cookie, ""))
        store.pop_flow(request.cookies.get(FLOW_COOKIE, ""))
        response = JSONResponse({"ok": True, "redirect": "/login?manual=1"}, headers={"Cache-Control": "no-store"})
        response.delete_cookie(cookie, path="/", secure=secure(request), httponly=True, samesite="lax")
        response.delete_cookie(FLOW_COOKIE, path="/auth/oidc", secure=secure(request), httponly=True, samesite="lax")
        return response

    def oidc_error(request, key="oidc_failed"):
        if key not in ERROR_KEYS:
            key = "oidc_failed"
        response = RedirectResponse("/login?manual=1&error=" + key, status_code=303,
                                    headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})
        response.delete_cookie(FLOW_COOKIE, path="/auth/oidc", secure=secure(request), httponly=True, samesite="lax")
        return response

    @app.get("/auth/oidc/start")
    async def oidc_start(request: Request):
        try:
            rate(request, "oidc", maximum=20)
            cfg = store.settings()
            if cfg["login_mode"] == "local":
                # Administrators can test an IdP before enabling it for everyone.
                require_admin(request.cookies.get(cookie))
            if origin(cfg["redirect_uri"]) != origin(request.url):
                raise AuthError("origin_mismatch")
            client, metadata = await oidc_client(cfg)
            # An isolated Request keeps transient Authlib state out of any cookie
            # SessionMiddleware installed elsewhere in the application.
            oidc_request = Request({**request.scope, "session": {}}, receive=request.receive)
            response = await client.authorize_redirect(oidc_request, cfg["redirect_uri"],
                                                       ui_locales=context["_global_locale"]())
            flow = store.store_flow({"session": oidc_request.session,
                                     "next": safe_next(request.query_params.get("next", "/")),
                                     "fingerprint": store.fingerprint(cfg)})
            old_flow = request.cookies.get(FLOW_COOKIE)
            if old_flow:
                store.pop_flow(old_flow)
            response.set_cookie(FLOW_COOKIE, flow, max_age=600, httponly=True,
                                secure=secure(request), samesite="lax", path="/auth/oidc")
            response.headers.update({"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})
            return response
        except HTTPException:
            raise
        except Exception as exc:
            # Do not log URLs, OAuth codes, tokens, secrets or full provider responses.
            LOG.warning("OIDC start failed (%s)", type(exc).__name__)
            return oidc_error(request, "rate_limited" if isinstance(exc, AuthError) and exc.status == 429 else "oidc_failed")

    @app.get("/auth/oidc/callback")
    async def oidc_callback(request: Request):
        try:
            rate(request, "oidc-callback", maximum=30)
            flow = store.pop_flow(request.cookies.get(FLOW_COOKIE, ""))
            if not flow:
                raise AuthError("oidc_failed", 401)
            cfg = store.settings()
            if flow["fingerprint"] != store.fingerprint(cfg) or origin(cfg["redirect_uri"]) != origin(request.url):
                raise AuthError("config_changed", 409)
            oidc_request = Request({**request.scope, "session": flow["session"]}, receive=request.receive)
            client, metadata = await oidc_client(cfg)
            state_data = await client.framework.get_state_data(oidc_request.session, request.query_params.get("state"))
            nonce = state_data.get("nonce") if state_data else None
            if not nonce:
                raise AuthError("oidc_failed", 401)
            token = await client.authorize_access_token(oidc_request, leeway=30, claims_options={
                "iss": {"essential": True, "value": cfg["issuer"]},
                "sub": {"essential": True}, "aud": {"essential": True}, "exp": {"essential": True},
                "nonce": {"essential": True, "value": nonce},
            })
            # userinfo here is Authlib's validated ID-token claims, not an unverified decode.
            claims = token.get("userinfo")
            if not token.get("id_token") or not claims or not claims.get("sub") or claims.get("iss") != cfg["issuer"]:
                raise AuthError("oidc_failed", 401)
            subject = claims["sub"]
            if metadata.get("userinfo_endpoint"):
                # Authelia may return groups only from the UserInfo endpoint.
                profile = await client.userinfo(token=token)
                if profile.get("sub") != subject:
                    raise AuthError("oidc_failed", 401)
                # Prefer UserInfo values when present; preserve validated ID-token claims otherwise.
                merged_claims = dict(claims)
                merged_claims.update(dict(profile))
                claims = merged_claims
            uid = store.oidc_identity(cfg["issuer"], subject, dict(claims), flow["fingerprint"])
            session = store.create_session(uid, lifetime, expected_fingerprint=flow["fingerprint"])
            previous = request.cookies.get(cookie)
            if previous:
                store.revoke_session(previous)
            response = RedirectResponse(safe_next(flow.get("next")), status_code=303)
            set_session(response, request, session)
            response.delete_cookie(FLOW_COOKIE, path="/auth/oidc", secure=secure(request), httponly=True, samesite="lax")
            return response
        except Exception as exc:
            LOG.warning("OIDC callback failed (%s)", type(exc).__name__)
            key = exc.key.removeprefix("ux.auth_") if isinstance(exc, AuthError) else "oidc_failed"
            return oidc_error(request, key)

    @app.get("/me")
    def whoami(request: Request):
        user = store.session_user(request.cookies.get(cookie, ""))
        if not user:
            raise HTTPException(401, "ux.auth_sign_in")
        return {"ok": True, **user}

    @app.get("/admin/auth", dependencies=[Depends(api_admin)])
    def state(request: Request):
        return JSONResponse({"ok": True, **store.public_state(), "current_user": store.session_user(request.cookies.get(cookie, ""))["id"]},
                            headers={"Cache-Control": "no-store"})

    @app.put("/admin/auth/settings", dependencies=[Depends(api_admin)])
    async def settings(request: Request):
        current = store.settings()
        cfg = validate_settings(await body_json(request), current)
        # A local policy edit never needs a network roundtrip to the issuer.
        if cfg["login_mode"] != "local" and (current['login_mode']=='local' or store.provider_changed(current,cfg)):
            try:
                await oidc_client(cfg)
            except AuthError:
                raise
            except Exception:
                raise AuthError("discovery_failed", 422) from None
        store.save_settings(cfg, expected=current)
        return {"ok": True, "reauth": not bool(store.session_user(request.cookies.get(cookie,"")))}

    @app.post("/admin/auth/users", dependencies=[Depends(api_admin)])
    async def create_user(request: Request):
        payload = await body_json(request)
        async with password_slots:
            uid = await run_in_threadpool(store.save_user, payload)
        return {"ok": True, "id": uid}

    @app.put("/admin/auth/users/{uid}", dependencies=[Depends(api_admin)])
    async def update_user(uid: str, request: Request):
        payload = await body_json(request)
        async with password_slots:
            await run_in_threadpool(store.save_user, payload, uid)
        return {"ok": True}

    @app.delete("/admin/auth/users/{uid}", dependencies=[Depends(api_admin)])
    async def delete_user(uid: str, request: Request):
        same_origin(request)
        store.delete_user(uid)
        return {"ok": True}

    @app.post("/admin/auth/users/{uid}/revoke", dependencies=[Depends(api_admin)])
    async def revoke_user(uid: str, request: Request):
        same_origin(request)
        store.revoke_user(uid)
        return {"ok": True}

    @app.post("/admin/auth/groups", dependencies=[Depends(api_admin)])
    async def create_group(request: Request):
        return {"ok": True, "id": store.save_group(await body_json(request))}

    @app.put("/admin/auth/groups/{gid}", dependencies=[Depends(api_admin)])
    async def update_group(gid: str, request: Request):
        store.save_group(await body_json(request), gid)
        return {"ok": True}

    @app.delete("/admin/auth/groups/{gid}", dependencies=[Depends(api_admin)])
    async def delete_group(gid: str, request: Request):
        same_origin(request)
        store.delete_group(gid)
        return {"ok": True}

    @app.post("/admin/password", dependencies=[Depends(api_admin)])
    async def obsolete_password_endpoint(request: Request):
        same_origin(request)
        # Role-wide passwords no longer exist; fail explicitly rather than silently changing a user.
        raise HTTPException(410, "ux.auth_use_users")

    return {"store": store, "oidc_client": oidc_client}
