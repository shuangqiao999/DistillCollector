# -*- mode: python ; coding: utf-8 -*-
"""DistillCollector 后端 PyInstaller 打包配置（onedir 模式，PyInstaller 6.x）。

构建：`pyinstaller backend/build.spec --noconfirm`（仓库根执行）
产物：`backend/dist/distill-backend/distill-backend.exe`
随后由 scripts/build_desktop.ps1 拷入 src-tauri/resources/distill-backend/
供 Tauri bundle.resources 随包携带（设计书 §13）。
"""
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files

ROOT = Path(SPECPATH).parent  # 仓库根目录（backend/ 的上一级）

# ── 随包数据 ──
datas = [
    # 前端构建产物（先 npm run build）。冻结后 _mount_static 在 _MEIPASS
    # （onedir → _internal/）下找 distill_web/index.html（见 backend/app/api）。
    (str(ROOT / "dist"), "distill_web"),
]
# certifi CA 证书（httpx 走 HTTPS 调用教师模型端点时需要）
datas += collect_data_files("certifi")

hiddenimports = [
    # uvicorn 动态导入的协议/循环实现（函数内 import，静态分析收集不到）
    "uvicorn.logging",
    "uvicorn.loops.auto",
    "uvicorn.protocols.http.auto",
    "uvicorn.protocols.websockets.auto",
    "uvicorn.lifespan.on",
    "uvicorn.lifespan.off",
]

a = Analysis(
    [str(Path(SPECPATH) / "entry.py")],
    pathex=[str(Path(SPECPATH))],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        "tkinter", "matplotlib", "numpy", "pandas", "scipy",
        "PyQt5", "PySide6", "IPython", "jupyter",
        "mypy", "mypy.platform", "mypy.extensions",
    ],
    noarchive=False,
)

pyz = PYZ(a.pure)

# ── EXE 版本资源（文件属性/任务管理器可见版本号）──
def _exe_version_text() -> str:
    import re
    text = (ROOT / "backend" / "app" / "__init__.py").read_text(encoding="utf-8")
    m = re.search(r'__version__\s*=\s*"(\d+)\.(\d+)\.(\d+)"', text)
    if m is None:
        raise RuntimeError(
            "无法从 backend/app/__init__.py 提取 X.Y.Z 版本号（exe 版本资源需要）")
    major, minor, patch = (int(g) for g in m.groups())
    nums = (major, minor, patch, 0)
    dot = ".".join(str(x) for x in nums)
    return f"""VSVersionInfo(
  ffi=FixedFileInfo(
    filevers={nums},
    prodvers={nums},
    mask=0x3f,
    flags=0x0,
    OS=0x40004,
    fileType=0x1,
    subtype=0x0,
    date=(0, 0)
  ),
  kids=[
    StringFileInfo([
      StringTable('080404B0', [
        StringStruct('CompanyName', 'DistillCollector'),
        StringStruct('FileDescription', 'Distill data collection collector'),
        StringStruct('FileVersion', '{dot}'),
        StringStruct('InternalName', 'distill-backend'),
        StringStruct('OriginalFilename', 'distill-backend.exe'),
        StringStruct('ProductName', 'DistillCollector'),
        StringStruct('ProductVersion', '{dot}'),
      ])
    ]),
    VarFileInfo([VarStruct('Translation', [2052, 1200])])
  ]
)
"""


_version_file = ROOT / "backend" / "distill-version.txt"
_version_file.write_text(_exe_version_text(), encoding="utf-8")

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="distill-backend",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    # console=True：手动/便携运行时有可见启动横幅；Tauri 壳以 CREATE_NO_WINDOW
    # 拉起、不显示控制台，两者不冲突（对齐 Memora v0.17.5 决策）。
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=str(ROOT / "src-tauri" / "icons" / "icon.ico"),
    version=str(_version_file),
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="distill-backend",
)
