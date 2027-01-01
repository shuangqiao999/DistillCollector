"""PyInstaller 入口 — 等价 `python -m app.main`（app.main:main）。

设计书 §7.1 sidecar：桌面模式由 Rust 壳拉起，stdin 首行收 nonce、
DISTILL_HANDSHAKE 指向握手文件、DISTILL_DESKTOP=1 强制鉴权。
"""
import sys
from pathlib import Path

# 冻结运行时 __file__ 在 _internal 下，app 包同级可导入；
# 开发态 pyinstaller 由 spec 的 pathex 提供。
sys.path.insert(0, str(Path(__file__).resolve().parent))

from app.main import main  # noqa: E402

if __name__ == "__main__":
    main()
