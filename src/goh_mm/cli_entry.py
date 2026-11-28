"""GOH Mod Workbench 独立 CLI 冻结入口（CUI 子系统，避免 GUI 主程序弹出控制台黑窗）。"""

from __future__ import annotations

import sys
from collections.abc import Sequence

from goh_mm.cli.main import main as cli_main
from goh_mm.core.stdio import configure_standard_streams


def main(argv: Sequence[str] | None = None) -> int:
    """配置 UTF-8 控制台并分派至工作台命令行接口。"""
    configure_standard_streams()
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] == "--cli":
        args = args[1:]
    return cli_main(args)


if __name__ == "__main__":
    raise SystemExit(main())
