"""Central place for filesystem locations. Everything lives under DATA_DIR,
which is overridable via CROSSLISTER_DATA_DIR (used by tests)."""
import os
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def data_dir() -> Path:
    return Path(os.environ.get("CROSSLISTER_DATA_DIR", PROJECT_ROOT / "data"))


def photos_dir() -> Path:
    return data_dir() / "photos"


def logs_dir() -> Path:
    return data_dir() / "logs"


def exports_dir() -> Path:
    """Generated spreadsheets (payment history and the like)."""
    d = data_dir() / "exports"
    d.mkdir(parents=True, exist_ok=True)
    return d


def db_path() -> Path:
    return data_dir() / "crosslister.db"
