"""Entry point: tray GUI by default, ``--once`` for console output."""

from __future__ import annotations

import argparse
from pathlib import Path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="oc-limits-meter",
        description="Трей-метр лимитов OpenCode Go и дневного бюджета (100/30 % месячного лимита).",
    )
    parser.add_argument("--once", action="store_true", help="вывести состояние в консоль и выйти")
    parser.add_argument("--json", action="store_true", help="с --once вывести JSON")
    parser.add_argument("--config", type=Path, default=None, help="путь к config.json")
    autostart = parser.add_mutually_exclusive_group()
    autostart.add_argument(
        "--install-autostart",
        action="store_true",
        help="добавить в автозапуск (Linux: ~/.config/autostart, Windows: папка Startup)",
    )
    autostart.add_argument("--uninstall-autostart", action="store_true", help="убрать из автозапуска")
    args = parser.parse_args(argv)

    if args.install_autostart:
        from .autostart import install_autostart

        path = install_autostart()
        print(f"Автозапуск добавлен: {path}")
        return 0
    if args.uninstall_autostart:
        from .autostart import uninstall_autostart

        path = uninstall_autostart()
        if path is None:
            print("Автозапуск не был настроен — удалять нечего.")
        else:
            print(f"Автозапуск удалён: {path}")
        return 0

    if args.once:
        from .cli import run_once

        return run_once(args.config, as_json=args.json)

    from .ui import run_gui

    return run_gui(args.config)


if __name__ == "__main__":
    raise SystemExit(main())
