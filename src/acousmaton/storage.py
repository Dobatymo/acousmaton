"""Per-user application storage and configuration."""

import sys
import tempfile
import tomllib
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from shutil import copyfile

from platformdirs import PlatformDirs

DATABASE = "feeds.sqlite3"
CONFIG = "acousmaton.toml"


def _read_toml(path: Path) -> dict:
    try:
        with path.open("rb") as file:
            return tomllib.load(file)
    except ValueError as exc:
        raise ValueError(f"{path}: {exc}") from exc


@contextmanager
def _new_file(path: Path) -> Iterator[Path]:
    """Publish atomically without overwriting a file created by another process."""
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as file:
        tmp = Path(file.name)
    try:
        yield tmp
        with suppress(FileExistsError):
            if sys.platform == "win32":
                tmp.rename(path)
            else:
                path.hardlink_to(tmp)
    finally:
        tmp.unlink(missing_ok=True)


@dataclass(frozen=True)
class Storage:
    database: Path
    config: Path
    cache: Path
    log: Path

    @classmethod
    def resolve(cls, data_dir: Path | None = None) -> "Storage":
        if data_dir is not None:
            root = data_dir.expanduser().resolve()
            return cls(
                root / DATABASE,
                root / CONFIG,
                root / "Cache",
                root / "Logs" / "acousmaton.log",
            )
        dirs = PlatformDirs("Acousmaton", appauthor=False)
        return cls(
            dirs.user_data_path / DATABASE,
            dirs.user_config_path / CONFIG,
            dirs.user_cache_path,
            dirs.user_log_path / "acousmaton.log",
        )

    def read_config(self) -> dict:
        if self.config.exists():
            return _read_toml(self.config)
        base = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path.cwd()
        template = base / CONFIG
        if not template.is_file():
            return {}
        _read_toml(template)
        self.config.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with _new_file(self.config) as tmp:
            copyfile(template, tmp)
        return _read_toml(self.config)

    def prepare(self) -> None:
        for folder in (self.database.parent, self.cache, self.log.parent):
            folder.mkdir(mode=0o700, parents=True, exist_ok=True)
