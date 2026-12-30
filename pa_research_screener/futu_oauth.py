"""Futu OpenAPI OAuth 2.1 + PKCE local authorization and automatic token refresh.

Stores tokens strictly outside the repository (default: ~/.futu/pa_research_oauth.json)
and requests read-only quote authorization (`quote:read`).
"""

from __future__ import annotations

import base64
from dataclasses import dataclass
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import secrets
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request
import webbrowser


DEFAULT_FUTU_WEBAPI_URL = "https://webapi.futunn.com"
DEFAULT_OAUTH_TOKEN_FILE = Path.home() / ".futu" / "pa_research_oauth.json"
DEFAULT_REDIRECT_PORT = 60355


def compute_pkce_challenge(code_verifier: str) -> str:
    """Compute RFC 7636 S256 code_challenge = BASE64URL-ENCODE(SHA256(verifier))."""
    digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def build_authorize_url(
    *,
    client_id: str,
    code_challenge: str,
    redirect_uri: str,
    state: str,
    base_url: str = DEFAULT_FUTU_WEBAPI_URL,
) -> str:
    query = urllib.parse.urlencode(
        {
            "client_id": client_id,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "state": state,
        }
    )
    return f"{base_url.rstrip('/')}/oauth2/authorize/confirm?{query}"


def register_oauth_client(
    *,
    redirect_uri: str,
    client_name: str = "PA Research Screener",
    base_url: str = DEFAULT_FUTU_WEBAPI_URL,
    timeout_sec: float = 15.0,
) -> dict[str, Any]:
    """Dynamically register a Public PKCE OAuth client at Futu OpenAPI."""
    url = f"{base_url.rstrip('/')}/oauth2/register"
    body = json.dumps(
        {
            "redirect_uris": [redirect_uri],
            "token_endpoint_auth_method": "none",
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "client_name": client_name,
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def exchange_authorization_code(
    *,
    client_id: str,
    code: str,
    redirect_uri: str,
    code_verifier: str,
    base_url: str = DEFAULT_FUTU_WEBAPI_URL,
    timeout_sec: float = 15.0,
) -> dict[str, Any]:
    """Exchange OAuth authorization code + PKCE verifier for access/refresh tokens."""
    url = f"{base_url.rstrip('/')}/oauth2/token"
    form = urllib.parse.urlencode(
        {
            "grant_type": "authorization_code",
            "code": code,
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "code_verifier": code_verifier,
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=form,
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def refresh_oauth_token(
    *,
    client_id: str,
    refresh_token: str,
    base_url: str = DEFAULT_FUTU_WEBAPI_URL,
    timeout_sec: float = 15.0,
) -> dict[str, Any]:
    """Refresh an expired Futu OAuth access_token without browser re-login."""
    url = f"{base_url.rstrip('/')}/oauth2/token"
    form = urllib.parse.urlencode(
        {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": client_id,
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=form,
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def save_token_store(path: Path, data: dict[str, Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return path


def load_token_store(path: Path = DEFAULT_OAUTH_TOKEN_FILE) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def get_valid_futu_access_token(
    token_path: str | Path | None = None,
    *,
    leeway_sec: int = 120,
) -> tuple[str | None, str]:
    """Return a valid Bearer access_token (auto-refreshing if near expiry) and its base_url."""
    resolved_path = Path(
        token_path or os.environ.get("FUTU_OAUTH_TOKEN_FILE") or DEFAULT_OAUTH_TOKEN_FILE
    ).expanduser()
    store = load_token_store(resolved_path)
    if not store:
        return None, DEFAULT_FUTU_WEBAPI_URL

    base_url = str(store.get("base_url") or DEFAULT_FUTU_WEBAPI_URL).strip()
    access_token = str(store.get("access_token") or "").strip()
    refresh_tok = str(store.get("refresh_token") or "").strip()
    client_id = str(store.get("client_id") or "").strip()
    expires_at = float(store.get("expires_at") or 0.0)

    if access_token and time.time() + leeway_sec < expires_at:
        return access_token, base_url

    if refresh_tok and client_id:
        refreshed = refresh_oauth_token(
            client_id=client_id,
            refresh_token=refresh_tok,
            base_url=base_url,
        )
        new_access = str(refreshed.get("access_token") or "").strip()
        if new_access:
            expires_in = int(refreshed.get("expires_in") or 7200)
            store["access_token"] = new_access
            store["expires_at"] = time.time() + expires_in
            if refreshed.get("refresh_token"):
                store["refresh_token"] = str(refreshed["refresh_token"]).strip()
            if refreshed.get("scope"):
                store["scope"] = str(refreshed["scope"]).strip()
            store["updated_at"] = int(time.time())
            save_token_store(resolved_path, store)
            return new_access, base_url

    return (access_token or None), base_url


@dataclass
class _CallbackState:
    expected_state: str
    code: str | None = None
    error: str | None = None
    done: bool = False


def run_interactive_oauth_login(
    *,
    port: int = DEFAULT_REDIRECT_PORT,
    base_url: str = DEFAULT_FUTU_WEBAPI_URL,
    token_path: Path = DEFAULT_OAUTH_TOKEN_FILE,
    open_browser: bool = True,
    timeout_sec: int = 300,
) -> dict[str, Any]:
    """Run local Futu OAuth 2.1 + PKCE authorization flow and persist tokens locally."""
    redirect_uri = f"http://localhost:{port}/callback"

    existing = load_token_store(token_path) or {}
    client_id = str(existing.get("client_id") or "").strip()
    if not client_id or existing.get("redirect_uri") != redirect_uri or existing.get("base_url") != base_url:
        reg = register_oauth_client(redirect_uri=redirect_uri, base_url=base_url)
        client_id = str(reg.get("client_id") or "").strip()
        if not client_id:
            raise RuntimeError(f"OAuth client registration failed: {reg}")

    code_verifier = secrets.token_urlsafe(48)
    code_challenge = compute_pkce_challenge(code_verifier)
    state = secrets.token_urlsafe(24)
    auth_url = build_authorize_url(
        client_id=client_id,
        code_challenge=code_challenge,
        redirect_uri=redirect_uri,
        state=state,
        base_url=base_url,
    )

    cb = _CallbackState(expected_state=state)

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path != "/callback":
                self.send_response(404)
                self.end_headers()
                return
            params = urllib.parse.parse_qs(parsed.query)
            got_state = (params.get("state") or [""])[0]
            got_code = (params.get("code") or [""])[0]
            got_err = (params.get("error") or [""])[0]
            if got_err:
                cb.error = got_err
                cb.done = True
                body = f"<h3>Futu OAuth denied: {got_err}</h3>".encode("utf-8")
                self.send_response(400)
            elif got_state != cb.expected_state or not got_code:
                cb.error = "invalid_state_or_missing_code"
                cb.done = True
                body = b"<h3>Invalid OAuth callback state or missing code.</h3>"
                self.send_response(400)
            else:
                cb.code = got_code
                cb.done = True
                body = (
                    "<html><body style='font-family:sans-serif;padding:24px'>"
                    "<h2>Futu OpenAPI 授权成功</h2>"
                    "<p>Token 已安全保存至本地，可以关闭此标签页并返回 Antigravity。</p>"
                    "</body></html>"
                ).encode("utf-8")
                self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    server = HTTPServer(("127.0.0.1", port), _Handler)
    server.timeout = 1.0

    print(f"OAUTH_AUTHORIZE_URL: {auth_url}", flush=True)
    print(f"Listening for callback on {redirect_uri} (timeout {timeout_sec}s)...", flush=True)
    if open_browser:
        try:
            webbrowser.open(auth_url)
        except Exception:
            pass

    deadline = time.time() + max(10, timeout_sec)
    try:
        while not cb.done and time.time() < deadline:
            server.handle_request()
    finally:
        server.server_close()

    if cb.error:
        raise RuntimeError(f"Futu OAuth callback error: {cb.error}")
    if not cb.code:
        raise TimeoutError(f"Timed out after {timeout_sec}s waiting for Futu OAuth callback")

    tok = exchange_authorization_code(
        client_id=client_id,
        code=cb.code,
        redirect_uri=redirect_uri,
        code_verifier=code_verifier,
        base_url=base_url,
    )
    access_token = str(tok.get("access_token") or "").strip()
    if not access_token:
        raise RuntimeError(f"OAuth token exchange returned no access_token: {tok}")

    expires_in = int(tok.get("expires_in") or 7200)
    store_payload = {
        "base_url": base_url,
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "access_token": access_token,
        "refresh_token": str(tok.get("refresh_token") or "").strip(),
        "scope": str(tok.get("scope") or "").strip(),
        "expires_at": time.time() + expires_in,
        "updated_at": int(time.time()),
    }
    save_token_store(token_path, store_payload)
    return {
        "status": "authorized",
        "token_file": str(token_path),
        "scope": store_payload["scope"],
        "expires_in_sec": expires_in,
        "has_refresh_token": bool(store_payload["refresh_token"]),
    }
