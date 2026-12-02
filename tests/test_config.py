from __future__ import annotations

from pathlib import Path

import pytest

from mtk6235.config import SUPPORTED_ENV_VARS, EmulatorConfig, expand_path, load_config


def test_expand_path_vars_tilde_and_relative(tmp_path: Path) -> None:
    env = {"ASSETS_ROOT": str(tmp_path / "assets")}
    p1 = expand_path("${ASSETS_ROOT}/fw", env=env)
    assert p1 == tmp_path / "assets" / "fw"

    p2 = expand_path("sub/nand.img", base_dir=tmp_path, env=env)
    assert p2 == tmp_path / "sub" / "nand.img"

    p3 = expand_path("~/roms", env=env)
    assert p3.is_absolute()
    assert "~" not in str(p3)


def test_config_precedence_defaults_toml_path_env_cli(tmp_path: Path) -> None:
    toml_dir = tmp_path / "cfg"
    toml_dir.mkdir()
    toml_path = toml_dir / "emulator.toml"
    toml_path.write_text(
        '[firmware]\n'
        'dir = "fw_from_toml"\n'
        'secondary_rom_offset = 0x00520000\n'
        '[storage.nand]\n'
        'image_path = "imgs/nand.img"\n'
        '[storage.sd]\n'
        'enabled = true\n'
        'pack_dir = "${SD_PACK_ROOT}/pack"\n'
        '[storage.sd.pack_mappings]\n'
        '"host_a" = "guest_a"\n'
        '[network]\n'
        'max_request_body_bytes = 12345\n'
        '[ui]\n'
        'scale = 3\n',
        encoding="utf-8",
    )

    env_fw = tmp_path / "env_fw"
    env_nand = tmp_path / "env_nand.img"
    cli_nand = tmp_path / "cli_nand.img"
    proc_env = {
        "SD_PACK_ROOT": str(tmp_path / "sd_assets"),
        "MTK6235_FIRMWARE_DIR": str(env_fw),
        "MTK6235_NAND_IMAGE": str(env_nand),
    }

    cfg = load_config(
        config_path=toml_path,
        environ=proc_env,
        cli_overrides={"scale": 5, "nand_img": str(cli_nand), "net": True},
        search_default_files=False,
    )

    assert isinstance(cfg, EmulatorConfig)
    # TOML relative path + ${VAR} interpolation
    assert cfg.storage.sd.pack_dir == tmp_path / "sd_assets" / "pack"
    assert cfg.storage.sd.pack_mappings == {"host_a": "guest_a"}
    assert cfg.firmware.secondary_rom_offset == 0x00520000
    assert cfg.network.max_request_body_bytes == 12345
    # Core path env overrides TOML firmware.dir; CLI overrides env nand_img and TOML ui.scale
    assert cfg.firmware.dir == env_fw
    assert cfg.storage.nand.image_path == cli_nand
    assert cfg.ui.scale == 5
    # --net couples virtual SIM on unless --no-sim
    assert cfg.network.enabled is True
    assert cfg.sim.enabled is True


def test_config_mtk6235_config_env_and_empty_disables_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    default_toml = tmp_path / "emulator.toml"
    default_toml.write_text('[ui]\nscale = 4\n', encoding="utf-8")
    alt_toml = tmp_path / "alt.toml"
    alt_toml.write_text('[ui]\nscale = 6\n', encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    cfg_default = load_config(environ={})
    assert cfg_default.ui.scale == 4

    cfg_env = load_config(environ={"MTK6235_CONFIG": str(alt_toml)})
    assert cfg_env.ui.scale == 6

    cfg_disabled = load_config(environ={"MTK6235_CONFIG": ""})
    assert cfg_disabled.ui.scale == 2

    with pytest.raises(FileNotFoundError, match="MTK6235_CONFIG"):
        load_config(environ={"MTK6235_CONFIG": str(tmp_path / "missing.toml")})


def test_config_only_core_path_env_vars_override_fields(tmp_path: Path) -> None:
    assert SUPPORTED_ENV_VARS == (
        "MTK6235_CONFIG",
        "MTK6235_FIRMWARE_DIR",
        "MTK6235_FACTORY_ARCHIVE",
        "MTK6235_FACTORY_CONFIG_DIR",
        "MTK6235_NAND_IMAGE",
        "MTK6235_SD_IMAGE",
        "MTK6235_SD_PACK_DIR",
    )

    toml_path = tmp_path / "emulator.toml"
    toml_path.write_text('[sim]\nspn = "TOML_SPN"\n[ui]\nscale = 3\n', encoding="utf-8")

    cfg = load_config(
        config_path=toml_path,
        environ={
            "MTK6235_UI_SCALE": "9",
            "MTK6235_SIM_SPN": "IGNORED_ENV_SPN",
            "MTK6235_SD_IMAGE": str(tmp_path / "custom_sd.img"),
        },
        search_default_files=False,
    )
    assert cfg.ui.scale == 3
    assert cfg.sim.spn == "TOML_SPN"
    assert cfg.storage.sd.image_path == tmp_path / "custom_sd.img"


def test_config_net_respects_explicit_no_sim() -> None:
    cfg = load_config(
        environ={},
        cli_overrides={"net": True, "no_sim": True},
        search_default_files=False,
    )
    assert cfg.network.enabled is True
    assert cfg.sim.enabled is False


def test_config_missing_explicit_file_raises(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError, match="Config file not found"):
        load_config(config_path=tmp_path / "missing.toml", environ={}, search_default_files=False)
