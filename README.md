# DistillCollector · 蒸馏数据收集器

本地优先的桌面应用：**题集导入 → 教师模型收集 → 人工复核 → 质量门禁 → SFT 数据集导出**，
为模型蒸馏产出可直接用于训练的 `distillation_dataset.jsonl`（messages 格式，兼容 LLaMA-Factory 等主流 SFT 管线）。

设计书：[`蒸馏数据收集平台.md`](蒸馏数据收集平台.md) · 审查报告与实现决策：[`docs/00-设计书审查.md`](docs/00-设计书审查.md) · 安全合规：[`docs/合规清单.md`](docs/合规清单.md)

## 架构

```text
Tauri 2 薄壳（src-tauri/）          FastAPI sidecar（backend/）
├─ 窗口/托盘/单实例                ├─ 解析/映射/预览/入库（两阶段）
├─ sidecar 生命周期：              ├─ 教师模型收集（并发/重试/恢复）
│  nonce(stdin) → 握手文件 →      ├─ 复核抽检标记
│  探活 → 导航 127.0.0.1:{port}   ├─ 质量门禁 + JSONL/manifest 导出
└─ Job Object 孤儿回收             └─ SQLite(WAL) + ~/.distill-collector/
         React 前端（src/）——生产构建由后端同源承载 dist/ 并注入 token
```

- **前端**：React 19 + TypeScript + Vite + Tailwind v4 + Zustand + TanStack Query；SSE 进度用 fetch reader（带 Bearer 头）。
  设置页内置供应商预设（DeepSeek/Kimi/智谱/百炼/硅基流动/火山/千帆/混元/OpenAI/Ollama/LM Studio/自定义），
  一键拉取模型列表并缓存；新建项目可直接下拉选择模型，全局教师 Key 跨项目复用（项目级优先）。
- **后端**：FastAPI + SQLModel + SQLite(WAL) + httpx；教师端点支持 OpenAI 兼容与 Ollama 原生。
- **安全**：仅绑 127.0.0.1、随机端口、一次性 nonce 换 token、路径白名单、PII 脱敏（详见合规清单）。

## 开发

环境：Python 3.11+、Node 20+、Rust（仅打包桌面壳需要）。

```powershell
# 1) 后端
python -m venv .venv
.venv\Scripts\pip install -e "backend[dev]"   # 可选加 [keyring]：系统密钥库存 API Key
$env:DISTILL_PORT = "8710"                    # 开发固定端口（避开 8700）
.venv\Scripts\python -m uvicorn app.api:app --host 127.0.0.1 --port 8710
#   （工作目录 backend/）

# 2) 前端（另开终端，仓库根）
npm install
npm run dev                                  # http://localhost:5173，/api 代理到 8710

# 3) 桌面壳开发模式（可选；后端需已按步骤 1 启动）
npm run tauri dev
```

开发模式鉴权豁免（无 nonce 即开发模式）；桌面模式强制 Bearer token。

## 测试

```powershell
# 后端单测（100+ 用例：解析/导入/收集/导出/鉴权/门禁/设置）
cd backend; ..\.venv\Scripts\python -m pytest -q

# 前端类型检查 + 构建
npm run build
```

## 打包桌面版（Windows）

```powershell
# 首次：安装打包依赖（PyInstaller）
.venv\Scripts\pip install -e "backend[dev,packaging]"

# 一键：前端 → PyInstaller onedir → Tauri resources → NSIS 安装包
powershell -ExecutionPolicy Bypass -File scripts\build_desktop.ps1
# 产物：src-tauri\target\release\bundle\nsis\*.exe

# 冻结产物 E2E 冒烟（假教师服务器 + 全链路 + 鉴权 + 优雅停机）
.venv\Scripts\python scripts\e2e_frozen.py
```

## 目录结构

```text
├─ src-tauri/           # Tauri 壳：sidecar 生命周期/托盘/单实例/Job Object
├─ src/                 # React 前端（pages: Projects/Import/Collect/Review/Export/Usage/Settings）
├─ backend/             # FastAPI sidecar（api/domain/services/infra/models）
│  ├─ build.spec        # PyInstaller onedir 配置
│  └─ entry.py          # 冻结入口
├─ scripts/             # 图标生成/桌面构建/冻结 E2E
├─ docs/                # 设计书审查、合规清单
└─ 蒸馏数据收集平台.md   # 设计书
```

## 数据与隐私

- 全部数据仅存本机：`~/.distill-collector/`（data.db + uploads/ + exports/ + logs/ + secrets.json）。
- 唯一对外网络调用：用户配置的教师模型端点（设置页「拉取模型列表」亦仅访问该端点）。
- API Key（项目级/全局教师）优先存系统密钥库，降级本地文件；掩码展示、只写不读回。
- 导出默认 PII 脱敏（手机号/邮箱/身份证/银行卡 → 占位符或整条剔除），统计写入 manifest。

## 开源协议

本项目基于 [MIT License](LICENSE) 开源——可自由使用、修改、分发，包括商业场景；请保留版权与许可声明。
