"""Local ASR after VAD; checkpoints retain decoded-to-source time mappings.

Supports both:
- macOS Apple Silicon: mlx-whisper (local 4-bit weights)
- Windows / Linux NVIDIA RTX GPU (and CPU fallback): faster-whisper (CTranslate2 CUDA float16 / int8)
"""
from course_context import LESSON_ROOT as ROOT, LESSON, MODEL_PATH, MODEL_CACHE
import importlib.util
import json
import math
import os
import sys
import time
import wave
import numpy as np

OUT = ROOT / '04_transcripts'
OUT.mkdir(exist_ok=True)
ASR_CFG = LESSON.get('asr', {})
PROMPT = ASR_CFG.get('initial_prompt', '以下是普通话课堂录音，请根据实际语音转写。')
CHUNK = int(ASR_CFG.get('chunk_seconds', 300))
LANGUAGE = LESSON.get('language', ASR_CFG.get('language', 'zh'))

vad = json.loads((OUT / 'speech_intervals.json').read_text(encoding='utf-8'))
assert vad.get('complete'), 'VAD must finish before ASR'


def timestamp(t, srt=False):
    ms = round(t * 1000)
    sep = ',' if srt else '.'
    return f'{ms // 3600000:02d}:{ms // 60000 % 60:02d}:{ms // 1000 % 60:02d}{sep}{ms % 1000:03d}'


def voiced_groups(start, end):
    groups = []
    for item in vad['intervals']:
        a = max(start, item['start'] - .15)
        b = min(end, item['end'] + .15)
        if b <= a:
            continue
        if groups and a - groups[-1][1] <= 3:
            groups[-1][1] = max(groups[-1][1], b)
        else:
            groups.append([a, b])
    return groups


def restore(t, mapping, end_point=False):
    for piece in mapping:
        if t < piece['decoded_end'] or (end_point and t <= piece['decoded_end']):
            return piece['source_start'] + max(0, min(t - piece['decoded_start'], piece['decoded_end'] - piece['decoded_start']))
    return mapping[-1]['source_end']


def select_backend():
    requested = str(os.environ.get('LECTURE_ASR_BACKEND') or ASR_CFG.get('backend', 'auto')).lower()
    has_mlx = importlib.util.find_spec('mlx_whisper') is not None
    has_fw = importlib.util.find_spec('faster_whisper') is not None
    if requested == 'mlx':
        if not has_mlx:
            raise RuntimeError('配置了 mlx 后端，但未安装 mlx_whisper')
        return 'mlx'
    if requested in {'faster_whisper', 'cuda', 'rtx'}:
        if not has_fw:
            raise RuntimeError('配置了 faster_whisper 后端，但未安装 faster-whisper；请运行 scripts/setup_windows_rtx.ps1')
        return 'faster_whisper'
    # Auto-detect by OS & availability
    if sys.platform == 'darwin' and has_mlx and MODEL_PATH.is_dir():
        return 'mlx'
    if has_fw:
        return 'faster_whisper'
    if has_mlx:
        return 'mlx'
    raise RuntimeError('未找到可用的本地 ASR 引擎：macOS 请安装 mlx-whisper，Windows/RTX 请安装 faster-whisper')


BACKEND = select_backend()
FW_MODEL = None
ACTIVE_MODEL_SOURCE = str(MODEL_PATH)

if BACKEND == 'mlx':
    import mlx_whisper  # type: ignore
    ACTIVE_MODEL_SOURCE = str(MODEL_PATH)
    print(f'ASR backend: mlx_whisper ({ACTIVE_MODEL_SOURCE})', flush=True)
else:
    from faster_whisper import WhisperModel  # type: ignore
    device = str(os.environ.get('LECTURE_ASR_DEVICE') or ASR_CFG.get('device', 'auto')).lower()
    compute_type = str(os.environ.get('LECTURE_ASR_COMPUTE_TYPE') or ASR_CFG.get('compute_type', 'auto')).lower()
    if device == 'auto':
        try:
            import torch  # type: ignore
            device = 'cuda' if torch.cuda.is_available() else 'cpu'
        except ImportError:
            device = 'cuda'
    if compute_type == 'auto':
        compute_type = 'float16' if device == 'cuda' else 'int8'

    win_model = str(ASR_CFG.get('windows_model') or 'large-v3-turbo')
    local_candidate = MODEL_CACHE / win_model
    model_arg = str(local_candidate) if local_candidate.is_dir() else win_model
    MODEL_CACHE.mkdir(parents=True, exist_ok=True)
    try:
        FW_MODEL = WhisperModel(model_arg, device=device, compute_type=compute_type, download_root=str(MODEL_CACHE))
    except Exception as cuda_err:
        if device == 'cuda':
            print(f'CUDA init failed ({cuda_err}), falling back to CPU int8...', flush=True)
            device, compute_type = 'cpu', 'int8'
            FW_MODEL = WhisperModel(model_arg, device=device, compute_type=compute_type, download_root=str(MODEL_CACHE))
        else:
            raise
    ACTIVE_MODEL_SOURCE = f'faster-whisper:{win_model}:{device}:{compute_type}'
    print(f'ASR backend: {ACTIVE_MODEL_SOURCE}', flush=True)


def transcribe_audio(audio_np: np.ndarray) -> dict:
    if BACKEND == 'mlx':
        return mlx_whisper.transcribe(
            audio_np,
            path_or_hf_repo=ACTIVE_MODEL_SOURCE,
            language=LANGUAGE,
            task='transcribe',
            verbose=False,
            condition_on_previous_text=False,
            initial_prompt=PROMPT,
            word_timestamps=False,
            temperature=(0., .2, .4, .6, .8, 1.),
        )
    segments_iter, info = FW_MODEL.transcribe(
        audio_np,
        language=LANGUAGE,
        task='transcribe',
        initial_prompt=PROMPT,
        condition_on_previous_text=False,
        beam_size=5,
        vad_filter=False,
        temperature=[0.0, 0.2, 0.4, 0.6, 0.8, 1.0],
    )
    segs = []
    texts = []
    for idx, seg in enumerate(segments_iter):
        txt = (seg.text or '').strip()
        texts.append(txt)
        segs.append({
            'id': idx,
            'start': float(seg.start),
            'end': float(seg.end),
            'text': txt,
            'avg_logprob': float(getattr(seg, 'avg_logprob', 0.0) or 0.0),
            'no_speech_prob': float(getattr(seg, 'no_speech_prob', 0.0) or 0.0),
        })
    return {'text': ''.join(texts), 'segments': segs, 'language': getattr(info, 'language', LANGUAGE)}


with wave.open(str(ROOT / '01_audio/audio.wav')) as wav:
    rate = wav.getframerate()
    length = wav.getnframes() / rate
    assert rate == 16000 and wav.getnchannels() == 1
    all_segments = []
    for chunk, start in enumerate(range(0, math.ceil(length), CHUNK)):
        path = OUT / f'chunk_{chunk:03d}.json'
        if path.exists():
            result = json.loads(path.read_text(encoding='utf-8'))
        else:
            arrays = []
            mapping = []
            position = 0.0
            for a, b in voiced_groups(start, min(start + CHUNK, length)):
                first = round(a * rate)
                last = round(b * rate)
                wav.setpos(first)
                samples = np.frombuffer(wav.readframes(last - first), dtype=np.int16).astype(np.float32) / 32768
                if not len(samples):
                    continue
                seconds = len(samples) / rate
                arrays.append(samples)
                mapping.append({
                    'decoded_start': position,
                    'decoded_end': position + seconds,
                    'source_start': first / rate - start,
                    'source_end': first / rate - start + seconds,
                })
                position += seconds
            began = time.monotonic()
            print(f'START {chunk + 1} {timestamp(start)} voiced_seconds={position:.2f}', flush=True)
            if arrays:
                result = transcribe_audio(np.concatenate(arrays))
                result['decoder_segments'] = [dict(s) for s in result['segments']]
                for segment in result['segments']:
                    segment['start'] = restore(max(0, segment['start']), mapping)
                    segment['end'] = max(segment['start'], restore(max(0, segment['end']), mapping, True))
            else:
                result = {'text': '', 'segments': [], 'language': LANGUAGE, 'decoder_segments': []}
            result.update(chunk_start=start, model_source=ACTIVE_MODEL_SOURCE, asr_backend=BACKEND, vad_before_decode=True, time_mapping=mapping)
            temporary = path.with_suffix('.tmp')
            temporary.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
            temporary.replace(path)
            print(f'DONE {chunk + 1} elapsed={time.monotonic() - began:.1f}s segments={len(result["segments"])}', flush=True)
        for segment in result['segments']:
            s = dict(segment)
            s['start'] += start
            s['end'] += start
            s['id'] = len(all_segments)
            s['model_source'] = result.get('model_source', ACTIVE_MODEL_SOURCE)
            all_segments.append(s)
        merged = {'models': sorted({s['model_source'] for s in all_segments}), 'language': LANGUAGE, 'duration': length, 'segments': all_segments}
        (OUT / 'lecture_segments.json').write_text(json.dumps(merged, ensure_ascii=False, indent=2), encoding='utf-8')
        (OUT / 'lecture_timestamped.txt').write_text(
            '\n'.join(f'[{timestamp(s["start"])} --> {timestamp(s["end"])}] {s["text"].strip()}' for s in all_segments),
            encoding='utf-8',
        )
        (OUT / 'lecture.srt').write_text(
            '\n\n'.join(f'{i}\n{timestamp(s["start"], True)} --> {timestamp(s["end"], True)}\n{s["text"].strip()}' for i, s in enumerate(all_segments, 1)),
            encoding='utf-8',
        )

print('COMPLETE', len(all_segments), flush=True)
(OUT / 'asr_complete.json').write_text(
    json.dumps({'complete': True, 'chunks': math.ceil(length / CHUNK), 'segments': len(all_segments), 'duration': length, 'vad_before_decode': True, 'backend': BACKEND}, ensure_ascii=False, indent=2),
    encoding='utf-8',
)
