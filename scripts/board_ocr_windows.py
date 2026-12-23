#!/usr/bin/env python3
"""Cross-platform board OCR for Windows (RTX/DirectML/CPU) and Linux.

Outputs the exact same JSONL schema as scripts/board_ocr.swift:
  {"file": "0001_00-00-00.jpg", "lines": [{"text": "...", "confidence": 0.98, "bbox": [x, y, w, h]}]}
where bbox uses normalized [0..1] bottom-left coordinates matching Apple Vision
so downstream export_ocr.py and board_review.py sort lines identically across OSes.
"""
from __future__ import annotations

from pathlib import Path
import json
import sys


def _quad_to_vision_bbox(quad, width: int, height: int) -> list[float]:
    xs = [float(pt[0]) for pt in quad]
    ys = [float(pt[1]) for pt in quad]
    x0 = max(0.0, min(xs)) / max(1, width)
    x1 = min(float(width), max(xs)) / max(1, width)
    y_top = max(0.0, min(ys)) / max(1, height)
    y_bot = min(float(height), max(ys)) / max(1, height)
    # Apple Vision uses bottom-left origin: larger y = higher on image
    vision_y = max(0.0, 1.0 - y_bot)
    return [round(x0, 6), round(vision_y, 6), round(max(0.0, x1 - x0), 6), round(max(0.0, y_bot - y_top), 6)]


def _load_backend():
    from PIL import Image
    try:
        from rapidocr_onnxruntime import RapidOCR  # type: ignore
        engine = RapidOCR()

        def run_rapid(path: Path) -> list[dict]:
            with Image.open(path) as im:
                w, h = im.size
            result, _ = engine(str(path))
            lines = []
            for item in (result or []):
                quad, text, score = item[0], str(item[1]).strip(), float(item[2])
                if not text:
                    continue
                lines.append({'text': text, 'confidence': round(score, 4), 'bbox': _quad_to_vision_bbox(quad, w, h)})
            return lines

        return 'rapidocr_onnxruntime', run_rapid
    except ImportError:
        pass

    try:
        import easyocr  # type: ignore
        import torch  # type: ignore
        use_gpu = bool(torch.cuda.is_available())
        reader = easyocr.Reader(['ch_sim', 'en'], gpu=use_gpu)

        def run_easy(path: Path) -> list[dict]:
            with Image.open(path) as im:
                w, h = im.size
            results = reader.readtext(str(path))
            lines = []
            for quad, text, score in (results or []):
                cleaned = str(text).strip()
                if not cleaned:
                    continue
                lines.append({'text': cleaned, 'confidence': round(float(score), 4), 'bbox': _quad_to_vision_bbox(quad, w, h)})
            return lines

        return f'easyocr(cuda={use_gpu})', run_easy
    except ImportError:
        pass

    raise RuntimeError(
        'Windows/Linux 板书 OCR 需要安装 rapidocr-onnxruntime 或 easyocr。'
        '请运行: pip install rapidocr-onnxruntime（推荐）或 scripts/setup_windows_rtx.ps1'
    )


def main():
    if len(sys.argv) < 3:
        raise SystemExit('Usage: board_ocr_windows.py <board_images_dir> <output_jsonl>')
    input_dir = Path(sys.argv[1]).resolve()
    output_path = Path(sys.argv[2]).resolve()
    output_path.parent.mkdir(parents=True, exist_ok=True)

    backend_name, recognize = _load_backend()
    files = sorted(p for p in input_dir.iterdir() if p.is_file() and p.suffix.lower() == '.jpg')
    print(f'Board OCR backend: {backend_name}, images: {len(files)}', flush=True)

    with output_path.open('w', encoding='utf-8') as handle:
        for index, file in enumerate(files, 1):
            try:
                lines = recognize(file)
            except Exception as err:
                print(f'OCR error {file.name}: {err}', file=sys.stderr, flush=True)
                lines = []
            record = {'file': file.name, 'lines': lines}
            handle.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + '\n')
            handle.flush()
            if index % 25 == 0 or index == len(files):
                print(f'OCR {index}/{len(files)}', flush=True)


if __name__ == '__main__':
    main()
