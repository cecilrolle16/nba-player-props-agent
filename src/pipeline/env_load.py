"""Load a local gitignored .env into the process environment.

Values are never logged. Existing process environment variables win.
Only KEY=VALUE lines are accepted. Blank values do not overwrite a set env var.
"""

from pathlib import Path

SECRET_ENV_NAMES = frozenset(
    {
        "THE_ODDS_API_KEY",
        "API_SPORTS_KEY",
        "ODDS_API_KEY",
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
        "TELEGRAM_BOT_TOKEN",
    }
)


def load_dotenv(path: Path) -> dict[str, bool]:
    """Load KEY=VALUE pairs from path into os.environ.

    Returns a map of watched secret names to presence (True if non-empty after load).
    Secret values are never included in the return value.
    """

    import os

    if path.is_file():
        for raw in path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            if key == "":
                continue
            if key in os.environ and os.environ.get(key, "").strip() != "":
                continue
            os.environ[key] = value
    return {name: bool(os.environ.get(name, "").strip()) for name in sorted(SECRET_ENV_NAMES)}


def secret_presence(*names: str) -> dict[str, bool]:
    """Return whether each named env var is non-empty. Never returns values."""

    import os

    return {name: bool(os.environ.get(name, "").strip()) for name in names}
