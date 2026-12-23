# Lecture to Notes · 本地可视化课程笔记工作台

本地处理课程视频，用 Codex 核对板书、编修课堂 `record`，再生成带来源溯源与离线 KaTeX 公式的中文讲解报告。现已完整支持 **macOS (Apple Silicon)** 与 **Windows (NVIDIA RTX GPU)** 双平台，并内置零额外依赖的 **本地 Web 可视化工作台**。

> 原项目设计来自 `YateChance/lecture-to-notes`，本仓库在此基础上补充了：**本地 Web 可视化工作台、课程中心（选课下载与批量顺序队列）、实时流程拓扑图与进度条、可视化拖拽框选板书 ROI、自由设置保存目录，以及 Windows + NVIDIA RTX CUDA 完整适配**。

---

## 核心特性

- **双平台本地重算力（零 Token 消耗）**
  - **macOS Apple Silicon**：`MLX Whisper`（4-bit）+ `Silero VAD` + `Apple Vision (Swift)` 本地 OCR。
  - **Windows / Linux (NVIDIA RTX GPU)**：`Faster-Whisper`（CTranslate2 CUDA `float16`，无独显自动回退 CPU `int8`）+ `Silero VAD` + `RapidOCR / EasyOCR` 本地 OCR（坐标自动对齐 Apple Vision 归一化格式，下游完全一致）。
- **本地 Web 可视化工作台（零外部框架依赖，仅监听 `127.0.0.1`）**
  - **课程中心 · 选课下载与分析**：支持北航统一认证（SSO）课表同步与 `classroom.msa.buaa.edu.cn` 回放页一键推送（教师机位 / PPT 机位分离），勾选多节课即可按顺序排队完成「仅下载」或「下载并全流程分析」。
  - **实时流程表与拓扑图**：11 阶段 DAG 拓扑图 + 阶段流程表 + 双进度条（本地预处理 vs Codex 精修）+ ASR 5 分钟分块热力进度网格 + SSE 实时终端日志流。
  - **可视化设置保存地址**：支持系统原生文件夹弹窗（macOS Finder / Windows 资源管理器）与网页内置本地目录浏览器，支持任意本地路径或外接硬盘。
  - **可视化拖拽框选板书 ROI**：FFmpeg 实时抽帧预览，鼠标直接拖框确定 `[x0, y0, x1, y1]` 板书区域。
  - **一体化阅读与质检**：网页内直接阅读离线 KaTeX《课程讲解报告》、正式 `record`、板书校订稿、抽帧 OCR 对照画廊与存疑项门禁。
- **隐私与安全边界**：仅绑定本机 `127.0.0.1`；凭据仅存内存不落盘；推送的签名 URL 落盘自动脱敏；`outputs/`、日志、音视频及本地状态文件全部被 `.gitignore` 忽略。

---

## 快速开始

### 1. Windows（NVIDIA RTX 显卡）

前置工具：Python 3.12+、FFmpeg/FFprobe、Node.js 22+、Codex CLI（可选 Poppler 用于教材 PDF 解析）。

```powershell
# 一键安装 CUDA PyTorch、faster-whisper、Silero VAD、RapidOCR 与离线 KaTeX
powershell -ExecutionPolicy Bypass -File .\scripts\setup_windows_rtx.ps1
```

安装完成后，直接双击项目根目录的 **`启动课程笔记工作台.bat`**，浏览器会自动打开 `http://127.0.0.1:18765`。

### 2. macOS（Apple Silicon）

前置工具：Python 3.12+、Node.js 22+、FFmpeg/FFprobe、Poppler、Xcode Command Line Tools (`swiftc`)、已登录的 Codex CLI。

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -e '.[asr,figures]'
npm ci --ignore-scripts
```

直接双击项目根目录的 **`启动课程笔记工作台.command`**（或在终端运行 `python3 web/server.py`），浏览器会自动打开 `http://127.0.0.1:18765`。

---

## 固定流水线（v2）

```text
[原视频登记/校验] ─┬─► [FFmpeg 16kHz 音轨] ─► [Silero VAD] ─► [MLX / Faster-Whisper RTX 分段转写] ─┐
                   ├─► [25s 抽帧 & ROI 裁剪] ────────────────► [Apple Vision / RapidOCR 板书识别] ──┼─► [Codex 分段板书核对] ─► [正式 Record] ─► [讲解报告 & KaTeX] ─► [校验/冻结/可选清理视频]
                   └─► [教材 PDF 页级解析 (可选)] ─────────────────────────────────────────────────┘
```

- **断点续跑与缓存复用**：所有阶段落盘检查点，已完成步骤自动 `REUSE`，全流程冻结后二次验证约 0.3 秒命中缓存。
- **反偷懒语义门禁**：Codex 阶段须通过 `board_review.json`、`record_gate.json`、`report_gate.json` 及全部本地链接校验后才允许定稿和清理大视频。

---

## 目录结构

```text
lecture-to-notes/
├── web/                       # 本地可视化工作台后端 (server.py / buaa_courses.py) 与前端 (index.html / styles.css / app.js)
├── src/lecture_agent/         # 跨平台 CLI、固定流水线、后台监督、Codex 执行器、教材解析与媒体清理
├── scripts/                   # FFmpeg 抽帧、VAD、双引擎 ASR (MLX + Faster-Whisper RTX)、双平台 OCR、KaTeX 渲染与 Windows 安装脚本
├── tools/video_download/      # 直链 HTTP 断点续传与本地文件导入适配器
├── configs/default.yaml       # 默认保存路径、双平台 ASR/抽帧/模型/保留策略配置
├── tests/                     # 回归测试与 Web 工作台测试
├── 启动课程笔记工作台.bat      # Windows 一键启动脚本
└── 启动课程笔记工作台.command  # macOS 一键启动脚本
```

---

## 验证测试

```bash
# macOS / Linux
python3 -m unittest tests/test_web_workbench.py -v
PYTHONPATH=src python3 -m unittest discover -s tests -v

# Windows (PowerShell)
$env:PYTHONUTF8="1"; $env:PYTHONPATH="src"
.\.venv\Scripts\python.exe -m unittest tests/test_web_workbench.py -v
```
