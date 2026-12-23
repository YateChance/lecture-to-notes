#!/usr/bin/env python3
"""Local visual workbench backend for lecture-to-notes.

Zero external Python dependencies required: runs on Python 3.12+ standard library,
and automatically dispatches pipeline/ASR/OCR/Codex tasks using the configured
local runtime Python environment.
"""
from __future__ import annotations

from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlsplit
import argparse
import csv
import importlib.util
import json
import math
import mimetypes
import os
import platform
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import wave

sys.path.insert(0, str(Path(__file__).resolve().parent))
from buaa_courses import BatchQueueManager, BuaaCourseClient

try:
    import yaml  # type: ignore
except ImportError:
    yaml = None

PROJECT_ROOT = Path(__file__).resolve().parents[1]
WEB_DIR = Path(__file__).resolve().parent
CONFIG_PATH = PROJECT_ROOT / 'configs' / 'default.yaml'
WEB_STATE_PATH = PROJECT_ROOT / '.web_state.json'
PREVIEW_DIR = Path(tempfile.gettempdir()) / 'lecture_to_notes_web_previews'
PREVIEW_DIR.mkdir(parents=True, exist_ok=True)

VIDEO_EXTS = {'.mp4', '.mkv', '.mov', '.webm', '.m4v', '.avi', '.ts'}
PDF_EXTS = {'.pdf'}

# In-memory registry of active preview images {token: Path}
PREVIEW_CACHE: dict[str, Path] = {}
STATE_LOCK = threading.Lock()
BUAA_CLIENT = BuaaCourseClient()
BATCH_QUEUE = BatchQueueManager()


# ---------------------------------------------------------------------------
# Lightweight YAML helpers (works with or without PyYAML installed)
# ---------------------------------------------------------------------------

def _parse_scalar(raw: str):
    value = raw.strip()
    if value == '' or value in {'null', 'Null', 'NULL', '~'}:
        return None
    if value in {'true', 'True', 'TRUE'}:
        return True
    if value in {'false', 'False', 'FALSE'}:
        return False
    if (value.startswith("'") and value.endswith("'")) or (value.startswith('"') and value.endswith('"')):
        return value[1:-1]
    if value.startswith('[') and value.endswith(']'):
        inner = value[1:-1].strip()
        if not inner:
            return []
        return [_parse_scalar(part) for part in inner.split(',')]
    try:
        return int(value)
    except ValueError:
        pass
    try:
        return float(value)
    except ValueError:
        pass
    return value


def _fallback_yaml_load(text: str) -> dict:
    """Minimal indentation-based YAML loader covering configs/default.yaml & lesson.yaml."""
    root: dict = {}
    stack: list[tuple[int, object]] = [(-1, root)]
    lines = text.splitlines()
    idx = 0
    while idx < len(lines):
        raw_line = lines[idx]
        idx += 1
        stripped = raw_line.strip()
        if not stripped or stripped.startswith('#'):
            continue
        indent = len(raw_line) - len(raw_line.lstrip(' '))
        while len(stack) > 1 and (indent < stack[-1][0] or (indent == stack[-1][0] and not (stripped.startswith('- ') and isinstance(stack[-1][1], list)))):
            stack.pop()
        container = stack[-1][1]
        if stripped.startswith('- '):
            item_str = stripped[2:].strip()
            if isinstance(container, list):
                if ':' in item_str and not item_str.startswith(("'", '"')):
                    k, v = item_str.split(':', 1)
                    obj: dict = {k.strip(): _parse_scalar(v)}
                    container.append(obj)
                    stack.append((indent + 1, obj))
                else:
                    container.append(_parse_scalar(item_str))
            continue
        if ':' not in stripped:
            continue
        key, rest = stripped.split(':', 1)
        key = key.strip().strip("'\"")
        rest = rest.strip()
        if rest == '':
            # Peek next non-empty line to determine list vs dict (YAML allows list items at >= parent indent)
            next_is_list = False
            for peek in lines[idx:]:
                ps = peek.strip()
                if not ps or ps.startswith('#'):
                    continue
                p_indent = len(peek) - len(peek.lstrip(' '))
                if p_indent >= indent and ps.startswith('- '):
                    next_is_list = True
                break
            child: object = [] if next_is_list else {}
            if isinstance(container, dict):
                container[key] = child
                stack.append((indent, child))
        else:
            if isinstance(container, dict):
                container[key] = _parse_scalar(rest)
    return root


def _dump_scalar(value) -> str:
    if value is None:
        return 'null'
    if isinstance(value, bool):
        return 'true' if value else 'false'
    if isinstance(value, (int, float)):
        return str(value)
    text = str(value)
    if text == '' or any(c in text for c in ':{}[]#,&*!|>\'"%@`') or text in {'true', 'false', 'null'}:
        escaped = text.replace("'", "''")
        return f"'{escaped}'"
    return text


def _fallback_yaml_dump(data, indent: int = 0) -> str:
    prefix = ' ' * indent
    lines: list[str] = []
    if isinstance(data, dict):
        for key, value in data.items():
            if isinstance(value, dict):
                if not value:
                    lines.append(f'{prefix}{key}: {{}}')
                else:
                    lines.append(f'{prefix}{key}:')
                    lines.append(_fallback_yaml_dump(value, indent + 2))
            elif isinstance(value, list):
                if not value:
                    lines.append(f'{prefix}{key}: []')
                elif all(not isinstance(item, (dict, list)) for item in value) and len(value) <= 6 and key in {'board_roi', 'visual_pages'}:
                    lines.append(f'{prefix}{key}:')
                    for item in value:
                        lines.append(f'{prefix}- {_dump_scalar(item)}')
                else:
                    lines.append(f'{prefix}{key}:')
                    for item in value:
                        if isinstance(item, dict):
                            dumped = _fallback_yaml_dump(item, indent + 2).splitlines()
                            if dumped:
                                lines.append(f'{prefix}- {dumped[0].lstrip()}')
                                for sub in dumped[1:]:
                                    lines.append(f'{prefix}  {sub[indent + 2:]}')
                        elif isinstance(item, list):
                            inner = ', '.join(_dump_scalar(x) for x in item)
                            lines.append(f'{prefix}- [{inner}]')
                        else:
                            lines.append(f'{prefix}- {_dump_scalar(item)}')
            else:
                lines.append(f'{prefix}{key}: {_dump_scalar(value)}')
    return '\n'.join(lines)


def load_yaml(path: Path) -> dict:
    text = path.read_text(encoding='utf-8')
    if yaml is not None:
        return yaml.safe_load(text) or {}
    return _fallback_yaml_load(text)


def save_yaml(path: Path, data: dict) -> None:
    if yaml is not None:
        text = yaml.safe_dump(data, allow_unicode=True, sort_keys=False)
    else:
        text = _fallback_yaml_dump(data) + '\n'
    tmp = path.with_suffix(path.suffix + '.tmp')
    tmp.write_text(text, encoding='utf-8')
    tmp.replace(path)


def read_json(path: Path, default=None):
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return default


def write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + '.tmp')
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')
    tmp.replace(path)


# ---------------------------------------------------------------------------
# Configuration, runtime resolution, and workspace roots
# ---------------------------------------------------------------------------

def load_config() -> dict:
    if CONFIG_PATH.is_file():
        return load_yaml(CONFIG_PATH)
    return {
        'schema_version': '1.0',
        'outputs_dir': 'outputs',
        'default_lesson': '',
        'runtime': {
            'python': '~/.local/share/codex-course-tools/venv/bin/python',
            'model_cache': '~/.local/share/codex-course-tools/models',
        },
        'asr': {'model': 'whisper-large-v3-turbo-4bit', 'language': 'zh', 'chunk_seconds': 300},
        'frames': {'sample_seconds': 25},
        'agent': {'editing_provider': 'codex_workspace', 'model': 'gpt-6.1-terra', 'reasoning_effort': 'medium'},
        'retention': {'delete_media_after_verified_report': True},
    }


def load_web_state() -> dict:
    data = read_json(WEB_STATE_PATH, {})
    if not isinstance(data, dict):
        data = {}
    data.setdefault('extra_roots', [])
    return data


def save_web_state(state: dict) -> None:
    with STATE_LOCK:
        write_json(WEB_STATE_PATH, state)


def resolve_outputs_dir(cfg: dict | None = None) -> Path:
    cfg = cfg or load_config()
    raw = os.environ.get('LECTURE_AGENT_OUTPUTS_DIR') or cfg.get('outputs_dir', 'outputs')
    path = Path(str(raw)).expanduser()
    return (path if path.is_absolute() else PROJECT_ROOT / path).resolve()


def all_workspace_roots() -> list[Path]:
    roots: list[Path] = []
    seen: set[str] = set()
    candidates = [resolve_outputs_dir(), (PROJECT_ROOT / 'outputs').resolve()]
    for raw in load_web_state().get('extra_roots', []):
        try:
            candidates.append(Path(raw).expanduser().resolve())
        except OSError:
            continue
    for path in candidates:
        key = str(path)
        if key not in seen:
            seen.add(key)
            roots.append(path)
    return roots


def register_workspace_root(path: Path) -> None:
    resolved = str(path.expanduser().resolve())
    default_resolved = str((PROJECT_ROOT / 'outputs').resolve())
    if resolved == default_resolved:
        return
    state = load_web_state()
    extras = [str(Path(p).expanduser().resolve()) for p in state.get('extra_roots', [])]
    if resolved not in extras:
        extras.append(resolved)
        state['extra_roots'] = extras
        save_web_state(state)


def resolve_runtime_python(cfg: dict | None = None) -> str:
    cfg = cfg or load_config()
    candidates = [
        os.environ.get('LECTURE_AGENT_PYTHON'),
        str(PROJECT_ROOT / '.venv/Scripts/python.exe') if sys.platform == 'win32' else None,
        str(PROJECT_ROOT / '.venv/bin/python'),
        cfg.get('runtime', {}).get('python'),
        sys.executable,
    ]
    for item in candidates:
        if not item:
            continue
        p = Path(str(item)).expanduser()
        if p.is_file() and os.access(p, os.X_OK):
            return str(p)
    return sys.executable


def runtime_env(cfg: dict | None = None) -> dict[str, str]:
    cfg = cfg or load_config()
    env = os.environ.copy()
    env['PYTHONUTF8'] = '1'
    env['PYTHONIOENCODING'] = 'utf-8'
    env['LECTURE_AGENT_PYTHON'] = resolve_runtime_python(cfg)
    env['LECTURE_AGENT_OUTPUTS_DIR'] = str(resolve_outputs_dir(cfg))
    src = str(PROJECT_ROOT / 'src')
    env['PYTHONPATH'] = f'{src}{os.pathsep}{env["PYTHONPATH"]}' if env.get('PYTHONPATH') else src
    return env


def disk_usage_info(path: Path) -> dict:
    probe = path
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    try:
        usage = shutil.disk_usage(probe)
        return {
            'total_bytes': usage.total,
            'used_bytes': usage.used,
            'free_bytes': usage.free,
            'free_gb': round(usage.free / (1024 ** 3), 2),
            'total_gb': round(usage.total / (1024 ** 3), 2),
        }
    except OSError:
        return {'total_bytes': 0, 'used_bytes': 0, 'free_bytes': 0, 'free_gb': 0, 'total_gb': 0}


# ---------------------------------------------------------------------------
# Environment doctor
# ---------------------------------------------------------------------------

def resolve_codex_bin(cfg: dict | None = None) -> str | None:
    cfg = cfg or load_config()
    custom = str((cfg.get('agent') or {}).get('codex_bin') or os.environ.get('LECTURE_CODEX_BIN') or '').strip()
    if custom:
        cand = Path(custom).expanduser()
        if cand.is_file():
            return str(cand)
        found = shutil.which(custom)
        if found:
            return found
        return None
    names = ['codex.cmd', 'codex.exe', 'codex'] if sys.platform == 'win32' else ['codex']
    for name in names:
        found = shutil.which(name)
        if found:
            return found
    return None


def discover_codex_models(cfg: dict | None = None) -> dict:
    cfg = cfg or load_config()
    agent_cfg = cfg.get('agent') or {}
    codex_bin = resolve_codex_bin(cfg)
    version = ''
    if codex_bin:
        try:
            out = subprocess.check_output([codex_bin, '--version'], text=True, timeout=6, stderr=subprocess.STDOUT)
            version = out.strip().splitlines()[0] if out.strip() else ''
        except Exception as err:
            version = f'检测失败: {err}'

    models: list[dict] = []
    cache_path = Path.home() / '.codex/models_cache.json'
    cache_found = False
    try:
        if cache_path.is_file():
            cache_found = True
            raw = json.loads(cache_path.read_text(encoding='utf-8'))
            for m in raw.get('models', []):
                slug = m.get('slug')
                if not slug:
                    continue
                efforts = [e.get('effort') for e in (m.get('supported_reasoning_levels') or []) if e.get('effort')]
                models.append({
                    'slug': slug,
                    'display_name': m.get('display_name') or slug,
                    'efforts': efforts or ['low', 'medium', 'high'],
                    'from_cache': True,
                })
    except OSError:
        pass

    # Merge sensible fallback presets without duplicating discovered slugs
    seen = {m['slug'] for m in models}
    for slug, label in [
        ('gpt-6.1-terra', 'gpt-6.1-terra (原项目默认)'),
        ('gpt-5.4', 'gpt-5.4'),
        ('gpt-5.3-codex', 'gpt-5.3-codex'),
        ('o3', 'o3'),
    ]:
        if slug not in seen:
            models.append({'slug': slug, 'display_name': label, 'efforts': ['low', 'medium', 'high', 'xhigh'], 'from_cache': False})

    user_toml_default = {}
    user_toml = Path.home() / '.codex/config.toml'
    try:
        if user_toml.is_file():
            txt = user_toml.read_text(encoding='utf-8', errors='replace')
            m_mod = re.search(r'^\s*model\s*=\s*"([^"]+)"', txt, re.M)
            m_eff = re.search(r'^\s*model_reasoning_effort\s*=\s*"([^"]+)"', txt, re.M)
            if m_mod:
                user_toml_default['model'] = m_mod.group(1)
            if m_eff:
                user_toml_default['reasoning_effort'] = m_eff.group(1)
    except OSError:
        pass

    return {
        'codex_bin': codex_bin,
        'version': version,
        'cache_found': cache_found,
        'cache_path': str(cache_path),
        'user_config_defaults': user_toml_default,
        'models': models,
        'current_agent': agent_cfg,
    }


def sync_project_codex_toml(agent_cfg: dict) -> None:
    toml_path = PROJECT_ROOT / '.codex/config.toml'
    toml_path.parent.mkdir(parents=True, exist_ok=True)
    lines = []
    model = str(agent_cfg.get('model') or '').strip()
    effort = str(agent_cfg.get('reasoning_effort') or '').strip()
    sandbox = str(agent_cfg.get('sandbox') or '').strip()
    if model:
        lines.append(f'model = "{model}"')
    if effort:
        lines.append(f'model_reasoning_effort = "{effort}"')
    if sandbox and sandbox != 'workspace-write':
        lines.append(f'sandbox_mode = "{sandbox}"')
    toml_path.write_text(('\n'.join(lines) + '\n') if lines else '# Using default ~/.codex/config.toml\n', encoding='utf-8')


def detect_nvidia_gpu() -> dict | None:
    smi = shutil.which('nvidia-smi')
    if not smi:
        return None
    try:
        out = subprocess.check_output(
            [smi, '--query-gpu=name,memory.total,memory.free,driver_version', '--format=csv,noheader,nounits'],
            text=True, timeout=5, stderr=subprocess.DEVNULL,
        ).strip()
        if not out:
            return None
        parts = [p.strip() for p in out.splitlines()[0].split(',')]
        return {
            'name': parts[0] if len(parts) > 0 else 'NVIDIA GPU',
            'vram_total_mb': int(float(parts[1])) if len(parts) > 1 else 0,
            'vram_free_mb': int(float(parts[2])) if len(parts) > 2 else 0,
            'driver': parts[3] if len(parts) > 3 else '',
        }
    except Exception:
        return None


def run_doctor() -> dict:
    cfg = load_config()
    py = resolve_runtime_python(cfg)
    cache = Path(str(cfg.get('runtime', {}).get('model_cache', '~/.local/share/codex-course-tools/models'))).expanduser()
    asr_model = cfg.get('asr', {}).get('model', 'whisper-large-v3-turbo-4bit')
    win_model = cfg.get('asr', {}).get('windows_model', 'large-v3-turbo')
    ocr_bin = Path(str(cfg.get('runtime', {}).get('ocr_binary', '~/.local/share/codex-course-tools/board-ocr'))).expanduser()
    is_mac = sys.platform == 'darwin'

    pkg_names = ['yaml', 'mlx_whisper', 'faster_whisper', 'silero_vad', 'rapidocr_onnxruntime', 'easyocr', 'torch', 'PIL', 'markdown2', 'matplotlib']
    packages = {name: False for name in pkg_names}
    cuda_ready = False
    cuda_device_name = ''
    try:
        probe_code = (
            "import importlib.util, json; "
            f"names={pkg_names!r}; "
            "pkgs={n: importlib.util.find_spec(n) is not None for n in names}; "
            "cuda=False; dev='';\n"
            "if pkgs.get('torch'):\n"
            "  try:\n"
            "    import torch; cuda=bool(torch.cuda.is_available()); dev=torch.cuda.get_device_name(0) if cuda else ''\n"
            "  except Exception: pass\n"
            "print(json.dumps({'pkgs': pkgs, 'cuda': cuda, 'dev': dev}))"
        )
        out = subprocess.check_output([py, '-c', probe_code], text=True, timeout=15, stderr=subprocess.DEVNULL)
        parsed = json.loads(out.strip())
        packages.update(parsed.get('pkgs', {}))
        cuda_ready = bool(parsed.get('cuda'))
        cuda_device_name = parsed.get('dev', '')
    except Exception:
        for name in list(packages):
            packages[name] = importlib.util.find_spec(name) is not None

    binaries = {
        name: shutil.which(name)
        for name in ['ffmpeg', 'ffprobe', 'node', 'swiftc', 'codex', 'pdfinfo', 'pdftotext', 'pdftoppm', 'nvidia-smi']
    }
    katex_ready = (PROJECT_ROOT / 'node_modules/katex/dist/katex.js').is_file()
    asr_weights_ready = (cache / asr_model / 'weights.safetensors').is_file()
    ocr_compiled = ocr_bin.is_file()
    nvidia_gpu = detect_nvidia_gpu()

    chip = platform.processor() or platform.machine()
    if is_mac:
        try:
            chip = subprocess.check_output(['sysctl', '-n', 'machdep.cpu.brand_string'], text=True, timeout=2).strip() or chip
        except Exception:
            pass
    elif nvidia_gpu:
        chip = f"{nvidia_gpu['name']} ({round(nvidia_gpu['vram_total_mb'] / 1024, 1)} GB VRAM)"

    checks = [
        {'id': 'python', 'label': '运行环境 Python', 'ok': bool(py), 'detail': py, 'category': 'core'},
        {'id': 'ffmpeg', 'label': 'FFmpeg / FFprobe', 'ok': bool(binaries['ffmpeg'] and binaries['ffprobe']),
         'detail': binaries['ffmpeg'] or '未找到 ffmpeg（Windows 可用 winget install Gyan.FFmpeg）', 'category': 'media'},
        {'id': 'node', 'label': 'Node.js & KaTeX 离线公式', 'ok': bool(binaries['node'] and katex_ready),
         'detail': f"{binaries['node'] or '缺少 node'} · {'KaTeX 已就绪' if katex_ready else '需执行 npm ci --ignore-scripts'}", 'category': 'render'},
    ]
    if is_mac:
        checks.extend([
            {'id': 'swift', 'label': 'Apple Vision OCR (Swift)', 'ok': bool(ocr_compiled or binaries['swiftc']),
             'detail': str(ocr_bin) if ocr_compiled else ('swiftc 就绪（首次自动编译）' if binaries['swiftc'] else '缺少 swiftc'), 'category': 'ocr'},
            {'id': 'asr_model', 'label': f'MLX Whisper 权重 ({asr_model})', 'ok': asr_weights_ready,
             'detail': str(cache / asr_model), 'category': 'asr'},
            {'id': 'asr_pkgs', 'label': 'Python 依赖 (mlx_whisper / silero_vad / PIL)', 'ok': bool(packages['mlx_whisper'] and packages['silero_vad'] and packages['PIL']),
             'detail': ', '.join(f'{k}:{"✓" if packages[k] else "✗"}' for k in ['yaml', 'mlx_whisper', 'silero_vad', 'PIL', 'markdown2']), 'category': 'asr'},
        ])
    else:
        gpu_detail = (
            f"{nvidia_gpu['name']} · 显存 {nvidia_gpu['vram_free_mb']}/{nvidia_gpu['vram_total_mb']} MB · 驱动 {nvidia_gpu['driver']} · PyTorch CUDA: {'✓' if cuda_ready else '✗'}"
            if nvidia_gpu else '未检测到 NVIDIA RTX 显卡（将回退 CPU 模式）'
        )
        ocr_ok = bool(packages['rapidocr_onnxruntime'] or packages['easyocr'])
        ocr_detail = 'rapidocr-onnxruntime 就绪' if packages['rapidocr_onnxruntime'] else ('easyocr (CUDA) 就绪' if packages['easyocr'] else '未安装 rapidocr-onnxruntime 或 easyocr')
        checks.extend([
            {'id': 'gpu', 'label': 'NVIDIA RTX GPU & CUDA 加速', 'ok': bool(nvidia_gpu and cuda_ready), 'detail': gpu_detail, 'category': 'gpu'},
            {'id': 'asr_win', 'label': f'RTX 本地语音转写 (faster-whisper / {win_model})', 'ok': bool(packages['faster_whisper'] and packages['silero_vad'] and packages['PIL']),
             'detail': ', '.join(f'{k}:{"✓" if packages[k] else "✗"}' for k in ['faster_whisper', 'silero_vad', 'torch', 'PIL', 'yaml', 'markdown2']), 'category': 'asr'},
            {'id': 'ocr_win', 'label': '本地板书 OCR (RapidOCR / EasyOCR)', 'ok': ocr_ok, 'detail': ocr_detail, 'category': 'ocr'},
        ])

    codex_bin = resolve_codex_bin(cfg)
    agent_model_label = (cfg.get('agent') or {}).get('model') or '默认配置'
    checks.extend([
        {'id': 'poppler', 'label': '教材 PDF 工具 (Poppler)', 'ok': bool(binaries['pdfinfo'] and binaries['pdftotext'] and binaries['pdftoppm']),
         'detail': binaries['pdfinfo'] or '未安装 poppler（处理教材 PDF 时需要）', 'category': 'docs'},
        {'id': 'codex', 'label': f'Codex CLI ({agent_model_label})', 'ok': bool(codex_bin),
         'detail': codex_bin or '未找到 codex CLI（npm i -g @openai/codex，或在设置页手动指定路径）', 'category': 'ai'},
    ])
    return {
        'project': str(PROJECT_ROOT),
        'outputs_dir': str(resolve_outputs_dir(cfg)),
        'platform': f'{platform.system()} {platform.release()} ({chip})',
        'os_family': 'macos' if is_mac else ('windows' if sys.platform == 'win32' else 'linux'),
        'gpu': nvidia_gpu,
        'cuda_ready': cuda_ready,
        'cuda_device_name': cuda_device_name,
        'python': py,
        'binaries': binaries,
        'packages': packages,
        'katex_ready': katex_ready,
        'asr_weights_ready': asr_weights_ready,
        'model_cache': str(cache),
        'agent': cfg.get('agent', {}),
        'disk': disk_usage_info(resolve_outputs_dir(cfg)),
        'checks': checks,
        'ready_count': sum(1 for c in checks if c['ok']),
        'total_count': len(checks),
    }


# ---------------------------------------------------------------------------
# Lesson discovery, real-time pipeline inspection & progress calculation
# ---------------------------------------------------------------------------

def is_pid_alive(pid: int | None) -> bool:
    if not pid or pid <= 0:
        return False
    if sys.platform == 'win32':
        import ctypes
        handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, int(pid))
        if not handle:
            return False
        code = ctypes.c_ulong()
        ok = ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
        ctypes.windll.kernel32.CloseHandle(handle)
        return bool(ok and code.value == 259)
    try:
        os.kill(int(pid), 0)
        return True
    except (ProcessLookupError, PermissionError, ValueError):
        return False


def validate_lesson_dir(raw_path: str) -> Path:
    if not raw_path:
        raise ValueError('缺少课程路径参数')
    path = Path(raw_path).expanduser().resolve()
    if not (path / 'lesson.yaml').is_file():
        raise ValueError(f'无效课程目录（缺少 lesson.yaml）: {path}')
    return path


def _read_audio_duration(lesson: Path) -> float | None:
    wav_path = lesson / '01_audio/audio.wav'
    if wav_path.is_file():
        try:
            with wave.open(str(wav_path)) as wav:
                return wav.getnframes() / wav.getframerate()
        except Exception:
            pass
    manifest = read_json(lesson / '01_audio/audio_manifest.json')
    if isinstance(manifest, dict) and manifest.get('duration_seconds'):
        return float(manifest['duration_seconds'])
    # Try sources.jsonl probe
    sources_file = lesson / '00_sources/sources.jsonl'
    if sources_file.is_file():
        for line in reversed(sources_file.read_text(encoding='utf-8').splitlines()):
            try:
                item = json.loads(line)
                dur = item.get('probe', {}).get('format', {}).get('duration')
                if dur:
                    return float(dur)
            except Exception:
                continue
    return None


def _media_removed(lesson: Path, rel_path: str) -> bool:
    cleanup = read_json(lesson / '09_quality/media_cleanup.json', {})
    return (
        isinstance(cleanup, dict)
        and cleanup.get('status') == 'completed'
        and any(f.get('path') == rel_path and f.get('status') == 'deleted' for f in cleanup.get('files', []))
    )


def _list_jobs(lesson: Path) -> list[dict]:
    jobs_dir = lesson / '_runs/background'
    if not jobs_dir.is_dir():
        return []
    jobs = []
    for folder in sorted(jobs_dir.iterdir(), reverse=True):
        status_file = folder / 'status.json'
        if not status_file.is_file():
            continue
        data = read_json(status_file)
        if not isinstance(data, dict):
            continue
        alive = False
        if data.get('status') in {'running', 'starting', 'queued'}:
            alive = is_pid_alive(data.get('supervisor_pid')) or is_pid_alive(data.get('worker_pid'))
            if not alive and data.get('status') == 'running':
                data['status'] = 'supervisor_unavailable'
                data['attention'] = '后台监督进程已退出，请核对阶段状态或点击续跑。'
        jobs.append({
            'job_id': data.get('job_id', folder.name),
            'stage': data.get('stage'),
            'status': data.get('status'),
            'alive': alive,
            'supervisor_pid': data.get('supervisor_pid'),
            'worker_pid': data.get('worker_pid'),
            'started_at': data.get('started_at'),
            'updated_at': data.get('updated_at'),
            'finished_at': data.get('finished_at'),
            'elapsed_seconds': data.get('elapsed_seconds', 0),
            'reason': data.get('reason'),
            'attention': data.get('attention'),
            'error': data.get('error'),
            'exit_code': data.get('exit_code'),
            'progress': data.get('progress', {}),
            'scope': data.get('scope', ''),
            'has_worker_log': (folder / 'worker.log').is_file(),
        })
    return jobs[:15]


def _tail_file(path: Path, max_lines: int = 120, max_bytes: int = 24000) -> str:
    if not path.is_file():
        return ''
    try:
        size = path.stat().st_size
        with path.open('rb') as f:
            if size > max_bytes:
                f.seek(size - max_bytes)
            raw = f.read().decode('utf-8', errors='replace')
        lines = raw.splitlines()
        return '\n'.join(lines[-max_lines:])
    except OSError:
        return ''


def inspect_lesson(lesson: Path) -> dict:
    cfg = load_yaml(lesson / 'lesson.yaml')
    status_json = read_json(lesson / 'status.json', {}) or {}
    pipe_status = read_json(lesson / '_runs/pipeline/status.json', {}) or {}
    frozen = read_json(lesson / '_runs/pipeline/frozen.json', {}) or {}
    cleanup = read_json(lesson / '09_quality/media_cleanup.json', {}) or {}
    checks = read_json(lesson / '09_quality/deployment_checks.json', {}) or {}

    jobs = _list_jobs(lesson)
    active_job = next((j for j in jobs if j.get('alive')), None)
    running_pipeline_stage = pipe_status.get('stage') if (active_job and pipe_status.get('status') == 'running') else None

    video_rel = cfg.get('inputs', {}).get('video', '00_sources/video/lecture.mp4')
    video_path = lesson / video_rel
    video_part = video_path.with_name(video_path.name + '.part')
    video_part_state = read_json(video_path.with_name(video_path.name + '.part.json'), {}) or {}
    video_deleted = _media_removed(lesson, video_rel)
    video_exists = video_path.is_file()
    video_bytes = video_path.stat().st_size if video_exists else (video_part.stat().st_size if video_part.is_file() else 0)

    duration = _read_audio_duration(lesson)
    sample_sec = float(cfg.get('frames', {}).get('sample_seconds', 25) or 25)
    chunk_sec = int(cfg.get('asr', {}).get('chunk_seconds', 300) or 300)

    # 1. Source / video stage
    source_progress = 100.0 if (video_exists or video_deleted) else 0.0
    if video_exists:
        source_status = 'completed'
        source_detail = f'已登记 ({round(video_bytes / (1024 * 1024), 1)} MB' + (f', {round(duration / 60, 1)} 分钟)' if duration else ')')
    elif video_deleted:
        source_status = 'completed'
        source_detail = '原视频已按策略清理（保留 SHA-256 与来源登记）'
    elif video_part.is_file():
        source_status = 'running' if active_job and active_job.get('stage') == 'download' else 'paused'
        source_detail = f'断点下载中 ({round(video_bytes / (1024 * 1024), 1)} MB)'
        source_progress = 50.0
    else:
        source_status = 'pending'
        source_detail = '尚未导入或下载原视频'

    # 2. Audio stage
    audio_path = lesson / '01_audio/audio.wav'
    audio_deleted = _media_removed(lesson, '01_audio/audio.wav')
    audio_ok = False
    if audio_path.is_file():
        try:
            with wave.open(str(audio_path)) as wav:
                audio_ok = wav.getnchannels() == 1 and wav.getframerate() == 16000 and wav.getnframes() > 0
        except Exception:
            audio_ok = False
    elif audio_deleted and (lesson / '01_audio/audio_manifest.json').is_file():
        audio_ok = True

    if audio_ok:
        audio_status, audio_progress = 'completed', 100.0
        audio_detail = f'16kHz 单声道 ({round(duration / 60, 1)} 分钟)' if duration else '音轨就绪'
        if audio_deleted:
            audio_detail += ' · 已清理归档'
    elif running_pipeline_stage == 'audio':
        audio_status, audio_progress, audio_detail = 'running', 45.0, 'FFmpeg 正在抽取音轨...'
    else:
        audio_status, audio_progress, audio_detail = 'pending', 0.0, '待抽取 16kHz WAV 音轨'

    # 3. Frames stage
    full_frames = len(list((lesson / '02_frames/full').glob('*.jpg'))) if (lesson / '02_frames/full').is_dir() else 0
    board_frames = len(list((lesson / '02_frames/board').glob('*.jpg'))) if (lesson / '02_frames/board').is_dir() else 0
    extraction = read_json(lesson / '02_frames/extraction.json')
    frames_ok = bool(extraction and extraction.get('frames', 0) > 0 and full_frames == extraction.get('frames') and board_frames == extraction.get('frames'))
    est_frames = max(1, math.ceil(duration / sample_sec)) if duration else max(1, full_frames)
    if frames_ok:
        frames_status, frames_progress = 'completed', 100.0
        frames_detail = f'{full_frames} 帧原图 + {board_frames} 张板书裁剪 (间隔 {int(sample_sec)}s)'
    elif running_pipeline_stage == 'frames':
        frames_status = 'running'
        frames_progress = min(98.0, round(full_frames / est_frames * 100, 1)) if duration else 35.0
        frames_detail = f'正在抽帧裁剪：{full_frames} / ~{est_frames} 帧'
    elif full_frames > 0:
        frames_status = 'partial'
        frames_progress = min(95.0, round(full_frames / est_frames * 100, 1))
        frames_detail = f'部分完成：{full_frames} 帧（需续跑校验）'
    else:
        frames_status, frames_progress, frames_detail = 'pending', 0.0, f'按 {int(sample_sec)}s 间隔抽帧与 ROI 裁剪'

    # 4. VAD stage
    vad_data = read_json(lesson / '04_transcripts/speech_intervals.json')
    vad_ok = bool(vad_data and vad_data.get('complete') is True)
    if vad_ok:
        intervals = vad_data.get('intervals', [])
        voiced = sum(max(0, float(i.get('end', 0)) - float(i.get('start', 0))) for i in intervals)
        ratio = round(voiced / duration * 100, 1) if duration else 0
        vad_status, vad_progress = 'completed', 100.0
        vad_detail = f'{len(intervals)} 段有效语音（占比 {ratio}%）'
    elif running_pipeline_stage == 'vad':
        vad_status, vad_progress, vad_detail = 'running', 50.0, 'Silero VAD 正在检测语音区间...'
    else:
        vad_status, vad_progress, vad_detail = 'pending', 0.0, '待检测语音活动区间'

    # 5. ASR stage + per-chunk heatmap
    total_chunks = math.ceil(duration / chunk_sec) if duration else int(status_json.get('total_chunks', 0) or 0)
    chunk_files = sorted((lesson / '04_transcripts').glob('chunk_*.json')) if (lesson / '04_transcripts').is_dir() else []
    done_chunk_map = {}
    for cf in chunk_files:
        m = re.match(r'chunk_(\d+)\.json$', cf.name)
        if m:
            idx = int(m.group(1))
            cjson = read_json(cf, {}) or {}
            done_chunk_map[idx] = len(cjson.get('segments', []))
    asr_complete = read_json(lesson / '04_transcripts/asr_complete.json', {}) or {}
    asr_ok = bool(asr_complete.get('complete') is True and total_chunks > 0 and len(done_chunk_map) == total_chunks)
    if not asr_ok and total_chunks > 0 and len(done_chunk_map) == total_chunks:
        prog_log = lesson / '04_transcripts/progress.log'
        if prog_log.is_file() and 'COMPLETE ' in prog_log.read_text(encoding='utf-8', errors='ignore'):
            asr_ok = True

    asr_chunks_grid = []
    display_chunks = max(total_chunks, (max(done_chunk_map.keys()) + 1) if done_chunk_map else 0)
    for i in range(display_chunks):
        start_s = i * chunk_sec
        end_s = min(duration, (i + 1) * chunk_sec) if duration else (i + 1) * chunk_sec
        is_done = i in done_chunk_map
        is_curr = (running_pipeline_stage == 'asr') and (not is_done) and (i == len(done_chunk_map))
        asr_chunks_grid.append({
            'index': i,
            'label': f'{int(start_s // 60):02d}m-{int(end_s // 60):02d}m',
            'done': is_done,
            'running': is_curr,
            'segments': done_chunk_map.get(i, 0),
        })

    if asr_ok:
        asr_status, asr_progress = 'completed', 100.0
        segs = asr_complete.get('segments') or sum(done_chunk_map.values())
        asr_detail = f'{len(done_chunk_map)}/{total_chunks} 分块全部完成（{segs} 句转写）'
    elif running_pipeline_stage == 'asr':
        asr_status = 'running'
        asr_progress = round(len(done_chunk_map) / max(1, total_chunks) * 100, 1) if total_chunks else 10.0
        asr_detail = f'MLX Whisper 转写中：{len(done_chunk_map)} / {total_chunks or "?"} 段'
    elif done_chunk_map:
        asr_status = 'partial'
        asr_progress = round(len(done_chunk_map) / max(1, total_chunks) * 100, 1) if total_chunks else 50.0
        asr_detail = f'已保留断点：{len(done_chunk_map)} / {total_chunks or "?"} 段（支持续跑）'
    else:
        asr_status, asr_progress, asr_detail = 'pending', 0.0, f'待本地 MLX Whisper 转写（每 {chunk_sec // 60} 分钟一块）'

    # 6. OCR stage
    ocr_file = lesson / '03_board/raw/ocr_raw.jsonl'
    ocr_lines = 0
    if ocr_file.is_file():
        try:
            with ocr_file.open('r', encoding='utf-8') as f:
                ocr_lines = sum(1 for line in f if line.strip())
        except OSError:
            ocr_lines = 0
    ocr_ok = bool(board_frames > 0 and ocr_lines >= board_frames)
    if ocr_ok:
        ocr_status, ocr_progress = 'completed', 100.0
        ocr_detail = f'Apple Vision OCR 完成 ({ocr_lines}/{board_frames} 张板书)'
    elif running_pipeline_stage == 'ocr':
        ocr_status = 'running'
        ocr_progress = min(99.0, round(ocr_lines / max(1, board_frames) * 100, 1)) if board_frames else 20.0
        ocr_detail = f'正在识别板书：{ocr_lines} / {board_frames} 张'
    elif ocr_lines > 0:
        ocr_status = 'partial'
        ocr_progress = min(99.0, round(ocr_lines / max(1, board_frames) * 100, 1)) if board_frames else 30.0
        ocr_detail = f'部分 OCR：{ocr_lines} / {board_frames} 张'
    else:
        ocr_status, ocr_progress, ocr_detail = 'pending', 0.0, '待 Apple Vision 本地识别板书'

    # 7. Documents stage (optional)
    doc_sources = cfg.get('documents', {}).get('sources', []) or []
    doc_manifest = read_json(lesson / '05_documents/documents.json', {}) or {}
    if not doc_sources:
        docs_status, docs_progress, docs_detail = 'optional', 100.0, '未配置教材（可选，跳过不影响主流程）'
    else:
        parsed_docs = doc_manifest.get('documents', [])
        if len(parsed_docs) == len(doc_sources):
            total_pages = sum(len(d.get('selected_pages', [])) for d in parsed_docs)
            docs_status, docs_progress = 'completed', 100.0
            docs_detail = f'已解析 {len(parsed_docs)} 份教材（共 {total_pages} 个选定页）'
        elif running_pipeline_stage == 'documents':
            docs_status, docs_progress, docs_detail = 'running', 50.0, '正在提取教材文字层与页面图...'
        else:
            docs_status, docs_progress, docs_detail = 'pending', 0.0, f'已登记 {len(doc_sources)} 份教材，待解析'

    # 8. Codex Board Review (30-min parts)
    expected_parts = max(1, math.ceil(duration / 1800)) if duration else 1
    board_gate = read_json(lesson / '09_quality/board_review.json', {}) or {}
    done_parts = sorted((lesson / '09_quality').glob('board_part_*.json')) if (lesson / '09_quality').is_dir() else []
    done_parts_ok = sum(1 for p in done_parts if (read_json(p, {}) or {}).get('status') == 'completed')
    board_ok = board_gate.get('status') == 'completed' and board_gate.get('all_supplied_transcript_reviewed') is True
    cur_stage_label = str(status_json.get('stage', ''))
    if board_ok:
        board_status, board_progress = 'completed', 100.0
        board_detail = f'全部 {max(expected_parts, done_parts_ok)} 段板书核对通过门禁'
    elif running_pipeline_stage == 'finish' and ('板书' in cur_stage_label or '时间轴' in cur_stage_label):
        board_status = 'running'
        board_progress = min(95.0, round(done_parts_ok / expected_parts * 100, 1)) if done_parts_ok else 15.0
        board_detail = f'Codex 正在分段核对板书：{done_parts_ok} / {expected_parts} 段'
    elif done_parts_ok > 0:
        board_status = 'partial'
        board_progress = round(done_parts_ok / expected_parts * 100, 1)
        board_detail = f'已完成 {done_parts_ok} / {expected_parts} 段板书核对'
    else:
        board_status, board_progress, board_detail = 'pending', 0.0, f'待 Codex 分段核对板书（预计 {expected_parts} 段）'

    # 9. Codex Record Editing
    record_gate = read_json(lesson / '09_quality/record_gate.json', {}) or {}
    record_ok = (
        (lesson / '07_record/ready/record.md').is_file()
        and record_gate.get('status') == 'completed'
        and record_gate.get('full_lesson_covered') is True
    )
    if record_ok:
        record_status, record_progress, record_detail = 'completed', 100.0, '正式 record 编修及全课覆盖门禁通过'
    elif running_pipeline_stage == 'finish' and 'record' in cur_stage_label.lower():
        record_status, record_progress, record_detail = 'running', 50.0, 'Codex 正在编修正式课堂 record...'
    else:
        record_status, record_progress, record_detail = 'pending', 0.0, '待编修正式课堂 record'

    # 10. Codex Report + KaTeX Render
    report_gate = read_json(lesson / '09_quality/report_gate.json', {}) or {}
    textbook_gate = read_json(lesson / '09_quality/textbook_review.json', {}) or {}
    report_ok = (
        (lesson / '08_report/课程讲解报告.html').is_file()
        and report_gate.get('status') == 'completed'
        and report_gate.get('full_lesson_covered') is True
        and report_gate.get('source_checks_completed') is True
        and (not doc_sources or (textbook_gate.get('status') == 'completed' and textbook_gate.get('source_checks_completed') is True))
    )
    if report_ok:
        report_status, report_progress, report_detail = 'completed', 100.0, '讲解报告与 KaTeX 离线 HTML 已生成'
    elif running_pipeline_stage == 'finish' and ('报告' in cur_stage_label or '渲染' in cur_stage_label):
        report_status, report_progress, report_detail = 'running', 55.0, 'Codex 正在撰写报告并渲染离线 HTML...'
    else:
        report_status, report_progress, report_detail = 'pending', 0.0, '待生成课程讲解报告与离线 HTML'

    # 11. Verify / Freeze / Cleanup
    verify_passed = checks.get('passed') is True
    is_frozen = bool(frozen.get('fingerprint'))
    media_cleaned = cleanup.get('status') == 'completed'
    if is_frozen:
        vf_status, vf_progress = 'completed', 100.0
        extra = ' · 已清理音视频' if media_cleaned else ''
        vf_detail = f'已校验 {checks.get("local_links_checked", 0)} 个链接 · 缓存已冻结{extra}'
    elif verify_passed:
        vf_status, vf_progress = 'partial', 75.0
        vf_detail = f'校验通过 ({checks.get("local_links_checked", 0)} 链接)，可点击冻结缓存'
    elif checks and checks.get('passed') is False:
        vf_status, vf_progress = 'failed', 40.0
        vf_detail = f'校验发现 {len(checks.get("errors", []))} 处问题'
    else:
        vf_status, vf_progress, vf_detail = 'pending', 0.0, '待离线链接/公式校验与缓存冻结'

    is_mac = sys.platform == 'darwin'
    asr_engine_label = 'MLX Whisper' if is_mac else 'Faster-Whisper (RTX CUDA)'
    ocr_engine_label = 'Apple Vision' if is_mac else 'RapidOCR / EasyOCR'
    codex_model_tag = (cfg.get('agent') or {}).get('model') or (load_config().get('agent') or {}).get('model') or 'Codex'
    stages = [
        {'id': 'source', 'order': 1, 'name': '原视频登记', 'engine': 'download / ffprobe', 'compute': 'local', 'track': 'ingest',
         'status': source_status, 'progress': source_progress, 'detail': source_detail},
        {'id': 'audio', 'order': 2, 'name': '音轨提取', 'engine': 'FFmpeg 16kHz', 'compute': 'local', 'track': 'audio',
         'status': audio_status, 'progress': audio_progress, 'detail': audio_detail},
        {'id': 'frames', 'order': 3, 'name': '抽帧与板书裁剪', 'engine': 'FFmpeg + ROI', 'compute': 'local', 'track': 'visual',
         'status': frames_status, 'progress': frames_progress, 'detail': frames_detail},
        {'id': 'vad', 'order': 4, 'name': '语音活动检测', 'engine': 'Silero VAD', 'compute': 'local', 'track': 'audio',
         'status': vad_status, 'progress': vad_progress, 'detail': vad_detail},
        {'id': 'asr', 'order': 5, 'name': '本地语音转写', 'engine': asr_engine_label, 'compute': 'local', 'track': 'audio',
         'status': asr_status, 'progress': asr_progress, 'detail': asr_detail},
        {'id': 'ocr', 'order': 6, 'name': '本地板书 OCR', 'engine': ocr_engine_label, 'compute': 'local', 'track': 'visual',
         'status': ocr_status, 'progress': ocr_progress, 'detail': ocr_detail},
        {'id': 'documents', 'order': 7, 'name': '教材页级解析', 'engine': 'Poppler PDF', 'compute': 'local', 'track': 'docs',
         'status': docs_status, 'progress': docs_progress, 'detail': docs_detail},
        {'id': 'board_review', 'order': 8, 'name': '分段板书核对', 'engine': f'Codex ({codex_model_tag})', 'compute': 'codex', 'track': 'semantic',
         'status': board_status, 'progress': board_progress, 'detail': board_detail},
        {'id': 'record', 'order': 9, 'name': '正式 Record 编修', 'engine': f'Codex ({codex_model_tag})', 'compute': 'codex', 'track': 'semantic',
         'status': record_status, 'progress': record_progress, 'detail': record_detail},
        {'id': 'report', 'order': 10, 'name': '课程讲解报告', 'engine': f'Codex + KaTeX', 'compute': 'codex', 'track': 'semantic',
         'status': report_status, 'progress': report_progress, 'detail': report_detail},
        {'id': 'verify_freeze', 'order': 11, 'name': '校验与缓存冻结', 'engine': 'verify / freeze', 'compute': 'local', 'track': 'delivery',
         'status': vf_status, 'progress': vf_progress, 'detail': vf_detail},
    ]

    # Honest dual progress calculation: local preparation vs semantic synthesis
    local_stages = [s for s in stages if s['id'] in {'source', 'audio', 'frames', 'vad', 'asr', 'ocr'}]
    semantic_stages = [s for s in stages if s['id'] in {'board_review', 'record', 'report', 'verify_freeze'}]
    local_pct = round(sum(s['progress'] for s in local_stages) / len(local_stages), 1)
    semantic_pct = round(sum(s['progress'] for s in semantic_stages) / len(semantic_stages), 1)
    overall_pct = round(local_pct * 0.55 + semantic_pct * 0.45, 1)

    if active_job:
        overall_status = 'running'
    elif pipe_status.get('status') == 'failed' or status_json.get('status') == 'failed':
        overall_status = 'failed'
    elif is_frozen or (report_ok and record_ok and board_ok):
        overall_status = 'completed'
    elif source_status == 'pending':
        overall_status = 'waiting_input'
    else:
        overall_status = 'in_progress'

    # Collect available deliverables
    artifact_candidates = [
        ('report_html', '课程讲解报告 (HTML)', '08_report/课程讲解报告.html', 'html'),
        ('record_html', '正式课堂 Record (HTML)', '07_record/ready/record.html', 'html'),
        ('board_html', '板书文字与公式 (HTML)', '03_board/reviewed/板书文本校订稿.html', 'html'),
        ('frames_html', '板书抽帧索引页', '02_frames/index.html', 'html'),
        ('report_md', '讲解报告 Markdown', '08_report/课程讲解报告.md', 'text'),
        ('record_md', '正式 Record Markdown', '07_record/ready/record.md', 'text'),
        ('transcript', '带时间戳语音转写', '04_transcripts/lecture_timestamped.txt', 'text'),
        ('srt', 'SRT 字幕文件', '04_transcripts/lecture.srt', 'text'),
        ('timeline', '毫秒时间轴汇总', '06_timeline/timeline.md', 'text'),
        ('checks', '部署校验报告 JSON', '09_quality/deployment_checks.json', 'json'),
    ]
    artifacts = []
    for key, label, rel, kind in artifact_candidates:
        fp = lesson / rel
        if fp.is_file():
            artifacts.append({'id': key, 'label': label, 'rel': rel, 'kind': kind, 'bytes': fp.stat().st_size})

    # Uncertainties & quality summary
    outline = read_json(lesson / '09_quality/content_outline.json', {}) or {}
    record_json = read_json(lesson / '07_record/ready/record.json', {}) or {}
    uncertainties = []
    for item in (record_json.get('uncertainties') or outline.get('uncertainties') or []):
        uncertainties.append(item if isinstance(item, str) else json.dumps(item, ensure_ascii=False))

    # Active log tail
    live_log = ''
    if jobs:
        latest_job_dir = lesson / '_runs/background' / jobs[0]['job_id']
        live_log = _tail_file(latest_job_dir / 'worker.log', max_lines=140)
        if not live_log:
            live_log = _tail_file(latest_job_dir / 'supervisor.log', max_lines=60)

    return {
        'path': str(lesson),
        'save_root': str(lesson.parent.parent),
        'name': lesson.name,
        'subject': cfg.get('subject', lesson.parent.name),
        'week': cfg.get('week', 1),
        'session': cfg.get('session', 1),
        'core_content': cfg.get('core_content', lesson.name),
        'recorded_date': str(cfg.get('recorded_date', '')),
        'duration_seconds': duration,
        'roi': cfg.get('frames', {}).get('board_roi', [0, 0, 1920, 1080]),
        'sample_seconds': sample_sec,
        'chunk_seconds': chunk_sec,
        'agent': cfg.get('agent', {}),
        'documents': cfg.get('documents', {}).get('sources', []) or [],
        'overall_status': overall_status,
        'overall_progress': overall_pct,
        'local_progress': local_pct,
        'semantic_progress': semantic_pct,
        'frozen': is_frozen,
        'frozen_at': frozen.get('frozen_at'),
        'media_cleaned': media_cleaned,
        'freed_bytes': cleanup.get('freed_bytes', 0),
        'video_exists': video_exists,
        'video_path': str(video_path) if video_exists else None,
        'note': status_json.get('note', ''),
        'current_stage_text': status_json.get('stage', ''),
        'pipeline_error': pipe_status.get('error') if pipe_status.get('status') == 'failed' else None,
        'stages': stages,
        'asr_chunks': asr_chunks_grid,
        'stats': {
            'frames': full_frames,
            'board_images': board_frames,
            'ocr_lines': ocr_lines,
            'asr_done_chunks': len(done_chunk_map),
            'asr_total_chunks': total_chunks,
            'links_checked': checks.get('local_links_checked', 0),
        },
        'quality': {
            'checks_passed': checks.get('passed'),
            'check_errors': checks.get('errors', []),
            'board_gate': board_gate.get('status'),
            'record_gate': record_gate.get('status'),
            'report_gate': report_gate.get('status'),
            'uncertainties': uncertainties[:50],
        },
        'jobs': jobs,
        'active_job': active_job,
        'artifacts': artifacts,
        'live_log': live_log,
    }


def list_all_lessons() -> list[dict]:
    found: list[dict] = []
    seen: set[str] = set()
    for root in all_workspace_roots():
        if not root.is_dir():
            continue
        for cfg_file in sorted(root.glob('*/*/lesson.yaml')):
            lesson = cfg_file.parent.resolve()
            if lesson.is_symlink() or str(lesson) in seen:
                continue
            seen.add(str(lesson))
            try:
                detail = inspect_lesson(lesson)
                found.append({
                    'path': detail['path'],
                    'save_root': detail['save_root'],
                    'name': detail['name'],
                    'subject': detail['subject'],
                    'week': detail['week'],
                    'session': detail['session'],
                    'core_content': detail['core_content'],
                    'recorded_date': detail['recorded_date'],
                    'overall_status': detail['overall_status'],
                    'overall_progress': detail['overall_progress'],
                    'local_progress': detail['local_progress'],
                    'semantic_progress': detail['semantic_progress'],
                    'frozen': detail['frozen'],
                    'media_cleaned': detail['media_cleaned'],
                    'active_job': detail['active_job'],
                    'current_stage_text': detail['current_stage_text'],
                    'stats': detail['stats'],
                })
            except Exception:
                continue
    found.sort(key=lambda x: (x.get('overall_status') != 'running', x.get('subject', ''), -int(x.get('week') or 0), -int(x.get('session') or 0)))
    return found


# ---------------------------------------------------------------------------
# Video preview & ROI extraction, PDF inspection, Finder pickers
# ---------------------------------------------------------------------------

def probe_and_preview_video(video_file: Path, timestamp_sec: float | None = None) -> dict:
    if not video_file.is_file():
        raise ValueError(f'找不到视频文件: {video_file}')
    ffprobe = shutil.which('ffprobe')
    ffmpeg = shutil.which('ffmpeg')
    if not ffprobe or not ffmpeg:
        raise RuntimeError('缺少 ffmpeg 或 ffprobe，请先在环境体检中确认安装')

    probe_out = subprocess.check_output(
        [ffprobe, '-v', 'error', '-show_entries',
         'format=duration,size,format_name:stream=codec_type,codec_name,width,height,r_frame_rate',
         '-of', 'json', str(video_file)],
        text=True, timeout=30
    )
    info = json.loads(probe_out)
    duration = float(info.get('format', {}).get('duration', 0) or 0)
    size_bytes = int(info.get('format', {}).get('size', 0) or video_file.stat().st_size)
    vstream = next((s for s in info.get('streams', []) if s.get('codec_type') == 'video'), None)
    if not vstream:
        raise ValueError('该文件不含有效视频轨')
    width = int(vstream.get('width', 1920))
    height = int(vstream.get('height', 1080))

    if timestamp_sec is None:
        timestamp_sec = min(max(5.0, duration * 0.2), max(0.0, duration - 1.0))
    else:
        timestamp_sec = max(0.0, min(float(timestamp_sec), max(0.0, duration - 0.5)))

    token = uuid.uuid4().hex[:16]
    out_img = PREVIEW_DIR / f'{token}.jpg'
    subprocess.run(
        [ffmpeg, '-hide_banner', '-loglevel', 'error', '-ss', f'{timestamp_sec:.2f}',
         '-i', str(video_file), '-frames:v', '1', '-q:v', '3', '-y', str(out_img)],
        check=True, timeout=30
    )
    PREVIEW_CACHE[token] = out_img
    # Keep cache bounded
    if len(PREVIEW_CACHE) > 40:
        oldest = next(iter(PREVIEW_CACHE))
        old_path = PREVIEW_CACHE.pop(oldest)
        old_path.unlink(missing_ok=True)

    return {
        'path': str(video_file),
        'width': width,
        'height': height,
        'duration': duration,
        'size_bytes': size_bytes,
        'codec': vstream.get('codec_name', ''),
        'timestamp': round(timestamp_sec, 2),
        'preview_url': f'/api/video/preview/{token}.jpg',
    }


def inspect_pdf(pdf_file: Path) -> dict:
    if not pdf_file.is_file() or pdf_file.suffix.lower() != '.pdf':
        raise ValueError(f'找不到有效 PDF 文件: {pdf_file}')
    pdfinfo = shutil.which('pdfinfo')
    if not pdfinfo:
        raise RuntimeError('缺少 pdfinfo（请安装 poppler）')
    out = subprocess.check_output([pdfinfo, str(pdf_file)], text=True, timeout=15)
    m_pages = re.search(r'^Pages:\s+(\d+)', out, re.M)
    m_title = re.search(r'^Title:\s+(.+)$', out, re.M)
    return {
        'path': str(pdf_file),
        'pages': int(m_pages.group(1)) if m_pages else 0,
        'title': (m_title.group(1).strip() if m_title else pdf_file.stem),
        'size_bytes': pdf_file.stat().st_size,
    }


def pick_native_dialog(mode: str = 'folder', prompt: str = '选择保存目录') -> str | None:
    safe_prompt = prompt.replace('"', '\\"').replace("'", "''")
    if sys.platform == 'darwin' and shutil.which('osascript'):
        if mode == 'folder':
            script = f'POSIX path of (choose folder with prompt "{safe_prompt}")'
        elif mode == 'video':
            script = f'POSIX path of (choose file with prompt "{safe_prompt}" of type {{"public.movie", "public.mpeg-4", "com.apple.quicktime-movie", "org.matroska.mkv"}})'
        elif mode == 'pdf':
            script = f'POSIX path of (choose file with prompt "{safe_prompt}" of type {{"com.adobe.pdf"}})'
        else:
            script = f'POSIX path of (choose file with prompt "{safe_prompt}")'
        result = subprocess.run(['osascript', '-e', script], text=True, capture_output=True)
        if result.returncode != 0:
            if 'User canceled' in result.stderr or '-128' in result.stderr:
                return None
            raise RuntimeError(result.stderr.strip() or '无法打开系统选择窗口')
        return result.stdout.strip().rstrip('/') or '/'

    if sys.platform == 'win32':
        ps = shutil.which('powershell') or shutil.which('pwsh')
        if not ps:
            raise RuntimeError('未找到 PowerShell，请使用内置目录浏览器')
        if mode == 'folder':
            ps_script = (
                "Add-Type -AssemblyName System.Windows.Forms; "
                f"$d = New-Object System.Windows.Forms.FolderBrowserDialog; $d.Description = '{safe_prompt}'; "
                "if ($d.ShowDialog() -eq 'OK') { Write-Output $d.SelectedPath }"
            )
        else:
            flt = 'Video Files|*.mp4;*.mkv;*.mov;*.webm;*.m4v;*.avi|All Files|*.*' if mode == 'video' else (
                'PDF Files|*.pdf|All Files|*.*' if mode == 'pdf' else 'All Files|*.*'
            )
            ps_script = (
                "Add-Type -AssemblyName System.Windows.Forms; "
                f"$d = New-Object System.Windows.Forms.OpenFileDialog; $d.Title = '{safe_prompt}'; $d.Filter = '{flt}'; "
                "if ($d.ShowDialog() -eq 'OK') { Write-Output $d.FileName }"
            )
        result = subprocess.run([ps, '-NoProfile', '-STA', '-Command', ps_script], text=True, capture_output=True)
        out = (result.stdout or '').strip()
        return out or None

    raise RuntimeError('当前系统不支持原生选择弹窗，请点击旁边的「浏览」使用内置目录浏览器')


def browse_filesystem(raw_path: str | None, mode: str = 'dir') -> dict:
    target = Path(raw_path).expanduser().resolve() if raw_path else Path.home().resolve()
    if not target.exists():
        target = Path.home().resolve()
    if target.is_file():
        target = target.parent

    entries = []
    try:
        for child in sorted(target.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower())):
            if child.name.startswith('.'):
                continue
            is_dir = child.is_dir()
            if not is_dir:
                if mode == 'dir':
                    continue
                if mode == 'video' and child.suffix.lower() not in VIDEO_EXTS:
                    continue
                if mode == 'pdf' and child.suffix.lower() not in PDF_EXTS:
                    continue
            size = 0
            if not is_dir:
                try:
                    size = child.stat().st_size
                except OSError:
                    pass
            entries.append({
                'name': child.name,
                'path': str(child),
                'is_dir': is_dir,
                'size': size,
            })
    except PermissionError:
        raise PermissionError(f'无权限读取目录: {target}')

    shortcuts = [
        {'label': '当前保存目录', 'path': str(resolve_outputs_dir())},
        {'label': '项目目录', 'path': str(PROJECT_ROOT)},
        {'label': '用户主目录', 'path': str(Path.home())},
        {'label': '文稿 Documents', 'path': str(Path.home() / 'Documents')},
        {'label': '桌面 Desktop', 'path': str(Path.home() / 'Desktop')},
        {'label': '下载 Downloads', 'path': str(Path.home() / 'Downloads')},
    ]
    if sys.platform == 'win32':
        for letter in 'CDEFGHIJKLMNOPQRSTUVWXYZ':
            drive = Path(f'{letter}:\\')
            if drive.exists():
                shortcuts.append({'label': f'本地磁盘 {letter}:', 'path': str(drive)})
    elif Path('/Volumes').is_dir():
        shortcuts.append({'label': '外接磁盘 Volumes', 'path': '/Volumes'})

    return {
        'current': str(target),
        'parent': str(target.parent) if target != target.parent else None,
        'writable': os.access(target, os.W_OK),
        'disk': disk_usage_info(target),
        'shortcuts': [s for s in shortcuts if Path(s['path']).exists()],
        'entries': entries[:400],
    }


# ---------------------------------------------------------------------------
# Subprocess command execution helpers (CLI bridge)
# ---------------------------------------------------------------------------

def run_cli(args: list[str], timeout: int = 120) -> tuple[int, str, str]:
    cmd = [resolve_runtime_python(), '-m', 'lecture_agent.cli', *args]
    res = subprocess.run(cmd, cwd=PROJECT_ROOT, env=runtime_env(), text=True, capture_output=True, timeout=timeout)
    return res.returncode, res.stdout, res.stderr


def create_lesson_native(subject: str, week: int, session: int, title: str, date_str: str, roi: list[int], output_dir: str | None) -> Path:
    """Create lesson via CLI if PyYAML is in runtime Python, else directly with fallback YAML."""
    cli_args = [
        'pipeline', 'init',
        '--subject', subject,
        '--week', str(week),
        '--session', str(session),
        '--title', title,
        '--date', date_str,
        '--roi', *[str(int(v)) for v in roi],
    ]
    if output_dir:
        cli_args.extend(['--output-dir', str(Path(output_dir).expanduser().resolve())])
    code, out, err = run_cli(cli_args, timeout=30)
    if code == 0:
        created = Path(out.strip().splitlines()[-1]).resolve()
        register_workspace_root(created.parent.parent)
        return created
    if 'No module named' not in err:
        raise RuntimeError((err or out).strip() or '初始化课程失败')

    # Fallback when system python lacks PyYAML (still follows exact pipeline.py contract)
    for val in (subject, title):
        if val in {'.', '..'} or any(c in val for c in '/\\\0'):
            raise ValueError('课程名、核心内容不能包含路径分隔符')
    if week < 1 or session < 1:
        raise ValueError('周次与课次须为正整数')
    if len(roi) != 4 or not (0 <= roi[0] < roi[2] and 0 <= roi[1] < roi[3]):
        raise ValueError('ROI 应为合法的 x0 y0 x1 y1')
    base = Path(output_dir).expanduser().resolve() if output_dir else resolve_outputs_dir()
    root = base / subject / f'第{week:02d}周（{session}）-{title}'
    if root.exists():
        raise ValueError('课程目录已存在；请直接选择该课程或更改周次/标题')
    dirs = (
        '00_sources/video', '00_sources/downloads', '01_audio', '02_frames/full', '02_frames/board',
        '03_board/raw', '03_board/reviewed', '04_transcripts', '05_documents', '06_timeline',
        '07_record/draft', '07_record/ready', '08_report', '09_quality', '_runs'
    )
    for d in dirs:
        (root / d).mkdir(parents=True, exist_ok=True)
    defaults = load_config()
    lesson = {
        'schema_version': '1.0',
        'lesson_id': f'lesson-{date_str}-{week}-{session}',
        'subject': subject,
        'week': int(week),
        'session': int(session),
        'core_content': title,
        'recorded_date': date_str,
        'language': 'zh',
        'inputs': {'video': '00_sources/video/lecture.mp4', 'slides': None, 'textbook': None},
        'asr': dict(defaults.get('asr', {})),
        'frames': {**defaults.get('frames', {}), 'board_roi': [int(v) for v in roi], 'contrast': 1.35},
        'agent': {k: defaults.get('agent', {}).get(k) for k in ('model', 'reasoning_effort')},
        'artifacts': {'record': '07_record/ready/record.md'},
    }
    save_yaml(root / 'lesson.yaml', lesson)
    write_json(root / 'status.json', {
        'schema_version': '1.0',
        'status': 'waiting_input',
        'stage': '等待素材',
        'total_chunks': 0,
        'frames': 0,
        'board_images': 0,
        'record': '07_record/ready/record.md',
        'report': '08_report/课程讲解报告.html',
        'note': '请导入本地视频或粘贴课程视频直链开始处理。',
        'agent': lesson['agent'],
    })
    (root / '00_sources/sources.jsonl').write_text('', encoding='utf-8')
    (root / '05_documents/README.md').write_text('# 辅助资料\n\n本课未提供课件与教材。\n', encoding='utf-8')
    register_workspace_root(base)
    return root


def start_lesson_download(lesson: Path, source: str, continue_pipeline: bool = True) -> dict:
    # Step 1: download plan
    code, out, err = run_cli(['download', 'plan', '--source', source, '--lesson', str(lesson)], timeout=30)
    if code != 0:
        raise RuntimeError((err or out).strip() or '生成下载计划失败')
    plan_data = json.loads(out)
    route = plan_data.get('route')
    request_file = plan_data.get('request_file')

    if route not in {'ready_for_direct_http_verification', 'ready_for_local_import_verification'}:
        return {'started': False, 'plan': plan_data, 'message': '该链接需要先通过浏览器发现直链 MP4 或手动下载后导入。'}

    # Step 2: start background fetch (optionally chaining full pipeline)
    bg_args = ['background', 'start', '--lesson', str(lesson), '--stage', 'download']
    if continue_pipeline:
        bg_args.append('--continue-pipeline')
    bg_args.extend(['--', resolve_runtime_python(), '-m', 'lecture_agent.cli', 'download', 'fetch', '--request', request_file])
    code2, out2, err2 = run_cli(bg_args, timeout=30)
    if code2 != 0:
        raise RuntimeError((err2 or out2).strip() or '启动下载后台任务失败')
    return {'started': True, 'plan': plan_data, 'job': json.loads(out2)}


def stop_lesson_jobs(lesson: Path) -> dict:
    stopped = []
    for job in _list_jobs(lesson):
        if not job.get('alive'):
            continue
        for pid_key in ('worker_pid', 'supervisor_pid'):
            pid = job.get(pid_key)
            if is_pid_alive(pid):
                try:
                    if sys.platform == 'win32':
                        subprocess.run(['taskkill', '/PID', str(int(pid)), '/T', '/F'], capture_output=True)
                    else:
                        os.kill(int(pid), signal.SIGTERM)
                    stopped.append(int(pid))
                except OSError:
                    pass
    return {'stopped_pids': stopped}


def _match_local_lessons(catalog: dict) -> dict:
    """Enrich BUAA course catalog sessions with local lesson progress & download state."""
    local = list_all_lessons()
    by_subject_date: dict[tuple[str, str], dict] = {}
    by_subject_week: dict[tuple[str, int, int], dict] = {}
    subject_stats: dict[str, dict] = {}

    for item in local:
        subj = item.get('subject', '')
        st = subject_stats.setdefault(subj, {'local_count': 0, 'completed_count': 0})
        st['local_count'] += 1
        if item.get('overall_status') == 'completed':
            st['completed_count'] += 1
        if item.get('recorded_date'):
            by_subject_date[(subj, item['recorded_date'])] = item
        by_subject_week[(subj, int(item.get('week') or 0), int(item.get('session') or 0))] = item

    enriched_courses = []
    for c in catalog.get('courses', []):
        cname = c.get('course_name', '')
        sessions_out = []
        for s in c.get('sessions', []):
            matched = by_subject_date.get((cname, s.get('teach_date', ''))) or by_subject_week.get(
                (cname, int(s.get('inferred_week') or 0), int(s.get('inferred_session') or 0))
            )
            sessions_out.append({
                **s,
                'local_lesson': matched,
            })
        stats = subject_stats.get(cname, {'local_count': 0, 'completed_count': 0})
        enriched_courses.append({
            **c,
            'local_count': stats['local_count'],
            'completed_count': stats['completed_count'],
            'sessions': sessions_out,
        })
    return {**catalog, 'courses': enriched_courses}


def _run_batch_task(task: dict) -> dict:
    """Execute one queued course download (+ optional full analysis pipeline)."""
    lesson_path_str = task.get('lesson_path', '')
    if lesson_path_str and (Path(lesson_path_str) / 'lesson.yaml').is_file():
        lesson = Path(lesson_path_str).resolve()
    else:
        safe_title = re.sub(r'[/\\\0]', '-', str(task.get('title') or task.get('date') or '待整理')).strip() or '待整理'
        safe_subject = re.sub(r'[/\\\0]', '-', str(task.get('subject') or '未命名课程')).strip() or '未命名课程'
        out_dir = task.get('output_dir') or None
        base = Path(out_dir).expanduser().resolve() if out_dir else resolve_outputs_dir()
        candidate = base / safe_subject / f'第{int(task["week"]):02d}周（{int(task["session"])}）-{safe_title}'
        if (candidate / 'lesson.yaml').is_file():
            lesson = candidate
        else:
            lesson = create_lesson_native(
                safe_subject, int(task['week']), int(task['session']),
                safe_title, task['date'], task.get('roi') or [0, 0, 1920, 1080], out_dir,
            )
    task['lesson_path'] = str(lesson)

    # Resolve video source (direct input or pushed browser stream)
    source = (task.get('source') or '').strip()
    if not source and task.get('stream_id'):
        stream = BUAA_CLIENT.get_pushed_stream(task['stream_id'])
        if not stream or not stream.get('media_url'):
            raise RuntimeError('推送的视频直链已失效或不存在，请重新从回放页推送')
        source = stream['media_url']

    detail = inspect_lesson(lesson)
    need_download = not detail['video_exists'] and not detail['media_cleaned']
    continue_pipeline = task.get('mode') == 'download_and_analyze'

    if need_download:
        if not source:
            raise RuntimeError('缺少视频来源（请绑定本地视频、粘贴直链 MP4，或从北航回放页一键推送）')
        task['message'] = '正在下载/校验原视频...'
        res = start_lesson_download(lesson, source, continue_pipeline=continue_pipeline)
        if not res.get('started'):
            raise RuntimeError(res.get('message') or '无法直接下载该来源，请提供直链 MP4 或本地视频')
        job_id = res['job']['job_id']
        _wait_for_job(lesson, job_id, task)
        return {'lesson_path': str(lesson), 'message': '下载并分析完成' if continue_pipeline else '视频下载与校验完成'}

    if continue_pipeline:
        task['message'] = '原视频已就绪，正在执行全流程分析...'
        code, out, err = run_cli(['pipeline', 'run', '--lesson', str(lesson)], timeout=30)
        if code != 0:
            raise RuntimeError((err or out).strip() or '启动流水线失败')
        jobs = _list_jobs(lesson)
        if jobs and jobs[0].get('alive'):
            _wait_for_job(lesson, jobs[0]['job_id'], task)
        return {'lesson_path': str(lesson), 'message': '分析流水线已完成'}

    return {'lesson_path': str(lesson), 'message': '原视频已就绪'}


def _wait_for_job(lesson: Path, job_id: str, task: dict) -> None:
    status_file = lesson / '_runs/background' / job_id / 'status.json'
    while True:
        time.sleep(2.0)
        data = read_json(status_file, {}) or {}
        st = data.get('status')
        pstage = (data.get('progress') or {}).get('pipeline_stage') or data.get('stage')
        if pstage:
            task['message'] = f'执行阶段：{pstage}'
        if st == 'completed':
            return
        if st in {'failed', 'supervisor_unavailable'}:
            raise RuntimeError(data.get('error') or data.get('attention') or f'任务失败 (exit={data.get("exit_code")})')
        if st == 'running' and not (is_pid_alive(data.get('supervisor_pid')) or is_pid_alive(data.get('worker_pid'))):
            # Re-read once in case it just exited and wrote completed
            final = read_json(status_file, {}) or {}
            if final.get('status') == 'completed':
                return
            raise RuntimeError(final.get('error') or '后台任务意外中断')


BATCH_QUEUE.configure_runner(_run_batch_task)


def list_lesson_frames(lesson: Path, limit: int = 200, offset: int = 0) -> dict:
    csv_path = lesson / '02_frames/帧索引.csv'
    ocr_path = lesson / '03_board/raw/ocr_raw.jsonl'
    ocr_map: dict[str, str] = {}
    if ocr_path.is_file():
        for line in ocr_path.read_text(encoding='utf-8', errors='replace').splitlines():
            try:
                item = json.loads(line)
                lines = sorted(item.get('lines', []), key=lambda a: (-round(a['bbox'][1], 2), a['bbox'][0]))
                ocr_map[item['file']] = ' / '.join(x['text'] for x in lines if x.get('text'))
            except Exception:
                continue
    rows = []
    if csv_path.is_file():
        with csv_path.open('r', encoding='utf-8-sig') as handle:
            rows = list(csv.DictReader(handle))
    total = len(rows)
    sliced = []
    for row in rows[offset:offset + limit]:
        board_rel = '02_frames/' + row.get('板书裁剪图', '')
        full_rel = '02_frames/' + row.get('原图', '')
        fname = Path(row.get('板书裁剪图', '')).name
        sliced.append({
            'index': int(row.get('序号', 0) or 0),
            'timestamp': row.get('视频时间', ''),
            'seconds': float(row.get('时间秒', 0) or 0),
            'board_rel': board_rel,
            'full_rel': full_rel,
            'ocr': ocr_map.get(fname, ''),
        })
    return {'total': total, 'offset': offset, 'items': sliced}


# ---------------------------------------------------------------------------
# HTTP Request Handler
# ---------------------------------------------------------------------------

class WorkbenchHandler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, fmt, *args):
        ts = datetime.now().strftime('%H:%M:%S')
        sys.stderr.write(f'[{ts}] {self.address_string()} {fmt % args}\n')

    def _send_json(self, data, status=HTTPStatus.OK, cors_origin: str | None = None):
        body = json.dumps(data, ensure_ascii=False).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        if cors_origin:
            self.send_header('Access-Control-Allow-Origin', cors_origin)
            self.send_header('Access-Control-Allow-Methods', 'POST, OPTIONS')
            self.send_header('Access-Control-Allow-Headers', 'Content-Type')
        self.end_headers()
        self.wfile.write(body)

    def _allowed_push_origin(self) -> str | None:
        origin = self.headers.get('Origin', '')
        if origin in {'https://classroom.msa.buaa.edu.cn', 'https://spoc.buaa.edu.cn'} or origin.startswith('http://127.0.0.1:'):
            return origin
        return None

    def do_OPTIONS(self):
        parsed = urlsplit(self.path)
        origin = self._allowed_push_origin()
        if parsed.path == '/api/buaa/push-stream' and origin:
            self.send_response(HTTPStatus.NO_CONTENT)
            self.send_header('Access-Control-Allow-Origin', origin)
            self.send_header('Access-Control-Allow-Methods', 'POST, OPTIONS')
            self.send_header('Access-Control-Allow-Headers', 'Content-Type')
            self.end_headers()
            return
        self.send_error(HTTPStatus.FORBIDDEN)

    def _send_error_json(self, message: str, status=HTTPStatus.BAD_REQUEST):
        self._send_json({'ok': False, 'error': message}, status=status)

    def _read_json_body(self) -> dict:
        length = int(self.headers.get('Content-Length', '0') or '0')
        if length <= 0:
            return {}
        raw = self.rfile.read(length).decode('utf-8')
        return json.loads(raw)

    def _serve_file(self, file_path: Path, cache_control: str = 'no-cache'):
        if not file_path.is_file():
            self.send_error(HTTPStatus.NOT_FOUND, 'File not found')
            return
        ctype, _ = mimetypes.guess_type(str(file_path))
        if file_path.suffix == '.md':
            ctype = 'text/plain; charset=utf-8'
        elif file_path.suffix in {'.html', '.htm'}:
            ctype = 'text/html; charset=utf-8'
        elif file_path.suffix == '.css':
            ctype = 'text/css; charset=utf-8'
        elif file_path.suffix == '.js':
            ctype = 'application/javascript; charset=utf-8'
        elif not ctype:
            ctype = 'application/octet-stream'
        data = file_path.read_bytes()
        self.send_response(HTTPStatus.OK)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', cache_control)
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        parsed = urlsplit(self.path)
        route = parsed.path
        qs = parse_qs(parsed.query)

        try:
            if route == '/api/ping':
                return self._send_json({'ok': True, 'service': 'lecture-to-notes-studio', 'time': datetime.now(timezone.utc).isoformat()})

            if route == '/api/doctor':
                return self._send_json({'ok': True, 'data': run_doctor()})

            if route == '/api/config':
                cfg = load_config()
                resolved = resolve_outputs_dir(cfg)
                return self._send_json({
                    'ok': True,
                    'data': {
                        'outputs_dir_raw': cfg.get('outputs_dir', 'outputs'),
                        'outputs_dir': str(resolved),
                        'default_lesson': cfg.get('default_lesson', ''),
                        'extra_roots': [str(p) for p in all_workspace_roots()],
                        'disk': disk_usage_info(resolved),
                        'asr': cfg.get('asr', {}),
                        'frames': cfg.get('frames', {}),
                        'agent': cfg.get('agent', {}),
                        'retention': cfg.get('retention', {}),
                        'runtime': cfg.get('runtime', {}),
                    },
                })

            if route == '/api/codex/models':
                return self._send_json({'ok': True, 'data': discover_codex_models()})

            if route == '/api/lessons':
                return self._send_json({'ok': True, 'data': list_all_lessons(), 'outputs_dir': str(resolve_outputs_dir())})

            if route == '/api/buaa/status':
                return self._send_json({'ok': True, 'data': {**BUAA_CLIENT.status(), 'queue': BATCH_QUEUE.list_items()}})

            if route == '/api/buaa/catalog':
                force = qs.get('force', ['0'])[0] in {'1', 'true', 'yes'}
                anchor = qs.get('date', [''])[0]
                catalog = BUAA_CLIENT.fetch_semester_courses(anchor_date=anchor, force=force)
                return self._send_json({'ok': True, 'data': _match_local_lessons(catalog)})

            if route == '/api/buaa/streams':
                return self._send_json({'ok': True, 'data': BUAA_CLIENT.list_pushed_streams()})

            if route == '/api/buaa/queue':
                return self._send_json({'ok': True, 'data': BATCH_QUEUE.list_items()})

            if route == '/api/lesson/detail':
                lesson = validate_lesson_dir(qs.get('path', [''])[0])
                return self._send_json({'ok': True, 'data': inspect_lesson(lesson)})

            if route == '/api/lesson/frames':
                lesson = validate_lesson_dir(qs.get('path', [''])[0])
                limit = min(500, int(qs.get('limit', ['120'])[0]))
                offset = max(0, int(qs.get('offset', ['0'])[0]))
                return self._send_json({'ok': True, 'data': list_lesson_frames(lesson, limit=limit, offset=offset)})

            if route == '/api/lesson/logs':
                lesson = validate_lesson_dir(qs.get('path', [''])[0])
                source = qs.get('source', ['worker'])[0]
                job_id = qs.get('job_id', [''])[0]
                if source == 'asr':
                    content = _tail_file(lesson / '04_transcripts/progress.log', max_lines=300)
                else:
                    jobs = _list_jobs(lesson)
                    jid = job_id or (jobs[0]['job_id'] if jobs else '')
                    log_name = 'supervisor.log' if source == 'supervisor' else 'worker.log'
                    content = _tail_file(lesson / '_runs/background' / jid / log_name, max_lines=300) if jid else ''
                return self._send_json({'ok': True, 'data': {'content': content}})

            if route == '/api/lesson/stream':
                lesson = validate_lesson_dir(qs.get('path', [''])[0])
                self.send_response(HTTPStatus.OK)
                self.send_header('Content-Type', 'text/event-stream; charset=utf-8')
                self.send_header('Cache-Control', 'no-cache')
                self.send_header('Connection', 'keep-alive')
                self.end_headers()
                last_payload = None
                try:
                    for _ in range(1800):  # ~45 min max per connection; browser EventSource auto-reconnects
                        detail = inspect_lesson(lesson)
                        encoded = json.dumps(detail, ensure_ascii=False)
                        if encoded != last_payload:
                            self.wfile.write(f'event: update\ndata: {encoded}\n\n'.encode('utf-8'))
                            self.wfile.flush()
                            last_payload = encoded
                        else:
                            self.wfile.write(b': keepalive\n\n')
                            self.wfile.flush()
                        time.sleep(1.5 if detail.get('active_job') else 3.0)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    return
                return

            if route == '/api/fs/browse':
                path_arg = qs.get('path', [''])[0] or None
                mode = qs.get('mode', ['dir'])[0]
                return self._send_json({'ok': True, 'data': browse_filesystem(path_arg, mode=mode)})

            if route.startswith('/api/video/preview/'):
                token = route.removeprefix('/api/video/preview/').removesuffix('.jpg')
                img = PREVIEW_CACHE.get(token)
                if not img or not img.is_file():
                    self.send_error(HTTPStatus.NOT_FOUND)
                    return
                return self._serve_file(img, cache_control='public, max-age=300')

            # Serve lesson-internal files with path prefix so relative HTML links (CSS/fonts/images) resolve naturally!
            # Format: /lesson-files/<encoded-abs-lesson-path>/<relative/path/inside/lesson>
            if route.startswith('/lesson-files/'):
                remainder = route.removeprefix('/lesson-files/')
                parts = remainder.split('/', 1)
                if len(parts) != 2:
                    self.send_error(HTTPStatus.BAD_REQUEST)
                    return
                lesson = validate_lesson_dir(unquote(parts[0]))
                rel = unquote(parts[1])
                target = (lesson / rel).resolve()
                if not target.is_relative_to(lesson):
                    self.send_error(HTTPStatus.FORBIDDEN, 'Path outside lesson')
                    return
                return self._serve_file(target)

            # Static frontend files
            if route == '/' or route == '/index.html':
                return self._serve_file(WEB_DIR / 'index.html')
            if route in {'/styles.css', '/app.js'}:
                return self._serve_file(WEB_DIR / route.lstrip('/'))

            self.send_error(HTTPStatus.NOT_FOUND)
        except Exception as error:
            self._send_error_json(str(error), HTTPStatus.BAD_REQUEST)

    def do_POST(self):
        parsed = urlsplit(self.path)
        route = parsed.path
        try:
            body = self._read_json_body()

            if route == '/api/config':
                cfg = load_config()
                if 'outputs_dir' in body and str(body['outputs_dir']).strip():
                    raw_dir = str(body['outputs_dir']).strip()
                    resolved = Path(raw_dir).expanduser()
                    resolved = (resolved if resolved.is_absolute() else PROJECT_ROOT / resolved).resolve()
                    resolved.mkdir(parents=True, exist_ok=True)
                    cfg['outputs_dir'] = str(resolved)
                    register_workspace_root(resolved)
                if 'default_lesson' in body:
                    cfg['default_lesson'] = str(body['default_lesson'] or '').strip()

                # Codex CLI / Agent configuration
                agent_in = body.get('agent') if isinstance(body.get('agent'), dict) else {}
                agent_cfg = cfg.setdefault('agent', {})
                if 'codex_bin' in agent_in:
                    agent_cfg['codex_bin'] = str(agent_in['codex_bin'] or '').strip()
                if 'model' in agent_in:
                    agent_cfg['model'] = str(agent_in['model'] or '').strip()
                if 'reasoning_effort' in agent_in:
                    agent_cfg['reasoning_effort'] = str(agent_in['reasoning_effort'] or '').strip()
                if 'sandbox' in agent_in:
                    sandbox = str(agent_in['sandbox'] or 'workspace-write').strip()
                    if sandbox not in {'workspace-write', 'danger-full-access', 'read-only'}:
                        raise ValueError(f'无效的 Codex sandbox 模式: {sandbox}')
                    agent_cfg['sandbox'] = sandbox
                if 'profile' in agent_in:
                    agent_cfg['profile'] = str(agent_in['profile'] or '').strip()
                if 'strict_model_cache' in agent_in:
                    agent_cfg['strict_model_cache'] = bool(agent_in['strict_model_cache'])
                if 'extra_args' in agent_in:
                    raw_extra = agent_in['extra_args']
                    if isinstance(raw_extra, str):
                        agent_cfg['extra_args'] = shlex.split(raw_extra, posix=(sys.platform != 'win32')) if raw_extra.strip() else []
                    elif isinstance(raw_extra, list):
                        agent_cfg['extra_args'] = [str(x).strip() for x in raw_extra if str(x).strip()]
                if agent_in:
                    sync_project_codex_toml(agent_cfg)

                # ASR configuration
                asr_in = body.get('asr') if isinstance(body.get('asr'), dict) else {}
                asr_cfg = cfg.setdefault('asr', {})
                for key in ('backend', 'model', 'windows_model', 'device', 'compute_type', 'language'):
                    if key in asr_in and str(asr_in[key]).strip():
                        asr_cfg[key] = str(asr_in[key]).strip()
                if 'chunk_seconds' in asr_in:
                    asr_cfg['chunk_seconds'] = max(60, int(asr_in['chunk_seconds']))
                elif 'chunk_seconds' in body:
                    asr_cfg['chunk_seconds'] = max(60, int(body['chunk_seconds']))

                # Runtime paths
                rt_in = body.get('runtime') if isinstance(body.get('runtime'), dict) else {}
                rt_cfg = cfg.setdefault('runtime', {})
                for key in ('python', 'model_cache'):
                    if key in rt_in and str(rt_in[key]).strip():
                        rt_cfg[key] = str(rt_in[key]).strip()

                # Frames & Retention
                if 'sample_seconds' in body:
                    cfg.setdefault('frames', {})['sample_seconds'] = max(5, int(body['sample_seconds']))
                if 'delete_media_after_verified_report' in body:
                    cfg.setdefault('retention', {})['delete_media_after_verified_report'] = bool(body['delete_media_after_verified_report'])

                save_yaml(CONFIG_PATH, cfg)
                resolved = resolve_outputs_dir(cfg)
                return self._send_json({'ok': True, 'outputs_dir': str(resolved), 'disk': disk_usage_info(resolved), 'agent': cfg.get('agent', {})})

            if route == '/api/codex/test':
                temp_cfg = load_config()
                if isinstance(body.get('agent'), dict):
                    temp_cfg['agent'] = {**(temp_cfg.get('agent') or {}), **body['agent']}
                info = discover_codex_models(temp_cfg)
                if not info['codex_bin']:
                    raise RuntimeError('未找到 Codex CLI 可执行文件，请检查 PATH 或手动填写完整路径')
                return self._send_json({'ok': True, 'data': info})

            if route == '/api/fs/pick':
                mode = body.get('mode', 'folder')
                prompt = body.get('prompt', '选择目录' if mode == 'folder' else '选择文件')
                picked = pick_native_dialog(mode=mode, prompt=prompt)
                return self._send_json({'ok': True, 'path': picked})

            if route == '/api/fs/mkdir':
                parent = Path(str(body.get('parent', ''))).expanduser().resolve()
                name = str(body.get('name', '')).strip()
                if not name or '/' in name or '\\' in name or name in {'.', '..'}:
                    raise ValueError('文件夹名称不合法')
                target = parent / name
                target.mkdir(parents=True, exist_ok=True)
                return self._send_json({'ok': True, 'path': str(target)})

            if route == '/api/fs/reveal':
                target = Path(str(body.get('path', ''))).expanduser().resolve()
                if not target.exists():
                    raise ValueError('路径不存在')
                if sys.platform == 'darwin':
                    subprocess.Popen(['open', '-R', str(target)] if target.is_file() else ['open', str(target)])
                elif sys.platform == 'win32':
                    if target.is_file():
                        subprocess.Popen(['explorer', '/select,', str(target)])
                    else:
                        os.startfile(str(target))  # type: ignore[attr-defined]
                return self._send_json({'ok': True})

            if route == '/api/video/probe':
                video_path = Path(str(body.get('path', ''))).expanduser().resolve()
                ts = body.get('timestamp')
                data = probe_and_preview_video(video_path, float(ts) if ts is not None else None)
                return self._send_json({'ok': True, 'data': data})

            if route == '/api/pdf/info':
                pdf_path = Path(str(body.get('path', ''))).expanduser().resolve()
                return self._send_json({'ok': True, 'data': inspect_pdf(pdf_path)})

            if route == '/api/lessons/init':
                subject = str(body.get('subject', '')).strip()
                title = str(body.get('title', '')).strip()
                week = int(body.get('week', 1))
                session = int(body.get('session', 1))
                date_str = str(body.get('date', '')).strip() or datetime.now().strftime('%Y-%m-%d')
                roi = [int(v) for v in body.get('roi', [0, 0, 1920, 1080])]
                output_dir = str(body.get('output_dir', '')).strip() or None
                if not subject or not title:
                    raise ValueError('课程名与核心内容不能为空')
                lesson = create_lesson_native(subject, week, session, title, date_str, roi, output_dir)

                download_res = None
                source = str(body.get('source', '')).strip()
                if source:
                    download_res = start_lesson_download(lesson, source, continue_pipeline=bool(body.get('auto_run', True)))

                return self._send_json({
                    'ok': True,
                    'path': str(lesson),
                    'detail': inspect_lesson(lesson),
                    'download': download_res,
                })

            if route == '/api/lesson/download':
                lesson = validate_lesson_dir(body.get('path', ''))
                source = str(body.get('source', '')).strip()
                if not source:
                    raise ValueError('请提供本地视频路径或直链 HTTP URL')
                result = start_lesson_download(lesson, source, continue_pipeline=bool(body.get('continue_pipeline', True)))
                return self._send_json({'ok': True, 'data': result, 'detail': inspect_lesson(lesson)})

            if route == '/api/lesson/roi':
                lesson = validate_lesson_dir(body.get('path', ''))
                roi = [int(v) for v in body.get('roi', [])]
                if len(roi) != 4 or not (0 <= roi[0] < roi[2] and 0 <= roi[1] < roi[3]):
                    raise ValueError('ROI 坐标不合法，需要 x0 < x1 且 y0 < y1')
                cfg = load_yaml(lesson / 'lesson.yaml')
                cfg.setdefault('frames', {})['board_roi'] = roi
                if 'sample_seconds' in body:
                    cfg['frames']['sample_seconds'] = max(5, int(body['sample_seconds']))
                save_yaml(lesson / 'lesson.yaml', cfg)
                return self._send_json({'ok': True, 'detail': inspect_lesson(lesson)})

            if route == '/api/lesson/documents':
                lesson = validate_lesson_dir(body.get('path', ''))
                source = str(body.get('source', '')).strip()
                doc_id = str(body.get('id', 'textbook')).strip()
                title = str(body.get('title', '参考教材')).strip()
                page_ranges = body.get('pages', [])
                visual_pages = body.get('visual_pages', [])
                printed_offset = body.get('printed_offset')
                if not source or not page_ranges:
                    raise ValueError('请提供教材 PDF 路径和至少一个物理页码区间')
                cli_args = ['pipeline', 'documents', '--lesson', str(lesson), '--source', source, '--id', doc_id, '--title', title]
                for rng in page_ranges:
                    cli_args.extend(['--pages', str(int(rng[0])), str(int(rng[1]))])
                if visual_pages:
                    cli_args.extend(['--visual-pages', *[str(int(p)) for p in visual_pages]])
                if printed_offset is not None and str(printed_offset).strip() != '':
                    cli_args.extend(['--printed-offset', str(int(printed_offset))])
                code, out, err = run_cli(cli_args, timeout=180)
                if code != 0:
                    raise RuntimeError((err or out).strip() or '教材解析失败')
                return self._send_json({'ok': True, 'output': out, 'detail': inspect_lesson(lesson)})

            if route == '/api/buaa/login':
                st = BUAA_CLIENT.login(body.get('student_id'), body.get('password'))
                return self._send_json({'ok': True, 'data': st})

            if route == '/api/buaa/push-stream':
                origin = self._allowed_push_origin()
                item = BUAA_CLIENT.push_stream(body)
                return self._send_json({'ok': True, 'data': item}, cors_origin=origin)

            if route == '/api/buaa/streams/delete':
                BUAA_CLIENT.remove_pushed_stream(str(body.get('id', '')))
                return self._send_json({'ok': True})

            if route == '/api/buaa/queue/enqueue':
                tasks = body.get('tasks') or []
                if not isinstance(tasks, list) or not tasks:
                    raise ValueError('请至少选择一个课程课次')
                queued = BATCH_QUEUE.enqueue(tasks)
                return self._send_json({'ok': True, 'data': queued})

            if route == '/api/buaa/queue/clear':
                BATCH_QUEUE.clear_finished()
                return self._send_json({'ok': True, 'data': BATCH_QUEUE.list_items()})

            if route == '/api/lesson/action':
                lesson = validate_lesson_dir(body.get('path', ''))
                action = body.get('action', '')
                if action == 'run':
                    code, out, err = run_cli(['pipeline', 'run', '--lesson', str(lesson)], timeout=30)
                    if code != 0:
                        raise RuntimeError((err or out).strip() or '启动流水线失败')
                    return self._send_json({'ok': True, 'output': out.strip(), 'detail': inspect_lesson(lesson)})
                if action == 'stop':
                    res = stop_lesson_jobs(lesson)
                    return self._send_json({'ok': True, 'data': res, 'detail': inspect_lesson(lesson)})
                if action == 'render':
                    code, out, err = run_cli(['render', '--lesson', str(lesson)], timeout=120)
                    if code != 0:
                        raise RuntimeError((err or out).strip() or '重新渲染失败')
                    return self._send_json({'ok': True, 'output': out.strip(), 'detail': inspect_lesson(lesson)})
                if action == 'verify':
                    code, out, err = run_cli(['verify', '--lesson', str(lesson)], timeout=120)
                    return self._send_json({'ok': code == 0, 'output': (out or err).strip(), 'detail': inspect_lesson(lesson)})
                if action == 'freeze':
                    code, out, err = run_cli(['pipeline', 'freeze', '--lesson', str(lesson)], timeout=120)
                    if code != 0:
                        raise RuntimeError((err or out).strip() or '缓存冻结失败')
                    return self._send_json({'ok': True, 'output': out.strip(), 'detail': inspect_lesson(lesson)})
                if action == 'cleanup':
                    code, out, err = run_cli(['pipeline', 'cleanup', '--lesson', str(lesson)], timeout=120)
                    if code != 0:
                        raise RuntimeError((err or out).strip() or '音视频清理失败')
                    return self._send_json({'ok': True, 'output': out.strip(), 'detail': inspect_lesson(lesson)})
                raise ValueError(f'未知操作: {action}')

            self.send_error(HTTPStatus.NOT_FOUND)
        except Exception as error:
            self._send_error_json(str(error), HTTPStatus.BAD_REQUEST)


def main():
    parser = argparse.ArgumentParser(description='Lecture-to-Notes 本地可视化 Web 工作台服务')
    parser.add_argument('--host', default='127.0.0.1')
    parser.add_argument('--port', type=int, default=18765)
    args = parser.parse_args()

    server = ThreadingHTTPServer((args.host, args.port), WorkbenchHandler)
    print(f'Lecture-to-Notes Studio running at http://{args.host}:{args.port}', flush=True)
    print(f'Project root: {PROJECT_ROOT}', flush=True)
    print(f'Outputs root: {resolve_outputs_dir()}', flush=True)
    print(f'Runtime Python: {resolve_runtime_python()}', flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print('\nShutting down...', flush=True)
    finally:
        server.server_close()


if __name__ == '__main__':
    main()
