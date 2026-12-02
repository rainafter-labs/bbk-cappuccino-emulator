from __future__ import annotations

import os
import re
import shutil
import ssl
import subprocess
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

_ENV_VAR_RE = re.compile(
    r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\$([A-Za-z_][A-Za-z0-9_]*)|%([A-Za-z_][A-Za-z0-9_()]*)%"
)

_MACOS_BIN_DIRS: tuple[str, ...] = (
    "/opt/homebrew/bin",
    "/usr/local/bin",
    "/opt/local/bin",
)

WINDOWS_WINRAR_PATHS: tuple[str, ...] = (
    "%ProgramFiles%/WinRAR/UnRAR.exe",
    "%ProgramFiles(x86)%/WinRAR/UnRAR.exe",
    "%ProgramFiles%/WinRAR/Rar.exe",
    "%ProgramFiles(x86)%/WinRAR/Rar.exe",
    "%LOCALAPPDATA%/Microsoft/WinGet/Links/unrar.exe",
    "%USERPROFILE%/scoop/shims/unrar.exe",
)

WINDOWS_7ZIP_PATHS: tuple[str, ...] = (
    "%ProgramFiles%/7-Zip/7z.exe",
    "%ProgramFiles(x86)%/7-Zip/7z.exe",
    "%LOCALAPPDATA%/Microsoft/WinGet/Links/7z.exe",
    "%USERPROFILE%/scoop/shims/7z.exe",
    "%ProgramData%/chocolatey/bin/7z.exe",
)

WINDOWS_FFMPEG_DIRS: tuple[str, ...] = (
    "%ProgramFiles%/ffmpeg/bin",
    "%ProgramFiles%/FFmpeg/bin",
    "%ProgramFiles(x86)%/ffmpeg/bin",
    "%LOCALAPPDATA%/Microsoft/WinGet/Links",
    "%USERPROFILE%/scoop/shims",
    "%USERPROFILE%/scoop/apps/ffmpeg/current/bin",
    "%ProgramData%/chocolatey/bin",
    "C:/ffmpeg/bin",
    "C:/msys64/mingw64/bin",
    "C:/msys64/ucrt64/bin",
)

WINDOWS_FLUIDSYNTH_DIRS: tuple[str, ...] = (
    "%ProgramFiles%/FluidSynth/bin",
    "%ProgramFiles%/fluidsynth/bin",
    "%ProgramFiles(x86)%/FluidSynth/bin",
    "%LOCALAPPDATA%/Microsoft/WinGet/Links",
    "%USERPROFILE%/scoop/shims",
    "%USERPROFILE%/scoop/apps/fluidsynth/current/bin",
    "%ProgramData%/chocolatey/bin",
    "C:/fluidsynth/bin",
    "C:/msys64/mingw64/bin",
    "C:/msys64/ucrt64/bin",
)

_PREFERRED_SOUNDFONT_NAMES: tuple[str, ...] = (
    "FluidR3_GM.sf2",
    "FluidR3_GS.sf2",
    "default-GM.sf2",
    "default.sf2",
    "GeneralUser_GS.sf2",
    "TimGM6mb.sf2",
)


def _current_platform(platform: str | None) -> str:
    return sys.platform if platform is None else platform


def is_windows(platform: str | None = None) -> bool:
    """Return True when running on Windows."""
    return _current_platform(platform) == "win32"


def is_macos(platform: str | None = None) -> bool:
    """Return True when running on macOS."""
    return _current_platform(platform) == "darwin"


def is_linux(platform: str | None = None) -> bool:
    """Return True when running on Linux."""
    return _current_platform(platform).startswith("linux")


def subprocess_kwargs(*, platform: str | None = None) -> dict[str, Any]:
    """Return OS-specific subprocess keyword arguments (suppressing Windows console windows)."""
    if is_windows(platform):
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)}
    return {}


def expand_env_and_user(raw: str | Path, *, env: Mapping[str, str] | None = None) -> str:
    """Expand ${VAR}, $VAR, %VAR%, and leading ~ in a path or binary specification."""
    lookup = os.environ if env is None else env
    text = str(raw)

    def _subst(match: re.Match[str]) -> str:
        name = match.group(1) or match.group(2) or match.group(3)
        return lookup.get(name, match.group(0))

    expanded = _ENV_VAR_RE.sub(_subst, text)
    return os.path.expanduser(expanded)


def _looks_like_path(raw: str, expanded: str) -> bool:
    if "/" in raw or "\\" in raw or "/" in expanded or "\\" in expanded:
        return True
    if len(expanded) >= 2 and expanded[1] == ":" and expanded[0].isalpha():
        return True
    return raw.startswith("~")


def _check_executable_file(path: Path, *, windows: bool) -> str | None:
    if path.is_file():
        return str(path)
    if windows and not path.suffix:
        exe_path = Path(f"{path}.exe")
        if exe_path.is_file():
            return str(exe_path)
    return None


def resolve_binary(
    name_or_path: str | Path,
    *,
    extra_names: Sequence[str] = (),
    platform_paths: Sequence[str | Path] = (),
    platform: str | None = None,
    env: Mapping[str, str] | None = None,
) -> str | None:
    """Resolve an executable from an explicit path, PATH, or common OS install locations."""
    raw = str(name_or_path).strip()
    if not raw:
        return None

    windows = is_windows(platform)
    macos = is_macos(platform)
    expanded = expand_env_and_user(raw, env=env)

    if _looks_like_path(raw, expanded):
        direct = _check_executable_file(Path(expanded), windows=windows)
        if direct is not None:
            return direct
        return shutil.which(expanded)

    for cmd in (expanded, *extra_names):
        which_hit = shutil.which(cmd)
        if which_hit is not None:
            return which_hit

        if macos:
            for bin_dir in _MACOS_BIN_DIRS:
                cand = Path(bin_dir) / cmd
                if cand.is_file():
                    return str(cand)

        for raw_entry in platform_paths:
            entry_expanded = expand_env_and_user(raw_entry, env=env)
            if not entry_expanded:
                continue
            entry_path = Path(entry_expanded)
            if entry_path.is_file():
                return str(entry_path)
            if entry_path.is_dir():
                hit = _check_executable_file(entry_path / cmd, windows=windows)
                if hit is not None:
                    return hit

    return None


def _candidate_soundfont_dirs(
    *,
    fluidsynth_exe: str | Path | None = None,
    platform: str | None = None,
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> list[Path]:
    dirs: list[Path] = []
    seen: set[Path] = set()

    def _add_dir(raw_dir: str | Path) -> None:
        expanded = expand_env_and_user(raw_dir, env=env)
        if not expanded:
            return
        p = Path(expanded)
        if p not in seen:
            seen.add(p)
            dirs.append(p)

    base_cwd = Path.cwd() if cwd is None else cwd
    _add_dir(base_cwd / "data")

    if fluidsynth_exe:
        fs_path = Path(expand_env_and_user(fluidsynth_exe, env=env))
        fs_dir = fs_path if fs_path.is_dir() else fs_path.parent
        _add_dir(fs_dir)
        _add_dir(fs_dir / "share" / "soundfonts")
        _add_dir(fs_dir.parent / "share" / "soundfonts")

    if is_macos(platform):
        for d in (
            "/opt/homebrew/share/soundfonts",
            "/usr/local/share/soundfonts",
            "~/Library/Audio/Sounds/Banks",
            "/Library/Audio/Sounds/Banks",
        ):
            _add_dir(d)
    elif is_windows(platform):
        for d in (
            "%LOCALAPPDATA%/soundfonts",
            "%USERPROFILE%/soundfonts",
            "C:/soundfonts",
            "C:/ProgramData/soundfonts",
            "C:/msys64/mingw64/share/soundfonts",
            "C:/msys64/ucrt64/share/soundfonts",
        ):
            _add_dir(d)
    else:
        for d in (
            "/usr/share/soundfonts",
            "/usr/share/sounds/sf2",
            "~/.local/share/soundfonts",
        ):
            _add_dir(d)

    return dirs


def soundfont_search_paths(
    *,
    fluidsynth_exe: str | Path | None = None,
    platform: str | None = None,
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> list[Path]:
    """Return ordered candidate SoundFont (.sf2 / .sf3) file paths for the active OS."""
    dirs = _candidate_soundfont_dirs(
        fluidsynth_exe=fluidsynth_exe,
        platform=platform,
        cwd=cwd,
        env=env,
    )
    results: list[Path] = []
    seen: set[Path] = set()

    def _add_file(path: Path) -> None:
        if path not in seen:
            seen.add(path)
            results.append(path)

    preferred_lower = {name.lower(): idx for idx, name in enumerate(_PREFERRED_SOUNDFONT_NAMES)}

    for d in dirs:
        if d.is_dir():
            try:
                entries = [p for p in d.iterdir() if p.is_file() and p.suffix.lower() in (".sf2", ".sf3")]
            except OSError:
                entries = []

            def _rank(p: Path) -> tuple[int, int, str]:
                low = p.name.lower()
                if low in preferred_lower:
                    return (0, preferred_lower[low], low)
                if low.startswith("generaluser"):
                    return (1, 0, low)
                if p.suffix.lower() == ".sf2":
                    return (2, 0, low)
                return (3, 0, low)

            for p in sorted(entries, key=_rank):
                _add_file(p)

        for name in _PREFERRED_SOUNDFONT_NAMES:
            _add_file(d / name)

    return results


def create_default_ssl_context() -> ssl.SSLContext:
    """Create a default TLS context with certifi/system CA bundle fallback when trust store is empty."""
    ctx = ssl.create_default_context()
    if ctx.cert_store_stats().get("x509_ca", 0) > 0:
        return ctx

    try:
        import certifi  # type: ignore[import-not-found]

        ca_file = Path(certifi.where())
        if ca_file.is_file():
            ctx.load_verify_locations(cafile=str(ca_file))
    except Exception:
        pass

    if ctx.cert_store_stats().get("x509_ca", 0) == 0:
        for candidate in (
            "/etc/ssl/cert.pem",
            "/etc/ssl/certs/ca-certificates.crt",
            "/etc/pki/tls/certs/ca-bundle.crt",
        ):
            if Path(candidate).is_file():
                try:
                    ctx.load_verify_locations(cafile=candidate)
                    if ctx.cert_store_stats().get("x509_ca", 0) > 0:
                        break
                except Exception:
                    continue

    return ctx


def configure_console_io() -> None:
    """Prevent UnicodeEncodeError when printing non-ASCII paths on legacy Windows consoles."""
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(errors="replace")
            except Exception:
                pass
