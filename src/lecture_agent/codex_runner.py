"""Configurable project Codex CLI execution with per-task evidence and completion gates."""
from pathlib import Path
from datetime import datetime, timezone
import argparse
import hashlib
import json
import os
import shlex
import shutil
import subprocess
import sys
import yaml

PROJECT = Path(__file__).resolve().parents[2]


def resolve_codex_binary(config: dict) -> str:
    custom = str(config.get('codex_bin') or os.environ.get('LECTURE_CODEX_BIN') or '').strip()
    if custom:
        candidate = Path(custom).expanduser()
        if candidate.is_file():
            return str(candidate)
        found = shutil.which(custom)
        if found:
            return found
        raise RuntimeError(f'找不到配置的 Codex CLI 路径: {custom}')
    names = ['codex.cmd', 'codex.exe', 'codex'] if sys.platform == 'win32' else ['codex']
    for name in names:
        found = shutil.which(name)
        if found:
            return found
    raise RuntimeError('找不到 Codex CLI。请先安装 @openai/codex 或在网页设置页指定 Codex 可执行文件路径。')


def build_command(executable: str, config: dict, lesson: Path, folder: Path, images=()) -> list[str]:
    model = str(config.get('model') or '').strip()
    effort = str(config.get('reasoning_effort') or '').strip()
    sandbox = str(config.get('sandbox') or 'workspace-write').strip() or 'workspace-write'
    profile = str(config.get('profile') or '').strip()
    extra = config.get('extra_args') or []
    if isinstance(extra, str):
        extra = shlex.split(extra, posix=(sys.platform != 'win32'))
    elif not isinstance(extra, list):
        extra = []

    command = [
        executable, '-a', 'never', 'exec',
        '--sandbox', sandbox,
        '--skip-git-repo-check',
        '--ephemeral',
        '-C', str(PROJECT),
    ]
    if profile:
        command.extend(['-p', profile])
    if model:
        command.extend(['--model', model])
    if effort:
        command.extend(['-c', f'model_reasoning_effort="{effort}"'])
    for token in extra:
        tok = str(token).strip()
        if tok:
            command.append(tok)
    command.extend(['--json', '--output-last-message', str(folder / 'last_message.md')])

    lesson_resolved = lesson.resolve()
    if not lesson_resolved.is_relative_to(PROJECT.resolve()):
        command.extend(['--add-dir', str(lesson_resolved)])
    for image in images:
        command.extend(['--image', str(image)])
    command.extend(['--', '-'])
    return command


def execute(lesson, task, prompt, images=(), expected_outputs=(), gates=None):
    config = yaml.safe_load((PROJECT / 'configs/default.yaml').read_text(encoding='utf-8')).get('agent', {}) or {}
    model = str(config.get('model') or '').strip()
    effort = str(config.get('reasoning_effort') or '').strip()
    strict_cache = bool(config.get('strict_model_cache', False))

    cache = Path.home() / '.codex/models_cache.json'
    if strict_cache and model and cache.exists():
        available = next((m for m in json.loads(cache.read_text(encoding='utf-8')).get('models', []) if m.get('slug') == model), None)
        levels = {e['effort'] for e in (available or {}).get('supported_reasoning_levels', [])}
        if available is None or (effort and levels and effort not in levels):
            raise RuntimeError(f'本机模型列表未确认所需模型({model})与推理强度({effort})，已按严格模式阻止执行；可在设置页关闭 strict_model_cache 或切换模型。')

    executable = resolve_codex_binary(config)
    folder = lesson / '_runs/workflow_validation/codex' / task
    folder.mkdir(parents=True, exist_ok=True)
    completion = folder / 'completed.json'
    digest = hashlib.sha256(prompt.encode('utf-8')).hexdigest()

    if completion.exists() and all((lesson / x).is_file() for x in expected_outputs):
        previous = json.loads(completion.read_text(encoding='utf-8'))
        gates_valid = True
        for filename, fields in (gates or {}).items():
            try:
                data = json.loads((lesson / filename).read_text(encoding='utf-8'))
                gates_valid &= all(data.get(key) == value and type(data.get(key)) is type(value) for key, value in fields.items())
            except (OSError, ValueError):
                gates_valid = False
        if previous.get('model') == model and previous.get('reasoning_effort') == effort and previous.get('prompt_sha256') == digest and gates_valid:
            return previous

    if (folder / 'execution.json').exists():
        history = folder.parent / '_history'
        history.mkdir(exist_ok=True)
        folder.rename(history / (task + '_' + datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')))
        folder.mkdir()

    (folder / 'prompt.md').write_text(prompt, encoding='utf-8')
    command = build_command(executable, config, lesson, folder, images=images)
    metadata = {
        'model': model,
        'reasoning_effort': effort,
        'sandbox': str(config.get('sandbox') or 'workspace-write'),
        'profile': str(config.get('profile') or ''),
        'command': command,
        'task': task,
        'prompt_sha256': digest,
        'started_at': datetime.now(timezone.utc).isoformat(),
        'status': 'running',
        'images': [str(p.relative_to(lesson)) for p in images],
    }
    (folder / 'execution.json').write_text(json.dumps(metadata, ensure_ascii=False, indent=2), encoding='utf-8')
    with (folder / 'events.jsonl').open('w', encoding='utf-8') as stdout, (folder / 'stderr.log').open('w', encoding='utf-8') as stderr:
        result = subprocess.run(command, input=prompt, text=True, encoding='utf-8', stdout=stdout, stderr=stderr, cwd=PROJECT)

    metadata.update(
        returncode=result.returncode,
        status='completed' if result.returncode == 0 else 'failed',
        finished_at=datetime.now(timezone.utc).isoformat(),
    )
    metadata['missing_outputs'] = [x for x in expected_outputs if not (lesson / x).is_file()]
    if metadata['missing_outputs']:
        metadata['status'] = 'failed'
    metadata['gate_errors'] = []
    for filename, fields in (gates or {}).items():
        try:
            data = json.loads((lesson / filename).read_text(encoding='utf-8'))
            for key, wanted in fields.items():
                if data.get(key) != wanted:
                    metadata['gate_errors'].append(f'{filename}: {key} != {wanted}')
        except (OSError, ValueError) as error:
            metadata['gate_errors'].append(f'{filename}: {error}')
    if metadata['gate_errors']:
        metadata['status'] = 'incomplete'
    (folder / 'execution.json').write_text(json.dumps(metadata, ensure_ascii=False, indent=2), encoding='utf-8')
    if result.returncode or metadata['missing_outputs'] or metadata['gate_errors']:
        raise RuntimeError(f'Codex任务{task}未完成，见{folder}；未标为完成。')
    completion.write_text(json.dumps(metadata, ensure_ascii=False, indent=2), encoding='utf-8')
    return metadata


def main():
    from .cli import lesson_path
    parser = argparse.ArgumentParser()
    parser.add_argument('--lesson', required=True)
    parser.add_argument('--task', required=True)
    parser.add_argument('--prompt', type=Path, required=True)
    args = parser.parse_args()
    execute(lesson_path(args.lesson), args.task, args.prompt.read_text(encoding='utf-8'))


if __name__ == '__main__':
    main()
