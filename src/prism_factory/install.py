"""Install the Factory-owned ``/factory`` skill and provision the database.

Order matters: Docker readiness is checked before any write, then all writes
happen under an installer lock using a staged temp file plus ``os.replace``.
A user-authored or locally modified skill is a conflict and is left intact.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import tempfile
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path

from . import __version__, paths
from .errors import Conflict, InvalidInput
from .prereq import check_tools, require_docker

MANIFEST_NAME = ".100xprism-factory.json"
OWNER = "100xprism-factory"


@dataclass
class InstallResult:
    skill_path: Path
    outcome: str  # installed | unchanged | upgraded
    version: str
    database: dict = field(default_factory=dict)
    docker: dict = field(default_factory=dict)
    tools: list = field(default_factory=list)
    companions: list | None = None

    def as_dict(self) -> dict:
        return {
            "skill_path": str(self.skill_path),
            "outcome": self.outcome,
            "version": self.version,
            "database": self.database,
            "docker": self.docker,
            "tools": self.tools,
            "companions": self.companions,
        }


def render_skill(version: str = __version__) -> bytes:
    template = resources.files("prism_factory").joinpath("resources/SKILL.md").read_text(encoding="utf-8")
    return template.replace("{{VERSION}}", version).encode("utf-8")


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@contextlib.contextmanager
def file_lock(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a+") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def atomic_write(path: Path, data: bytes, mode: int = 0o644) -> None:
    """Stage ``data`` next to ``path`` and atomically replace it."""
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
        raise


def _reject_symlinks(*candidates: Path) -> None:
    for candidate in candidates:
        if candidate.is_symlink():
            raise Conflict(
                "destination_symlink",
                f"Refusing to install through a symlink: {candidate}. Remove or replace it and retry.",
                path=str(candidate),
            )


def _read_manifest(skill_dir: Path) -> dict:
    manifest = skill_dir / MANIFEST_NAME
    if manifest.is_symlink() or not manifest.is_file():
        return {}
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) and data.get("owner") == OWNER else {}


def pg_configured() -> bool:
    from . import pg

    return pg.configured_backend(paths.state_root()).get("backend") == "postgres"


def installed_skill_version() -> str | None:
    """Version recorded for the installed Factory skill, if any."""
    manifest = _read_manifest(paths.installed_skill_dir())
    return manifest.get("version")


def install_skill(version: str = __version__) -> tuple[Path, str]:
    """Write the generated skill. Caller must hold the installer lock."""
    config = paths.claude_config_dir()
    skills = config / "skills"
    skill_dir = paths.installed_skill_dir()
    target = skill_dir / "SKILL.md"
    _reject_symlinks(config, skills, skill_dir, target, skill_dir / MANIFEST_NAME)
    if skill_dir.exists() and not skill_dir.is_dir():
        raise Conflict("skill_conflict", f"{skill_dir} exists and is not a directory.", path=str(skill_dir))
    if target.exists() and not target.is_file():
        raise Conflict("skill_conflict", f"{target} exists and is not a regular file.", path=str(target))

    new_bytes = render_skill(version)
    new_hash = sha256(new_bytes)
    manifest = _read_manifest(skill_dir)
    written = list(manifest.get("written_sha256", []))

    if target.exists():
        current = target.read_bytes()
        current_hash = sha256(current)
        if current == new_bytes:
            outcome = "unchanged"
        elif current_hash in written:
            outcome = "upgraded"
        else:
            raise Conflict(
                "skill_conflict",
                f"{target} was authored or modified outside Factory. Move it aside and rerun install.",
                path=str(target),
            )
    else:
        outcome = "installed"

    skill_dir.mkdir(parents=True, exist_ok=True)
    # Record the new hash before replacing the skill so an interrupted
    # upgrade still recognizes either version as Factory-owned.
    if new_hash not in written:
        written.append(new_hash)
    new_manifest = {"owner": OWNER, "version": version, "sha256": new_hash, "written_sha256": written}
    manifest_bytes = (json.dumps(new_manifest, indent=2, sort_keys=True) + "\n").encode("utf-8")
    manifest_path = skill_dir / MANIFEST_NAME
    if not manifest_path.exists() or manifest_path.read_bytes() != manifest_bytes:
        atomic_write(manifest_path, manifest_bytes)
    if outcome != "unchanged":
        atomic_write(target, new_bytes)
    return target, outcome


def install(*, database: str = "sqlite", version: str = __version__, companions: bool = True,
            portal: str | None = None, device_code: bool = False) -> InstallResult:
    if database not in ("sqlite", "postgres"):
        raise Conflict("unsupported_database", f"Unsupported database backend: {database}")
    from . import companions as comp

    companions = companions and comp.enabled()
    if portal:
        portal = comp.portal_origin(portal)
        if not companions:
            raise InvalidInput("portal_needs_companions", "--portal connects prism-ledger, so it cannot be combined "
                               "with --no-companions or FACTORY_COMPANIONS=off.")
    elif device_code:
        raise InvalidInput("device_code_needs_portal", "--device-code only applies with --portal URL.")
    docker = require_docker()  # before any write
    with file_lock(paths.lock_dir() / "install.lock"):
        target, outcome = install_skill(version)
        from . import store

        if database == "postgres":
            from . import pg

            db_report = pg.provision(state_root=paths.state_root())
        else:
            if pg_configured():
                raise Conflict("backend_switch", "This Factory uses PostgreSQL; switching backends is an explicit "
                               "migration. Re-run with --database postgres.")
            db_report = store.provision_sqlite(paths.default_database_path())
    # Outside the installer lock: npm and uv can take minutes, and never fail install.
    extra = comp.install_companions(portal=portal, device_code=device_code) if companions else None
    return InstallResult(target, outcome, version, db_report, docker.as_dict(), check_tools(), extra)
