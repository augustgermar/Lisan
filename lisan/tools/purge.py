from __future__ import annotations

import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from ..config import save_default_config
from ..paths import (
    embeddings_path,
    ensure_repo_layout,
    ensure_vault_layout,
    repo_root,
    sqlite_path,
    vault_root,
    write_seed_files,
)
from .backup import create_backup
from .kernel import kernel_claim_history_path, kernel_path


@dataclass(slots=True)
class PurgeResult:
    base: Path
    vault: Path
    removed_paths: list[str] = field(default_factory=list)
    seeded_files: list[str] = field(default_factory=list)
    backup_created: bool = False
    backup_archive_path: str | None = None
    config_reset: bool = False
    kernel_preserved: bool = False


def purge_installation(
    base: Path | None = None,
    *,
    preserve_config: bool = False,
    preserve_kernel: bool = False,
    backup_before: bool = False,
    backup_destination: Path | None = None,
) -> PurgeResult:
    # When no explicit base is given, resolve the vault the way the running
    # app does — honoring LISAN_VAULT — instead of assuming the default
    # location. Purging a hardcoded path while the install lives elsewhere
    # was the wrong-vault footgun: it wiped a stray seed vault and the live
    # index while leaving the real vault untouched.
    explicit_base = base is not None
    base = base or repo_root()
    vault = vault_root(base) if explicit_base else vault_root()
    result = PurgeResult(base=base, vault=vault)

    if backup_before:
        backup_destination = backup_destination or (base.parent / f"{base.name}-purge-backups")
        backup = create_backup(vault=vault, destination=backup_destination)
        result.backup_created = True
        result.backup_archive_path = str(backup.archive_path)

    # The Memory Wipe Test as a first-class operation: erase the autobiography
    # (Layer B — episodes, entities, loops, claims), keep the identity kernel.
    # The kernel file is held in memory across the wipe and restored after
    # reseeding, so the reboot is the same self with amnesia, not a stranger.
    kernel_files: dict[Path, bytes] = {}
    if preserve_kernel and kernel_path(vault).is_file():
        for path in (kernel_path(vault), kernel_claim_history_path(vault)):
            if path.is_file():
                kernel_files[path] = path.read_bytes()

    for path in _paths_to_remove(base=base, vault=vault):
        if preserve_config and path.name in ("config.json", "config.yaml"):
            continue
        if path.exists():
            _remove_path(path)
            result.removed_paths.append(str(path))

    ensure_repo_layout(base)
    if not explicit_base:
        # the resolved vault may live outside base (LISAN_VAULT) — rebuild
        # its layout too, so reseeding lands in the vault that was purged
        ensure_vault_layout(vault)
    result.seeded_files = write_seed_files(vault)
    if kernel_files:
        for path, contents in kernel_files.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as restored:
                restored.write(contents)
        result.kernel_preserved = True
    if not preserve_config:
        save_default_config(base / "config.json")
        result.config_reset = True
    return result


def _paths_to_remove(*, base: Path, vault: Path) -> list[Path]:
    return [
        vault,
        base / "backups",
        sqlite_path(base),
        embeddings_path(base),
        base / "config.json",
        base / "config.yaml",
    ]


def _remove_path(path: Path) -> None:
    if path.is_dir():
        shutil.rmtree(path)
    else:
        path.unlink()
