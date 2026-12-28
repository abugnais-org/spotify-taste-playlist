from dataclasses import dataclass
import os
from pathlib import Path
from urllib.parse import urlparse

DEFAULT_REDIRECT_URI = "http://127.0.0.1:8888/callback"
DEFAULT_TOKEN_PATH = Path.home() / ".config" / "spotify-taste-playlist" / "token.json"
DEFAULT_DB_PATH = Path.home() / ".config" / "spotify-taste-playlist" / "app.db"
DEFAULT_GEMINI_MODEL = "gemini-3.5-flash"
DEFAULT_OPENAI_MODEL = "gpt-6.2-sol"
DEFAULT_OPENCODE_MODEL = "deepseek-v4.1-flash"


def resolve_token_path(override: Path | None = None) -> Path:
    if override is not None:
        return override
    return Path(os.environ.get("SPOTIFY_TOKEN_PATH", str(DEFAULT_TOKEN_PATH))).expanduser()


def load_dotenv(path: Path | None = None) -> None:
    """Load simple KEY=VALUE pairs from a .env file without overriding existing env vars."""
    env_path = path if path is not None else Path(".env")
    if not env_path.is_file():
        return
    try:
        contents = env_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise RuntimeError(f"Could not read env file {env_path}: {exc}") from exc
    for raw_line in contents.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if key and key not in os.environ:
            os.environ[key] = value


def validate_redirect_uri(redirect_uri: str) -> str:
    parsed = urlparse(redirect_uri)
    if parsed.scheme != "http" or not parsed.hostname:
        raise RuntimeError(
            f"SPOTIFY_REDIRECT_URI must be an http://127.0.0.1 URL: {redirect_uri!r}"
        )
    if parsed.hostname.lower() == "localhost":
        raise RuntimeError(
            "Spotify blocks 'localhost' in redirect URIs. "
            "Use 'http://127.0.0.1:<port>/callback' instead."
        )
    if parsed.hostname.lower() != "127.0.0.1":
        raise RuntimeError(
            "SPOTIFY_REDIRECT_URI must use the loopback address 127.0.0.1 "
            f"(e.g. {DEFAULT_REDIRECT_URI})."
        )
    try:
        port = parsed.port
    except ValueError as exc:
        raise RuntimeError(f"Invalid port in SPOTIFY_REDIRECT_URI: {redirect_uri!r}") from exc
    if port is None:
        raise RuntimeError(
            f"SPOTIFY_REDIRECT_URI must include an explicit port (e.g. {DEFAULT_REDIRECT_URI})."
        )
    return redirect_uri


@dataclass(frozen=True)
class AppConfig:
    spotify_client_id: str
    spotify_redirect_uri: str
    token_path: Path
    gemini_api_key: str | None
    gemini_model: str
    openai_api_key: str | None
    openai_model: str
    opencode_api_key: str | None = None
    opencode_model: str = DEFAULT_OPENCODE_MODEL
    db_path: Path = DEFAULT_DB_PATH

    @classmethod
    def from_env(
        cls,
        env_path: Path | None = None,
        token_path: Path | None = None,
    ) -> "AppConfig":
        load_dotenv(env_path)
        client_id = os.environ.get("SPOTIFY_CLIENT_ID", "").strip()
        if not client_id:
            raise RuntimeError(
                "Missing SPOTIFY_CLIENT_ID. Set it in your environment or .env file "
                "(create an app at https://developer.spotify.com/dashboard)."
            )
        redirect_uri = validate_redirect_uri(
            os.environ.get("SPOTIFY_REDIRECT_URI", DEFAULT_REDIRECT_URI).strip()
        )
        resolved_token_path = resolve_token_path(token_path)
        resolved_db_path = Path(
            os.environ.get("SPOTIFY_DB_PATH", str(DEFAULT_DB_PATH))
        ).expanduser()
        return cls(
            spotify_client_id=client_id,
            spotify_redirect_uri=redirect_uri,
            token_path=resolved_token_path,
            gemini_api_key=os.environ.get("GEMINI_API_KEY", "").strip() or None,
            gemini_model=os.environ.get("GEMINI_MODEL", DEFAULT_GEMINI_MODEL).strip()
            or DEFAULT_GEMINI_MODEL,
            openai_api_key=os.environ.get("OPENAI_API_KEY", "").strip() or None,
            openai_model=os.environ.get("OPENAI_MODEL", DEFAULT_OPENAI_MODEL).strip()
            or DEFAULT_OPENAI_MODEL,
            opencode_api_key=os.environ.get("OPENCODE_API_KEY", "").strip() or None,
            opencode_model=os.environ.get("OPENCODE_MODEL", DEFAULT_OPENCODE_MODEL).strip()
            or DEFAULT_OPENCODE_MODEL,
            db_path=resolved_db_path,
        )

    def resolve_provider(self, requested: str = "auto") -> tuple[str, str, str]:
        """Return (provider_name, api_key, model)."""
        choice = requested.lower()
        if choice == "auto":
            if self.opencode_api_key:
                return ("opencode", self.opencode_api_key, self.opencode_model)
            if self.gemini_api_key:
                return ("gemini", self.gemini_api_key, self.gemini_model)
            if self.openai_api_key:
                return ("openai", self.openai_api_key, self.openai_model)
            raise RuntimeError(
                "No LLM API key configured. Set GEMINI_API_KEY, OPENAI_API_KEY, or "
                "OPENCODE_API_KEY in your environment or .env file."
            )
        if choice == "gemini":
            if not self.gemini_api_key:
                raise RuntimeError("Missing GEMINI_API_KEY for provider 'gemini'.")
            return ("gemini", self.gemini_api_key, self.gemini_model)
        if choice == "openai":
            if not self.openai_api_key:
                raise RuntimeError("Missing OPENAI_API_KEY for provider 'openai'.")
            return ("openai", self.openai_api_key, self.openai_model)
        if choice == "opencode":
            if not self.opencode_api_key:
                raise RuntimeError("Missing OPENCODE_API_KEY for provider 'opencode'.")
            return ("opencode", self.opencode_api_key, self.opencode_model)
        raise RuntimeError(
            f"Unsupported provider: {requested!r}. Choose auto, gemini, openai, or opencode."
        )
