"""Sidecar CLI entry point (`python -m mtk6235.server` and `mtk6235-sidecar`)."""

from __future__ import annotations

import os
import signal
import sys
from collections.abc import Sequence

# Suppress pygame's stdout banner before any submodule can touch pygame.
os.environ.setdefault("PYGAME_HIDE_SUPPORT_PROMPT", "1")


def _run_stdio_sidecar() -> int:
    os.environ.setdefault("SDL_VIDEODRIVER", "dummy")
    os.environ.setdefault("SDL_AUDIODRIVER", "dummy")

    from .transport import StdioTransport

    transport = StdioTransport.claim_stdio()

    from ..platform import configure_console_io
    from .bridges import SidecarSession

    configure_console_io()

    stop_requested = False

    def _on_signal(_signum: int, _frame: object) -> None:
        nonlocal stop_requested
        stop_requested = True

    for sig_name in ("SIGTERM", "SIGINT"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, _on_signal)
            except (OSError, RuntimeError, ValueError):
                pass

    session = SidecarSession(transport, stop_flag=lambda: stop_requested)
    return session.run()


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)

    if len(args) >= 2 and args[0] == "--protocol" and args[1] == "stdio":
        return _run_stdio_sidecar()

    if args and args[0] == "--protocol":
        proto = args[1] if len(args) > 1 else ""
        print(f"Unsupported sidecar protocol: {proto!r} (expected 'stdio')", file=sys.stderr)
        return 2

    if args and args[0] in ("sd", "firmware", "selftest"):
        from .tools import run_tools_cli

        return run_tools_cli(args)

    if not args or args[0] in ("-h", "--help"):
        print(
            "usage: mtk6235-sidecar (--protocol stdio | sd ... | firmware ... | selftest)\n"
            "commands:\n"
            "  --protocol stdio        Run binary stdio sidecar server\n"
            "  sd {create,export,import}  Offline FAT16 SD card image utilities\n"
            "  firmware probe          Validate and inspect a firmware directory\n"
            "  selftest                Run firmware-free Unicorn ARM926 & CFG self-test",
            file=sys.stderr,
        )
        return 0 if args else 2

    print(f"Unknown arguments: {' '.join(args)}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
