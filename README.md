# Lecture to Notes

本地处理课程视频，用 Codex 核对板书、编修课堂 `record`，再生成带来源溯源与离线 KaTeX 公式的中文讲解报告。支持 **macOS（Apple Silicon）** 与 **Windows（NVIDIA RTX GPU）** 双平台，内置零外部依赖的 **本地 Web 可视化工作台**，也保留完整 CLI 固定流水线。

语义模型默认使用 Codex CLI（可在网页「设置页」可视化切换任意可用模型、推理强度、Sandbox 模式与 CLI 路径，自动同步 `configs/default.yaml` 与 `.codex/config.toml`）。下载、FFmpeg、VAD、语音识别、OCR、时间轴、缓存和后台监督均由本地代码执行，不消耗大模型 Token；音视频在处理期间临时保留，报告确认并校验通过后可按策略自动清理，图片、转写、教材、来源哈希与离线报告持久保留在本机。

---

## 核心特性

### 1. 本地 Web 可视化工作台（`web/`）
零第三方 Web 框架依赖（纯 Python 标准库后端 + 原生前端），仅绑定本机 `127.0.0.1:18765`，直接调用本地 GPU 与文件系统：
- **课程中心 · 选课下载与分析**：支持北航统一认证（SSO）拉取本学期全部课程与历次课次，或通过 `classroom.msa.buaa.edu.cn` 回放页一键推送教师机位 / PPT 机位视频流；支持勾选多节课进入**顺序批量队列**（「仅下载」或「下载并全流程分析」，避免并发占满显存）。
- **可视化流程拓扑图与进度表**：11 阶段多轨流程图 + 阶段流程表 + 双进度条（本地预处理 vs Codex 语义精修）+ ASR 5 分钟分块热力进度网格 + SSE 实时终端日志流。
- **可视化设置保存目录**：支持系统原生弹窗（macOS Finder / Windows 资源管理器）与网页内置本地目录树浏览器，自由指定任意本地目录或外接硬盘，同时统一索引多个历史保存根目录。
- **可视化拖拽框选板书 ROI**：FFmpeg 实时抽取指定时间点视频帧，鼠标直接拖框确定 `[x0, y0, x1, y1]` 板书裁剪区域。
- **环境体检与一体化阅读器**：可视化 `doctor` 面板（含 NVIDIA RTX 显存 / CUDA 与 Apple Silicon 状态），网页内直接阅读离线 KaTeX《课程讲解报告》、正式 `record`、板书校订稿、抽帧 OCR 对照画廊与质量门禁。

### 2. 双平台本地重算力引擎（自动切换）

| 能力模块 | macOS（Apple Silicon） | Windows / Linux（NVIDIA RTX GPU） |
|---|---|---|
| 语音活动检测 | Silero VAD | Silero VAD |
| 本地语音转写（ASR） | `mlx-whisper`（本地 4-bit 权重） | `faster-whisper`（CTranslate2 CUDA `float16`，无独显自动回退 CPU `int8`） |
| 本地板书 OCR | `Apple Vision`（`scripts/board_ocr.swift`） | `RapidOCR (ONNXRuntime)` / `EasyOCR (CUDA)`（自动对齐 Apple Vision 归一化坐标） |
| 媒体与文档 | FFmpeg / FFprobe / Poppler / Node + KaTeX | FFmpeg / FFprobe / Poppler / Node + KaTeX |
| 一键启动工作台 | 双击 `启动课程笔记工作台.command` | 双击 `启动课程笔记工作台.bat` |

### 3. 已验证结果
动力系统第 5 周课程视频（约 2 小时 29 分钟）已完成下载、30 段语音转写、893 组抽帧/OCR、5 段板书核对、正式 `record` 与课程讲解报告，5,479 个本地链接检查全部通过；固定缓存后重复运行约 0.3 秒完成校验，零模型调用。详见 [流程说明](docs/WORKFLOW.md) 与 [本次验证记录](docs/WORKFLOW_VALIDATION.md)。

---

## 快速开始

### Windows（NVIDIA RTX 显卡）

前置工具：Python 3.12+、FFmpeg/FFprobe、Node.js 22+、已登录的 Codex CLI（可选 Poppler 用于教材 PDF 页级解析）。

```powershell
# 可选：通过 winget 快速补齐前置工具
winget install Python.Python.3.12 Gyan.FFmpeg OpenJS.NodeJS.LTS
npm i -g @openai/codex

# 克隆并一键安装 RTX CUDA 环境（PyTorch CUDA 12.4 + faster-whisper + Silero VAD + RapidOCR + KaTeX）
git clone https://github.com/YateChance/lecture-to-notes.git
cd lecture-to-notes
powershell -ExecutionPolicy Bypass -File .\scripts\setup_windows_rtx.ps1
```

安装完成后，直接双击根目录的 **`启动课程笔记工作台.bat`**，浏览器会自动打开 `http://127.0.0.1:18765`。

### macOS（Apple Silicon）

前置工具：Python 3.12+、Node.js 22.12+、FFmpeg/FFprobe、Poppler（`pdfinfo`/`pdftotext`/`pdftoppm`）、Xcode Command Line Tools（`swiftc`）及已登录的 Codex CLI。

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -e '.[asr,figures]'
export LECTURE_AGENT_PYTHON="$PWD/.venv/bin/python"
npm ci --ignore-scripts
./bin/lecture-agent doctor
```

本机已有共享环境时可直接复用 `~/.local/share/codex-course-tools/venv/bin/python`；MLX Whisper 模型权重放在 `runtime.model_cache/asr.model`。

直接双击根目录的 **`启动课程笔记工作台.command`**（或运行 `python3 web/server.py`）打开可视化工作台。

---

## 固定流水线 v2

```text
[原视频登记/校验] ─┬─► [FFmpeg 16kHz 音轨] ─► [Silero VAD] ─► [MLX / Faster-Whisper 分段转写] ─┐
                   ├─► [25s 抽帧 & ROI 裁剪] ────────────────► [Apple Vision / RapidOCR 识别] ──┼─► [Codex 分段板书核对] ─► [正式 Record] ─► [讲解报告 & KaTeX] ─► [校验/冻结/清理]
                   └─► [教材 PDF 页级解析 (可选)] ──────────────────────────────────────────────┘
```

- **断点续跑与指纹缓存**：每阶段落盘检查点，未完成自动接续、有效阶段直接 `REUSE`；全部完成后写入 `frozen.json` 指纹，防止重复花费或误覆盖人工编修。
- **严格语义门禁**：Codex 阶段必须写出 `board_review.json`、`record_gate.json`、`report_gate.json`（及可选 `textbook_review.json`）并通过离线链接与公式检查后才能定稿。

---

## 命令行（CLI）快速参考

除了 Web 可视化工作台，所有能力仍支持通过 CLI 调用（Windows 下将 `./bin/lecture-agent` 替换为 `.\.venv\Scripts\python.exe -m lecture_agent.cli`）：

```bash
# 1. 环境体检
./bin/lecture-agent doctor

# 2. 初始化课程（支持 --output-dir 自定义保存根目录）
./bin/lecture-agent pipeline init \
  --subject '示例课程' --week 1 --session 1 \
  --title '核心内容' --date 2026-10-31 \
  --roi 0 0 1920 1080

# 3. 登记视频并后台下载 + 自动接续流水线
./bin/lecture-agent download plan --source '/实际路径/video.mp4' --lesson '示例课程/第01周（1）-核心内容'
./bin/lecture-agent background start --lesson '示例课程/第01周（1）-核心内容' --stage download --continue-pipeline -- \
  ./bin/lecture-agent download fetch --request 'outputs/.download_requests/实际请求ID.json'

# 4. 可选：挂载教材 PDF 指定页（区分 PDF 物理页与纸书印刷页）
./bin/lecture-agent pipeline documents --lesson '示例课程/第01周（1）-核心内容' \
  --source '/实际路径/教材.pdf' --id textbook --title '实际教材名称' \
  --pages 10 20 --visual-pages 10 15 20 --printed-offset 8

# 5. 查看状态、校验、冻结缓存与清理大体积音视频
./bin/lecture-agent pipeline plan --lesson '示例课程/第01周（1）-核心内容'
./bin/lecture-agent pipeline run  --lesson '示例课程/第01周（1）-核心内容'
./bin/lecture-agent verify        --lesson '示例课程/第01周（1）-核心内容'
./bin/lecture-agent pipeline freeze  --lesson '示例课程/第01周（1）-核心内容'
./bin/lecture-agent pipeline cleanup --lesson '示例课程/第01周（1）-核心内容'
```

`retention.delete_media_after_verified_report` 默认开启：报告、教材融合与本地链接检查全部通过后自动清理课内音视频，并保留 `09_quality/media_cleanup.json`、`01_audio/audio_manifest.json` 及视频 SHA-256 来源记录。

---

## 隐私与安全边界

- Web 工作台**仅监听本机 `127.0.0.1`**，不对外暴露服务。
- 课程同步输入的账号密码仅驻留服务端内存，**不写入磁盘或日志**，仅直连学校官方 SSO 接口，不发送给大模型或任何第三方。
- 回放页推送的临时签名视频链接落盘时自动脱敏；`outputs/`、模型权重、音视频、日志、`.web_state.json`、`.web_pushed_streams.json` 及凭证文件均已被 `.gitignore` 忽略，不提交至 GitHub。

---

## 文件结构

```text
web/                       本地 Web 可视化工作台（server.py、buaa_courses.py、前端界面）
src/lecture_agent/         跨平台 CLI、固定流程、后台监督、Codex 执行器、分段板书核对、教材解析与媒体清理
scripts/                   FFmpeg、VAD、双引擎 ASR、Apple Vision / Windows OCR、时间轴、离线渲染、RTX 安装脚本
tools/video_download/      直链 HTTP 断点续传与本地文件导入适配器
configs/                   默认配置（default.yaml，含 outputs_dir、双平台 ASR 与保留策略）
agent/workflow.md          Codex 按固定流程操作的规范
docs/                      流程说明、实施计划与验证记录
tests/                     无需调用大模型的回归测试与 Web 工作台测试
启动课程笔记工作台.bat      Windows 一键启动脚本
启动课程笔记工作台.command  macOS 一键启动脚本
```

单节课程数据目录结构（默认位于 `outputs/<课程>/第NN周（i）-核心内容/`，可在工作台自由修改保存根目录）：

```text
00_sources/              原视频与下载来源登记（SHA-256）
01_audio/                16kHz 单声道音轨及元信息
02_frames/               全画面抽帧、板书 ROI 裁剪、真实 PTS 索引
03_board/                原始 OCR、分段核对、板书文字与公式
04_transcripts/          ASR 5 分钟检查点、原始及清理字幕、审计
05_documents/            可选教材页级解析与页面图
06_timeline/             毫秒事件与时间窗口汇总
07_record/draft|ready/   候选与正式课堂 record
08_report/               课程讲解报告、离线 HTML 与 KaTeX 字体
09_quality/              存疑项、完成门禁、链接校验与清理回执
_runs/                   模型执行证据、日志、后台任务与冻结指纹
```

---

## 验证测试

```bash
# macOS / Linux
python3 -m unittest tests/test_web_workbench.py -v
PYTHONPATH=src "$LECTURE_AGENT_PYTHON" -m unittest discover -s tests -v
"$LECTURE_AGENT_PYTHON" -m unittest discover -s tools/video_download/tests -v

# Windows (PowerShell)
$env:PYTHONUTF8="1"; $env:PYTHONPATH="src"
.\.venv\Scripts\python.exe -m unittest tests/test_web_workbench.py -v
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```
