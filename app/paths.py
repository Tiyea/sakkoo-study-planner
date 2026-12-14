"""Filesystem layout. Everything under the project root; secrets in secrets/ (0600)."""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

DATA_DIR = ROOT / "data"
BACKUP_DIR = DATA_DIR / "backups"
LOG_DIR = ROOT / "logs"
SECRETS_DIR = ROOT / "secrets"

DB_PATH = DATA_DIR / "planner.db"
LOG_PATH = LOG_DIR / "app.log"

COOKIE_FILE = SECRETS_DIR / "sakkoo_cookie.txt"
CLIENT_SECRET_FILE = SECRETS_DIR / "client_secret.json"
TOKEN_FILE = SECRETS_DIR / "token.json"

SAKKOO_BASE = "https://sakkoo.ir"
TIMEZONE = "Asia/Tehran"


def ensure_dirs() -> None:
    for d in (DATA_DIR, BACKUP_DIR, LOG_DIR, SECRETS_DIR):
        d.mkdir(parents=True, exist_ok=True)


def write_secret(path: Path, content: str) -> None:
    """Write a secret file with mode 0600, creating parents."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    path.chmod(0o600)


def read_secret(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8").strip() or None
    except FileNotFoundError:
        return None
