# DistillCollector 桌面版一键构建（Windows）
#
# 用法（仓库根）：powershell -ExecutionPolicy Bypass -File scripts\build_desktop.ps1
# 步骤：前端构建 → PyInstaller onedir → 拷入 Tauri resources → tauri build（NSIS 安装包）
# 产物：src-tauri\target\release\bundle\nsis\*.exe

$ErrorActionPreference = "Stop"
$root = Split-Path $PSScriptRoot -Parent
$py = Join-Path $root ".venv\Scripts\python.exe"

Write-Host "==> [1/4] 前端构建（tsc + vite）" -ForegroundColor Cyan
Push-Location $root
try {
    npm.cmd run build
    if ($LASTEXITCODE -ne 0) { throw "前端构建失败" }
} finally { Pop-Location }

Write-Host "==> [2/4] 后端 PyInstaller onedir 打包" -ForegroundColor Cyan
# 预检 PyInstaller（backend[packaging] 可选组）：缺失时给出明确安装指引
# （不做 stderr 重定向——ErrorActionPreference=Stop 下原生命令 2>&1 会误抛）
& $py -c "import PyInstaller"
if ($LASTEXITCODE -ne 0) {
    $hint = "请先运行: $py -m pip install -e 'backend[dev,packaging]'"
    throw "未安装 PyInstaller。$hint"
}
Push-Location $root
try {
    # --distpath/--workpath 显式指定，避免与前端 dist/ 冲突
    & $py -m PyInstaller backend\build.spec --noconfirm `
        --distpath backend\dist --workpath backend\build
    if ($LASTEXITCODE -ne 0) { throw "PyInstaller 打包失败" }
} finally { Pop-Location }

Write-Host "==> [3/4] 拷贝后端产物到 Tauri resources" -ForegroundColor Cyan
$src = Join-Path $root "backend\dist\distill-backend"
$res = Join-Path $root "src-tauri\resources\distill-backend"
if (-not (Test-Path (Join-Path $src "distill-backend.exe"))) {
    throw "未找到后端产物 $src\distill-backend.exe"
}
if (Test-Path $res) { Remove-Item -Recurse -Force $res }
New-Item -ItemType Directory -Path $res -Force | Out-Null
Copy-Item -Recurse -Force (Join-Path $src "*") $res

Write-Host "==> [4/4] Tauri 安装包构建（NSIS）" -ForegroundColor Cyan
Push-Location $root
try {
    npx.cmd tauri build
    if ($LASTEXITCODE -ne 0) { throw "Tauri 构建失败" }
} finally { Pop-Location }

Write-Host ""
Write-Host "构建完成。安装包位于 src-tauri\target\release\bundle\nsis\" -ForegroundColor Green
