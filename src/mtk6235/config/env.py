from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path

from ..platform import expand_env_and_user
from .schema import EmulatorConfig

SUPPORTED_ENV_VARS: tuple[str, ...] = (
    "MTK6235_CONFIG",
    "MTK6235_FIRMWARE_DIR",
    "MTK6235_FACTORY_ARCHIVE",
    "MTK6235_FACTORY_CONFIG_DIR",
    "MTK6235_NAND_IMAGE",
    "MTK6235_SD_IMAGE",
    "MTK6235_SD_PACK_DIR",
)


def expand_path(
    raw: str | Path,
    *,
    base_dir: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> Path:
    """Expand ${VAR}/$VAR/%VAR% and ~ in a path, resolving relative paths against base_dir."""
    expanded = expand_env_and_user(raw, env=env)
    path = Path(expanded)
    if not path.is_absolute() and base_dir is not None:
        path = Path(os.path.normpath(base_dir / path))
    return path


def _opt_path(raw: str, *, base_dir: Path | None, env: Mapping[str, str]) -> Path | None:
    stripped = raw.strip()
    if not stripped:
        return None
    return expand_path(stripped, base_dir=base_dir, env=env)


def apply_env_overrides(
    cfg: EmulatorConfig,
    env: Mapping[str, str],
    *,
    base_dir: Path | None = None,
) -> EmulatorConfig:
    """Overlay the core asset-path MTK6235_* environment variables onto an EmulatorConfig."""
    if "MTK6235_FIRMWARE_DIR" in env:
        cfg.firmware.dir = _opt_path(env["MTK6235_FIRMWARE_DIR"], base_dir=base_dir, env=env)
    if "MTK6235_FACTORY_ARCHIVE" in env:
        cfg.storage.nand.factory_archive = _opt_path(env["MTK6235_FACTORY_ARCHIVE"], base_dir=base_dir, env=env)
    if "MTK6235_FACTORY_CONFIG_DIR" in env:
        cfg.storage.nand.factory_config_dir = _opt_path(
            env["MTK6235_FACTORY_CONFIG_DIR"], base_dir=base_dir, env=env
        )
    if "MTK6235_NAND_IMAGE" in env and env["MTK6235_NAND_IMAGE"].strip():
        cfg.storage.nand.image_path = expand_path(env["MTK6235_NAND_IMAGE"], base_dir=base_dir, env=env)
    if "MTK6235_SD_IMAGE" in env and env["MTK6235_SD_IMAGE"].strip():
        cfg.storage.sd.image_path = expand_path(env["MTK6235_SD_IMAGE"], base_dir=base_dir, env=env)
    if "MTK6235_SD_PACK_DIR" in env:
        cfg.storage.sd.pack_dir = _opt_path(env["MTK6235_SD_PACK_DIR"], base_dir=base_dir, env=env)
    return cfg
