"""Meta OAuth onboarding routes for WhatsApp Business connection."""

from __future__ import annotations

import html
import logging
import re
from dataclasses import dataclass
from os import getenv
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import httpx
from dotenv import dotenv_values
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from app.core.config import Settings, get_settings
from app.core.logging import redact_string

logger = logging.getLogger(__name__)

router = APIRouter(tags=["connect"])

DEFAULT_REDIRECT_URI = "https://ziva-dev.kushlav.tech/connect/callback"
DEFAULT_GRAPH_VERSION = "v25.0"
OAUTH_SCOPES = "business_management,whatsapp_business_management,whatsapp_business_messaging"

_GRAPH_VERSION_RE = re.compile(r"^v\d+(?:\.\d+)?$")
_SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}


@dataclass(slots=True, frozen=True)
class _MetaOAuthConfig:
    app_id: str
    app_secret: str
    redirect_uri: str
    graph_version: str
    timeout_seconds: float


def _read_setting_value(
    key: str,
    dotenv_map: dict[str, str | None],
    *,
    fallback: str = "",
) -> str:
    env_val = getenv(key)
    if env_val is not None and env_val.strip():
        return env_val.strip()
    file_val = dotenv_map.get(key)
    if file_val is not None and file_val.strip():
        return file_val.strip()
    return fallback


def _get_oauth_config(request: Request) -> _MetaOAuthConfig:
    app_settings = getattr(request.app.state, "settings", None)
    cfg: Settings = app_settings if isinstance(app_settings, Settings) else get_settings()

    dotenv_map: dict[str, str | None] = {}
    if not cfg.is_test:
        env_path = Path(".env")
        if env_path.is_file():
            dotenv_map = dotenv_values(env_path)

    app_id = _read_setting_value("META_APP_ID", dotenv_map)
    app_secret = _read_setting_value(
        "META_APP_SECRET",
        dotenv_map,
        fallback=cfg.meta_app_secret.strip(),
    )
    redirect_uri = _read_setting_value(
        "META_REDIRECT_URI",
        dotenv_map,
        fallback=DEFAULT_REDIRECT_URI,
    )
    raw_version = _read_setting_value(
        "META_GRAPH_VERSION",
        dotenv_map,
        fallback=DEFAULT_GRAPH_VERSION,
    ).strip("/")
    graph_version = (
        raw_version if _GRAPH_VERSION_RE.fullmatch(raw_version) else DEFAULT_GRAPH_VERSION
    )

    return _MetaOAuthConfig(
        app_id=app_id,
        app_secret=app_secret,
        redirect_uri=redirect_uri,
        graph_version=graph_version,
        timeout_seconds=cfg.meta_http_timeout_seconds,
    )


def _render_page(title: str, body_html: str) -> str:
    safe_title = html.escape(title, quote=True)
    return (
        "<!doctype html>\n"
        '<html lang="en">\n'
        "<head>\n"
        '  <meta charset="utf-8">\n'
        f"  <title>{safe_title}</title>\n"
        '  <meta name="viewport" content="width=device-width, initial-scale=1">\n'
        '  <link rel="preconnect" href="https://fonts.googleapis.com">\n'
        '  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>\n'
        '  <link href="https://fonts.googleapis.com/css2?family=EB+Garamond:wght@500;600'
        '&family=Inter:wght@400;500;600&display=swap" rel="stylesheet">\n'
        "  <style>\n"
        "    *, *::before, *::after { box-sizing: border-box; }\n"
        "    body {\n"
        "      margin: 0;\n"
        "      min-height: 100vh;\n"
        "      display: flex;\n"
        "      flex-direction: column;\n"
        "      align-items: center;\n"
        "      justify-content: center;\n"
        "      padding: 32px 20px;\n"
        "      background: #FAF8F3;\n"
        "      color: #1A1A1A;\n"
        '      font-family: "Inter", system-ui, -apple-system, sans-serif;\n'
        "      line-height: 1.6;\n"
        "      -webkit-font-smoothing: antialiased;\n"
        "    }\n"
        "    .card {\n"
        "      width: 100%;\n"
        "      max-width: 480px;\n"
        "      background: #FFFCFA;\n"
        "      border: 1px solid #E5E0D5;\n"
        "      border-radius: 12px;\n"
        "      padding: 36px 32px;\n"
        "    }\n"
        "    .wordmark {\n"
        '      font-family: "EB Garamond", Georgia, serif;\n'
        "      font-size: 32px;\n"
        "      font-weight: 600;\n"
        "      letter-spacing: -0.01em;\n"
        "      line-height: 1.1;\n"
        "      margin: 0 0 20px;\n"
        "      color: #1A1A1A;\n"
        "    }\n"
        "    h1 {\n"
        "      font-size: 20px;\n"
        "      font-weight: 600;\n"
        "      letter-spacing: -0.01em;\n"
        "      line-height: 1.3;\n"
        "      margin: 0 0 10px;\n"
        "      color: #1A1A1A;\n"
        "    }\n"
        "    p {\n"
        "      margin: 0 0 18px;\n"
        "      font-size: 14px;\n"
        "      color: #44403C;\n"
        "    }\n"
        "    .permissions {\n"
        "      margin: 0 0 24px;\n"
        "      padding: 14px 16px;\n"
        "      background: #FAF8F3;\n"
        "      border: 1px solid #E5E0D5;\n"
        "      border-radius: 8px;\n"
        "      font-size: 13px;\n"
        "      color: #44403C;\n"
        "    }\n"
        "    .permissions-title {\n"
        "      font-weight: 600;\n"
        "      color: #1A1A1A;\n"
        "      margin: 0 0 8px;\n"
        "      font-size: 13px;\n"
        "    }\n"
        "    .permissions ul {\n"
        "      margin: 0;\n"
        "      padding-left: 18px;\n"
        "    }\n"
        "    .permissions li { margin: 4px 0; }\n"
        "    .pill {\n"
        "      display: inline-block;\n"
        "      padding: 4px 10px;\n"
        "      border-radius: 999px;\n"
        "      font-size: 12px;\n"
        "      font-weight: 600;\n"
        "      letter-spacing: 0.01em;\n"
        "      margin-bottom: 14px;\n"
        "    }\n"
        "    .pill-connected {\n"
        "      background: #E8F3EC;\n"
        "      color: #1E5631;\n"
        "      border: 1px solid #C6DEC9;\n"
        "    }\n"
        "    .pill-error {\n"
        "      background: #FBECEB;\n"
        "      color: #7F1D1D;\n"
        "      border: 1px solid #EAC7C5;\n"
        "    }\n"
        "    .biz-list {\n"
        "      list-style: none;\n"
        "      margin: 0 0 24px;\n"
        "      padding: 0;\n"
        "      border: 1px solid #E5E0D5;\n"
        "      border-radius: 8px;\n"
        "      background: #FAF8F3;\n"
        "    }\n"
        "    .biz-item {\n"
        "      padding: 12px 14px;\n"
        "      display: flex;\n"
        "      flex-direction: column;\n"
        "      gap: 2px;\n"
        "    }\n"
        "    .biz-item + .biz-item { border-top: 1px solid #E5E0D5; }\n"
        "    .biz-name { font-size: 14px; font-weight: 600; color: #1A1A1A; }\n"
        "    .biz-id {\n"
        "      font-size: 13px;\n"
        "      color: #57534E;\n"
        "      font-variant-numeric: tabular-nums;\n"
        "    }\n"
        "    .btn {\n"
        "      display: inline-flex;\n"
        "      align-items: center;\n"
        "      justify-content: center;\n"
        "      width: 100%;\n"
        "      padding: 12px 18px;\n"
        "      border-radius: 8px;\n"
        "      border: 1px solid #1A1A1A;\n"
        "      background: #1A1A1A;\n"
        "      color: #FFFCFA;\n"
        "      font-size: 14px;\n"
        "      font-weight: 500;\n"
        "      text-decoration: none;\n"
        "      cursor: pointer;\n"
        "    }\n"
        "    .btn:hover { background: #333333; border-color: #333333; }\n"
        "    .btn-secondary {\n"
        "      background: #FFFCFA;\n"
        "      color: #1A1A1A;\n"
        "      border-color: #E5E0D5;\n"
        "    }\n"
        "    .btn-secondary:hover { background: #FAF8F3; border-color: #1A1A1A; }\n"
        "    .footer {\n"
        "      margin-top: 20px;\n"
        "      font-size: 12px;\n"
        "      color: #57534E;\n"
        "      text-align: center;\n"
        "    }\n"
        "    .footer a {\n"
        "      color: #1A1A1A;\n"
        "      text-decoration: underline;\n"
        "      text-underline-offset: 2px;\n"
        "    }\n"
        "  </style>\n"
        "</head>\n"
        "<body>\n"
        '  <main class="card">\n'
        '    <div class="wordmark">Ziva</div>\n'
        f"{body_html}\n"
        "  </main>\n"
        '  <footer class="footer">\n'
        "    Kushlav Technologies &middot; "
        '<a href="/privacy">Privacy Policy</a> &middot; '
        '<a href="mailto:hi@dhrupad.dev">hi@dhrupad.dev</a>\n'
        "  </footer>\n"
        "</body>\n"
        "</html>"
    )


def _render_error(message: str, *, status_code: int) -> HTMLResponse:
    safe_msg = html.escape(redact_string(message), quote=True)
    body_html = (
        '    <span class="pill pill-error">Connection Failed</span>\n'
        "    <h1>Could not connect your account</h1>\n"
        f"    <p>{safe_msg}</p>\n"
        '    <a class="btn" href="/connect">Try Again</a>'
    )
    return HTMLResponse(
        content=_render_page("Connection Error - Ziva", body_html),
        status_code=status_code,
        headers=_SECURITY_HEADERS,
    )


def _extract_meta_error(payload: Any, fallback: str) -> str:
    if isinstance(payload, dict):
        err = payload.get("error")
        if isinstance(err, dict):
            msg = err.get("message")
            if isinstance(msg, str) and msg.strip():
                return msg.strip()
    return fallback


def _safe_json(response: httpx.Response) -> Any:
    try:
        return response.json()
    except ValueError:
        return None


@router.get("/connect", include_in_schema=False)
async def connect_page() -> HTMLResponse:
    """Render the Meta WhatsApp Business OAuth onboarding page."""
    body_html = (
        "    <h1>Connect WhatsApp Business</h1>\n"
        "    <p>Link your Meta Business portfolio so Ziva can view your business assets "
        "and manage WhatsApp Cloud API messaging on your behalf.</p>\n"
        '    <div class="permissions">\n'
        '      <div class="permissions-title">Permissions requested</div>\n'
        "      <ul>\n"
        "        <li>Read your Meta Business portfolio name and ID</li>\n"
        "        <li>Manage connected WhatsApp Business accounts</li>\n"
        "        <li>Send and receive WhatsApp Business messages</li>\n"
        "      </ul>\n"
        "    </div>\n"
        '    <a class="btn" href="/connect/login">Connect with Facebook</a>'
    )
    return HTMLResponse(
        content=_render_page("Connect WhatsApp Business - Ziva", body_html),
        status_code=200,
        headers=_SECURITY_HEADERS,
    )


@router.get("/connect/login", include_in_schema=False)
async def connect_login(request: Request) -> Response:
    """Redirect the user to Meta's OAuth consent dialog."""
    cfg = _get_oauth_config(request)
    if not cfg.app_id:
        return _render_error(
            "Meta App ID is not configured on this server.",
            status_code=503,
        )

    params = {
        "client_id": cfg.app_id,
        "redirect_uri": cfg.redirect_uri,
        "scope": OAUTH_SCOPES,
        "response_type": "code",
    }
    oauth_url = f"https://www.facebook.com/{cfg.graph_version}/dialog/oauth?{urlencode(params)}"
    return RedirectResponse(url=oauth_url, status_code=302, headers=_SECURITY_HEADERS)


@router.get("/connect/callback", include_in_schema=False)
async def connect_callback(
    request: Request,
    code: str | None = None,
    error: str | None = None,
    error_description: str | None = None,
) -> HTMLResponse:
    """Exchange the Meta OAuth code and display connected business portfolios."""
    if error:
        reason = error_description.strip() if error_description else error.strip()
        return _render_error(reason or "Facebook authorization was cancelled.", status_code=400)

    clean_code = (code or "").strip()
    if not clean_code:
        return _render_error("Missing authorization code from Facebook.", status_code=400)

    cfg = _get_oauth_config(request)
    if not cfg.app_id or not cfg.app_secret:
        return _render_error(
            "Meta OAuth credentials are not configured on this server.",
            status_code=503,
        )

    token_url = f"https://graph.facebook.com/{cfg.graph_version}/oauth/access_token"
    businesses_url = f"https://graph.facebook.com/{cfg.graph_version}/me/businesses"

    try:
        async with httpx.AsyncClient(timeout=cfg.timeout_seconds) as client:
            token_resp = await client.get(
                token_url,
                params={
                    "client_id": cfg.app_id,
                    "redirect_uri": cfg.redirect_uri,
                    "client_secret": cfg.app_secret,
                    "code": clean_code,
                },
            )
            token_data = _safe_json(token_resp)
            if token_resp.status_code != 200:
                msg = _extract_meta_error(
                    token_data,
                    f"Meta token exchange failed (HTTP {token_resp.status_code}).",
                )
                return _render_error(msg, status_code=502)

            access_token = token_data.get("access_token") if isinstance(token_data, dict) else None
            if not isinstance(access_token, str) or not access_token.strip():
                return _render_error(
                    "Meta did not return an access token.",
                    status_code=502,
                )

            biz_resp = await client.get(
                businesses_url,
                params={"fields": "id,name"},
                headers={"Authorization": f"Bearer {access_token.strip()}"},
            )
            biz_data = _safe_json(biz_resp)
            if biz_resp.status_code != 200:
                msg = _extract_meta_error(
                    biz_data,
                    f"Could not fetch Meta Business portfolios (HTTP {biz_resp.status_code}).",
                )
                return _render_error(msg, status_code=502)
    except httpx.HTTPError:
        logger.warning("Meta OAuth HTTP request failed during /connect/callback")
        return _render_error(
            "Unable to reach Meta Graph API right now. Please try again.",
            status_code=502,
        )

    raw_items = biz_data.get("data") if isinstance(biz_data, dict) else None
    if not isinstance(raw_items, list):
        return _render_error(
            "Meta returned an unexpected business portfolio response.",
            status_code=502,
        )

    businesses: list[tuple[str, str]] = []
    for item in raw_items:
        if isinstance(item, dict):
            biz_id = str(item.get("id") or "").strip()
            biz_name = str(item.get("name") or "Unnamed Business").strip()
            if biz_id:
                businesses.append((biz_name, biz_id))

    if businesses:
        rows_html = "\n".join(
            '      <li class="biz-item">\n'
            f'        <span class="biz-name">{html.escape(name, quote=True)}</span>\n'
            f'        <span class="biz-id">Business ID: {html.escape(biz_id, quote=True)}</span>\n'
            "      </li>"
            for name, biz_id in businesses
        )
        list_html = f'    <ul class="biz-list">\n{rows_html}\n    </ul>\n'
        summary = "Your Meta Business portfolio is connected to Ziva."
    else:
        list_html = (
            '    <div class="permissions">'
            "No Meta Business portfolios were returned for this account."
            "</div>\n"
        )
        summary = "Authorization succeeded, but no Business portfolios were shared."

    body_html = (
        '    <span class="pill pill-connected">Connected</span>\n'
        "    <h1>Meta account connected</h1>\n"
        f"    <p>{summary}</p>\n"
        f"{list_html}"
        '    <a class="btn btn-secondary" href="/connect">Back to Connect</a>'
    )
    return HTMLResponse(
        content=_render_page("Connected - Ziva", body_html),
        status_code=200,
        headers=_SECURITY_HEADERS,
    )
