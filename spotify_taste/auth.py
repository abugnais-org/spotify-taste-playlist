import base64
import hashlib
import json
import os
import secrets
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urlparse
from urllib.request import Request, urlopen

AUTHORIZE_URL = "https://accounts.spotify.com/authorize"
TOKEN_URL = "https://accounts.spotify.com/api/token"
SCOPES = (
    "user-library-read",
    "playlist-read-private",
    "playlist-modify-private",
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
            raw = resp.read()
        token = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Spotify token request returned invalid JSON: {exc}") from exc
    except HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Spotify token request failed ({exc.code}): {body}") from exc
    except URLError as exc:
        raise RuntimeError(f"Network error contacting Spotify auth: {exc.reason}") from exc
    except OSError as exc:
        raise RuntimeError(f"Network error contacting Spotify auth: {exc}") from exc
    if not isinstance(token, dict):
        raise RuntimeError("Spotify token request returned an unexpected response.")
    return token


def _save_token(path: Path, token_data: dict[str, Any]) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(path.parent, 0o700)
        except OSError:
            pass
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(token_data, indent=2))
        os.replace(tmp, path)
        os.chmod(path, 0o600)
    except OSError as exc:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise RuntimeError(f"Could not save Spotify token to {path}: {exc}") from exc


def _load_token(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def clear_token(path: Path) -> bool:
    if path.is_file():
        path.unlink()
        return True
    return False


def _make_callback_server(
    redirect_uri: str, expected_state: str
) -> tuple[HTTPServer, dict[str, str]]:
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

            if state != expected_state:
                result["error"] = "OAuth state mismatch (possible CSRF). Please try again."
                message = "State verification failed. You can close this tab."
                status = 400
            elif error:
                result["error"] = f"Spotify authorization denied: {error}"
                message = "Authorization failed. You can close this tab and check the terminal."
                status = 400
            elif not code:
                result["error"] = "Missing authorization code in Spotify callback."
                message = "Missing authorization code. You can close this tab."
                status = 400
            else:
                result["code"] = code
                message = "Spotify connected! You can close this tab and return to the terminal."
                status = 200

            body = f"<html><body><h2>{message}</h2></body></html>".encode()
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    try:
        server = HTTPServer((host, port), CallbackHandler)
    except OSError as exc:
        raise RuntimeError(
            f"Could not start Spotify auth callback server on {host}:{port}: {exc}"
        ) from exc
    server.timeout = 1.0
    return server, result


def _serve_callback(
    server: HTTPServer, result: dict[str, str], timeout_seconds: int = 180
) -> str:
    deadline = time.monotonic() + timeout_seconds
    while "code" not in result and "error" not in result:
        if time.monotonic() > deadline:
            raise RuntimeError("Timed out waiting for Spotify authorization callback.")
        server.handle_request()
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
            except RuntimeError as exc:
                text = str(exc).lower()
                invalid_grant = any(
                    marker in text
                    for marker in ("invalid_grant", "invalid_token", "revoked")
                )
                if not invalid_grant:
                    raise RuntimeError(f"Could not refresh Spotify token: {exc}") from exc
            else:
                _save_token(token_path, refreshed)
                return str(refreshed["access_token"])

    verifier, challenge = generate_pkce_pair()
    state = secrets.token_urlsafe(24)
    auth_url = build_authorization_url(client_id, redirect_uri, challenge, state)

    # Bind the callback port before opening the browser so a fast redirect isn't lost.
    server, result = _make_callback_server(redirect_uri, state)
    try:
        print("Open this URL to authorize Spotify:")
        print(auth_url)
        if open_browser:
            webbrowser.open(auth_url)
        code = _serve_callback(server, result)
    finally:
        server.server_close()
    token = exchange_code_for_token(client_id, redirect_uri, code, verifier)
    _save_token(token_path, token)
    return str(token["access_token"])
