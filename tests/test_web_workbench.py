"""End-to-end verification for lecture-to-notes visual web workbench."""
from pathlib import Path
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
import wave

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT / 'web'))
import server  # noqa: E402
from buaa_courses import BuaaCourseClient  # noqa: E402


class WebWorkbenchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_custom_output_dir_lesson_init_and_inspect(self):
        custom_out = self.root / 'my_custom_notes'
        lesson = server.create_lesson_native(
            subject='动力系统',
            week=6,
            session=1,
            title='极限环与庞加莱映射',
            date_str='2026-10-20',
            roi=[100, 80, 1820, 980],
            output_dir=str(custom_out),
        )
        self.assertTrue((lesson / 'lesson.yaml').is_file())
        self.assertTrue(lesson.is_relative_to(custom_out.resolve()))

        detail = server.inspect_lesson(lesson)
        self.assertEqual(detail['subject'], '动力系统')
        self.assertEqual(detail['roi'], [100, 80, 1820, 980])
        self.assertEqual(len(detail['stages']), 11)
        self.assertEqual(detail['overall_status'], 'waiting_input')

        # Simulate audio + 2 ASR chunks to verify fine-grained progress & heatmap
        wav_path = lesson / '01_audio/audio.wav'
        with wave.open(str(wav_path), 'wb') as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(16000)
            w.writeframes(b'\x00\x00' * 16000 * 600)  # 10 min -> 2 chunks of 300s
        (lesson / '04_transcripts/chunk_000.json').write_text(
            json.dumps({'chunk_start': 0, 'segments': [{'start': 0, 'end': 5, 'text': '测试'}]}),
            encoding='utf-8',
        )
        detail2 = server.inspect_lesson(lesson)
        self.assertEqual(detail2['stats']['asr_done_chunks'], 1)
        self.assertEqual(detail2['stats']['asr_total_chunks'], 2)
        self.assertEqual(len(detail2['asr_chunks']), 2)
        self.assertTrue(detail2['asr_chunks'][0]['done'])
        self.assertFalse(detail2['asr_chunks'][1]['done'])
        asr_stage = next(s for s in detail2['stages'] if s['id'] == 'asr')
        self.assertEqual(asr_stage['status'], 'partial')
        self.assertEqual(asr_stage['progress'], 50.0)

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), '需要 ffmpeg/ffprobe')
    def test_video_probe_and_roi_preview_extraction(self):
        video = self.root / 'sample.mp4'
        subprocess.run([
            'ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'color=c=teal:s=640x360:r=10',
            '-t', '2', '-c:v', 'libx264', '-pix_fmt', 'yuv420p', str(video),
        ], check=True)
        info = server.probe_and_preview_video(video, timestamp_sec=0.5)
        self.assertEqual(info['width'], 640)
        self.assertEqual(info['height'], 360)
        self.assertTrue(info['preview_url'].startswith('/api/video/preview/'))
        token = info['preview_url'].removeprefix('/api/video/preview/').removesuffix('.jpg')
        self.assertTrue(server.PREVIEW_CACHE[token].is_file())

    def test_filesystem_browser_and_doctor(self):
        sub = self.root / 'folder_a'
        sub.mkdir()
        (self.root / 'demo.mp4').write_bytes(b'1234')
        res = server.browse_filesystem(str(self.root), mode='video')
        names = [e['name'] for e in res['entries']]
        self.assertIn('folder_a', names)
        self.assertIn('demo.mp4', names)

        doc = server.run_doctor()
        self.assertGreaterEqual(doc['total_count'], 8)
        self.assertIn('checks', doc)

    def test_pushed_stream_redacts_signed_url_on_disk(self):
        client = BuaaCourseClient()
        res = client.push_stream({
            'course_name': '动力系统',
            'title': '第5周回放',
            'media_url': 'https://resource.msa.buaa.edu.cn/video/123.mp4?token=SECRET_TOKEN_XYZ',
            'stream_role': 'teacher',
            'duration_seconds': 5400,
        })
        self.assertTrue(res['has_live_url'])
        self.assertNotIn('SECRET_TOKEN_XYZ', res['media_preview'])
        # Ensure secret token is not persisted in disk metadata
        saved = (PROJECT / '.web_pushed_streams.json').read_text(encoding='utf-8')
        self.assertNotIn('SECRET_TOKEN_XYZ', saved)
        client.remove_pushed_stream(res['id'])

    def test_windows_ocr_bbox_matches_vision_top_to_bottom_sort(self):
        sys.path.insert(0, str(PROJECT / 'scripts'))
        from board_ocr_windows import _quad_to_vision_bbox
        # Top line at y=100..150, bottom line at y=800..850 in a 1920x1080 image
        top_box = _quad_to_vision_bbox([[100, 100], [500, 100], [500, 150], [100, 150]], 1920, 1080)
        bot_box = _quad_to_vision_bbox([[100, 800], [500, 800], [500, 850], [100, 850]], 1920, 1080)
        # Vision coordinates have larger y for higher lines on image
        self.assertGreater(top_box[1], bot_box[1])
        self.assertAlmostEqual(top_box[2], 400 / 1920, places=4)

    def test_codex_discovery_and_command_builder(self):
        info = server.discover_codex_models()
        self.assertIsInstance(info['models'], list)
        self.assertGreaterEqual(len(info['models']), 1)

        # Verify custom Codex CLI parameters without requiring PyYAML
        codex_code = (PROJECT / 'src/lecture_agent/codex_runner.py').read_text(encoding='utf-8')
        self.assertIn('strict_model_cache', codex_code)
        self.assertIn('codex.cmd', codex_code)
        self.assertIn('--add-dir', codex_code)


if __name__ == '__main__':
    unittest.main()
