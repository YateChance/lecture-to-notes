<#
.SYNOPSIS
One-click environment setup for Lecture-to-Notes on Windows with NVIDIA RTX GPU.
Creates .venv, installs CUDA-enabled PyTorch + faster-whisper + Silero VAD + RapidOCR,
and installs offline KaTeX rendering assets.
#>
$ErrorActionPreference = "Stop"
$ProjectRoot = Split-Path -Parent $PSScriptRoot
Set-Location $ProjectRoot

Write-Host "=== Lecture-to-Notes Windows (NVIDIA RTX) 环境安装 ===" -ForegroundColor Cyan

# 1. Check Python
$pyCmd = Get-Command python -ErrorAction SilentlyContinue
if (-not $pyCmd) {
    throw "未找到 python，请先安装 Python 3.12+: winget install Python.Python.3.12"
}
python --version

# 2. Check NVIDIA RTX GPU
$smi = Get-Command nvidia-smi -ErrorAction SilentlyContinue
if ($smi) {
    Write-Host "[GPU] 检测到 NVIDIA 显卡：" -ForegroundColor Green
    nvidia-smi --query-gpu=name,memory.total,driver_version --format=csv,noheader
} else {
    Write-Warning "未检测到 nvidia-smi，将安装基础环境并在 CPU int8 模式下运行。"
}

# 3. Check external CLI tools
foreach ($tool in @("ffmpeg", "ffprobe", "node", "npm", "codex")) {
    if (Get-Command $tool -ErrorAction SilentlyContinue) {
        Write-Host "[OK] $tool 已就绪" -ForegroundColor Green
    } else {
        Write-Warning "[缺失] $tool 未在 PATH 中。建议安装：FFmpeg(winget install Gyan.FFmpeg), Node.js(winget install OpenJS.NodeJS.LTS), Codex(npm i -g @openai/codex)"
    }
}

# 4. Create & populate .venv
if (-not (Test-Path ".venv\Scripts\python.exe")) {
    Write-Host "正在创建 Python 虚拟环境 .venv ..." -ForegroundColor Cyan
    python -m venv .venv
}

$VenvPy = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
& $VenvPy -m pip install --upgrade pip

# Install PyTorch with CUDA 12.4 for RTX GPUs
if ($smi) {
    Write-Host "正在安装 PyTorch (CUDA 12.4) 以启用 RTX 加速..." -ForegroundColor Cyan
    & $VenvPy -m pip install torch torchaudio --index-url https://download.pytorch.org/whl/cu124
} else {
    & $VenvPy -m pip install torch torchaudio
}

Write-Host "正在安装项目依赖 (faster-whisper / silero-vad / rapidocr-onnxruntime / Pillow / PyYAML)..." -ForegroundColor Cyan
& $VenvPy -m pip install -e ".[rtx,figures]"

# 5. Install offline KaTeX dependencies
if (Get-Command npm -ErrorAction SilentlyContinue) {
    Write-Host "正在安装离线公式渲染依赖 (KaTeX)..." -ForegroundColor Cyan
    npm ci --ignore-scripts
}

# 6. Run doctor check
Write-Host "`n=== 运行环境自检 (doctor) ===" -ForegroundColor Cyan
$env:PYTHONUTF8 = "1"
$env:PYTHONPATH = Join-Path $ProjectRoot "src"
& $VenvPy -m lecture_agent.cli doctor

Write-Host "`n安装完成！请双击项目根目录的「启动课程笔记工作台.bat」打开可视化网页。" -ForegroundColor Green
