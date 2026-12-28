import base64
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import secrets
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urlparse
from urllib.request import Request, urlopen
import webbrowser

AUTHORIZE_URL = "https://accounts.spotify.com/authorize"
TOKEN_URL = "https://accounts.spotify.com/api/token"
SCOPES = (
    "user-library-read",
    "playlist-read-private",
    "playlist-modify-private",
    "playlist-modify-public",
)
EXPIRY_BUFFER_SECONDS = 60


def generate_pkce_pair() -> tuple[str, str]:
    """Return (code_verifier, code_challenge) using S256."""
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(64)).rstrip(b"=").decode("ascii")
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def build_authorization_url(
    client_id: str,
    redirect_uri: str,
    code_challenge: str,
    state: str,
    scopes: tuple[str, ...] = SCOPES,
) -> str:
    params = {
        "client_id": client_id,
        "response_type": "code",
        "redirect_uri": redirect_uri,
        "code_challenge_method": "S256",
        "code_challenge": code_challenge,
        "state": state,
        "scope": " ".join(scopes),
    }
    return f"{AUTHORIZE_URL}?{urlencode(params)}"


def _post_form(url: str, data: dict[str, str], timeout: int = 30) -> dict[str, Any]:
    encoded = urlencode(data).encode("utf-8")
    req = Request(
        url,
        data=encoded,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    try:
        with urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Spotify token request failed ({exc.code}): {body}") from exc
    except URLError as exc:
        raise RuntimeError(f"Network error contacting Spotify auth: {exc.reason}") from exc
    except OSError as exc:
        raise RuntimeError(f"Network error contacting Spotify auth: {exc}") from exc


def _save_token(path: Path, token_data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(token_data, indent=2), encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _load_token(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def clear_token(path: Path) -> bool:
    if path.is_file():
        path.unlink()
        return True
    return False


def _wait_for_callback(redirect_uri: str, expected_state: str, timeout_seconds: int = 180) -> str:
    parsed = urlparse(redirect_uri)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or 8888
    expected_path = parsed.path or "/callback"

    result: dict[str, str] = {}

    class CallbackHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            req_url = urlparse(self.path)
            if req_url.path != expected_path:
                self.send_response(404)
                self.end_headers()
                return

            params = parse_qs(req_url.query)
            error = params.get("error", [None])[0]
            state = params.get("state", [None])[0]
            code = params.get("code", [None])[0]

            if error:
                result["error"] = f"Spotify authorization denied: {error}"
                message = "Authorization failed. You can close this tab and check the terminal."
                status = 400
            elif state != expected_state:
                result["error"] = "OAuth state mismatch (possible CSRF). Please try again."
                message = "State verification failed. You can close this tab."
                status = 400
            elif not code:
                result["error"] = "Missing authorization code in Spotify callback."
                message = "Missing authorization code. You can close this tab."
                status = 400
            else:
                result["code"] = code
                message = "Spotify connected! You can close this tab and return to the terminal."
                status = 200

            body = f"<html><body><h2>{message}</h2></body></html>".encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    server = HTTPServer((host, port), CallbackHandler)
    server.timeout = 1.0
    deadline = time.monotonic() + timeout_seconds
    try:
        while "code" not in result and "error" not in result:
            if time.monotonic() > deadline:
                raise RuntimeError("Timed out waiting for Spotify authorization callback.")
            server.handle_request()
    finally:
        server.server_close()

    if "error" in result:
        raise RuntimeError(result["error"])
    return result["code"]


def exchange_code_for_token(
    client_id: str,
    redirect_uri: str,
    code: str,
    code_verifier: str,
) -> dict[str, Any]:
    token = _post_form(
        TOKEN_URL,
        {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
            "client_id": client_id,
            "code_verifier": code_verifier,
        },
    )
    token["expires_at"] = int(time.time()) + int(token.get("expires_in", 3600))
    return token


def refresh_access_token(client_id: str, refresh_token: str) -> dict[str, Any]:
    token = _post_form(
        TOKEN_URL,
        {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": client_id,
        },
    )
    token.setdefault("refresh_token", refresh_token)
    token["expires_at"] = int(time.time()) + int(token.get("expires_in", 3600))
    return token


def get_access_token(
    client_id: str,
    redirect_uri: str,
    token_path: Path,
    open_browser: bool = True,
) -> str:
    """Return a valid Spotify access token, refreshing or running interactive PKCE login."""
    cached = _load_token(token_path)
    now = int(time.time())
    if cached and cached.get("access_token"):
        expires_at = int(cached.get("expires_at", 0))
        if expires_at - EXPIRY_BUFFER_SECONDS > now:
            return str(cached["access_token"])
        if cached.get("refresh_token"):
            try:
                refreshed = refresh_access_token(client_id, str(cached["refresh_token"]))
                _save_token(token_path, refreshed)
                return str(refreshed["access_token"])
            except RuntimeError:
                pass

    verifier, challenge = generate_pkce_pair()
    state = secrets.token_urlsafe(24)
    auth_url = build_authorization_url(client_id, redirect_uri, challenge, state)

    print("Open this URL to authorize Spotify:")
    print(auth_url)
    if open_browser:
        webbrowser.open(auth_url)

    code = _wait_for_callback(redirect_uri, state)
    token = exchange_code_for_token(client_id, redirect_uri, code, verifier)
    _save_token(token_path, token)
    return str(token["access_token"])
