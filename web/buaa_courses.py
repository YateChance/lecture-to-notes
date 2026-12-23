#!/usr/bin/env python3
"""BUAA course catalog & classroom replay discovery module (stdlib only).

Supports:
1. BUAA SSO + iClass semester course & session discovery (reusing the proven
   zero-dependency protocol from the sibling BUAA workspace).
2. Optional MSA Classroom (classroom.msa.buaa.edu.cn) session/stream lookup
   and local browser push receiver (teacher stream vs PPT stream separated).
3. Sequential batch queue for downloading & running pipelines on selected lessons.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path
import http.cookiejar
import json
import os
import re
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SIBLING_CRED_PATH = PROJECT_ROOT.parent / '账号密码.txt'
PUSHED_STREAMS_PATH = PROJECT_ROOT / '.web_pushed_streams.json'

UA = (
    'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) '
    'AppleWebKit/537.36 (KHTML, like Gecko) '
    'Chrome/130.0.0.0 Safari/537.36'
)

SSO_LOGIN_URL = 'https://sso.buaa.edu.cn/login'
JUMP_URL = 'https://iclass.buaa.edu.cn:8346/?type=jumpMyCenter'
LOGIN_BUAA_URL = 'https://iclass.buaa.edu.cn:8346/eschool/app/user/login_buaa.do'
SCHEDULE_URL = 'https://iclass.buaa.edu.cn:8347/app/course/get_stu_course_sched.action'
COURSE_DETAIL_URL = 'https://iclass.buaa.edu.cn:8347/app/my/get_my_course_sign_detail.action'


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class _TrackingRedirect(urllib.request.HTTPRedirectHandler):
    def __init__(self):
        super().__init__()
        self.urls: list[str] = []

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        self.urls.append(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _ssl_ctx():
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


def _make_direct_opener():
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        urllib.request.HTTPSHandler(context=_ssl_ctx()),
        _NoRedirect(),
    )


def _make_sso_openers():
    jar = http.cookiejar.CookieJar()
    no_proxy = urllib.request.ProxyHandler({})
    https_h = urllib.request.HTTPSHandler(context=_ssl_ctx())
    cookie_h = urllib.request.HTTPCookieProcessor(jar)
    tracker = _TrackingRedirect()
    direct = urllib.request.build_opener(no_proxy, https_h, cookie_h, _NoRedirect())
    follow = urllib.request.build_opener(no_proxy, https_h, cookie_h, tracker)
    return direct, follow, tracker, jar


def _raw_http(opener, url, method='GET', data=None, headers=None, timeout=18):
    hdrs = {'User-Agent': UA}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        resp = opener.open(req, timeout=timeout)
        return resp.status, dict(resp.headers.items()), resp.read(), resp.geturl()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers.items()), e.read(), e.geturl()


def _extract_execution(html_text: str) -> str | None:
    for pat in (
        r'name="execution"[^>]*value="([^"]*)"',
        r'value="([^"]*)"[^>]*name="execution"',
    ):
        m = re.search(pat, html_text)
        if m:
            return m.group(1)
    return None


def _extract_login_name(url: str) -> str | None:
    for part in re.split(r'[?&#]', url):
        if part.startswith('loginName='):
            return urllib.parse.unquote_plus(part[len('loginName='):])
    return None


def read_sibling_credentials() -> tuple[str | None, str | None]:
    if not SIBLING_CRED_PATH.is_file():
        return None, None
    try:
        text = SIBLING_CRED_PATH.read_text(encoding='utf-8')
        sid = re.search(r'账号[：:]\s*(\S+)', text)
        pwd = re.search(r'密码[：:]\s*(\S+)', text)
        if sid and pwd:
            return sid.group(1).strip().lower(), pwd.group(1).strip()
    except OSError:
        pass
    return None, None


def _fmt_iso(yyyymmdd: str) -> str:
    return f'{yyyymmdd[:4]}-{yyyymmdd[4:6]}-{yyyymmdd[6:8]}'


def _infer_week_and_session(sessions: list[dict]) -> list[dict]:
    """Chronologically number week & per-week session index for a course."""
    ordered = sorted(sessions, key=lambda s: (s.get('teach_date', ''), s.get('begin_time', '')))
    if not ordered:
        return []
    first_dt = None
    for s in ordered:
        d = s.get('teach_date', '')
        if re.fullmatch(r'\d{4}-\d{2}-\d{2}', d):
            first_dt = datetime.strptime(d, '%Y-%m-%d').date()
            break
    first_monday = (first_dt - timedelta(days=first_dt.weekday())) if first_dt else None
    week_counters: dict[int, int] = {}
    for s in ordered:
        d = s.get('teach_date', '')
        week_num = 1
        if first_monday and re.fullmatch(r'\d{4}-\d{2}-\d{2}', d):
            cur = datetime.strptime(d, '%Y-%m-%d').date()
            week_num = max(1, (cur - first_monday).days // 7 + 1)
        week_counters[week_num] = week_counters.get(week_num, 0) + 1
        s['inferred_week'] = week_num
        s['inferred_session'] = week_counters[week_num]
    ordered.reverse()  # newest first for UI convenience
    return ordered


class BuaaCourseClient:
    """In-memory BUAA SSO + iClass course catalog + MSA stream helper."""

    def __init__(self):
        self._lock = threading.RLock()
        self.student_id: str | None = None
        self.password: str | None = None
        self.login_name: str | None = None
        self.class_id: str | None = None
        self.real_name: str | None = None
        self.logged_in_at: float = 0.0
        self.cookie_jar: http.cookiejar.CookieJar | None = None
        self.cached_catalog: dict | None = None
        self.pushed_streams: list[dict] = self._load_pushed_streams()

    def _load_pushed_streams(self) -> list[dict]:
        try:
            if PUSHED_STREAMS_PATH.is_file():
                data = json.loads(PUSHED_STREAMS_PATH.read_text(encoding='utf-8'))
                if isinstance(data, list):
                    return data
        except (OSError, ValueError):
            pass
        return []

    def _save_pushed_streams(self) -> None:
        # Store redacted metadata only (signed media URLs stay in memory only, never persisted on disk!)
        safe = []
        for item in self.pushed_streams:
            safe.append({
                'id': item['id'],
                'course_name': item.get('course_name', ''),
                'title': item.get('title', ''),
                'date': item.get('date', ''),
                'page_url': item.get('page_url', ''),
                'stream_role': item.get('stream_role', 'teacher'),
                'duration_seconds': item.get('duration_seconds'),
                'received_at': item.get('received_at'),
                'has_live_url': False,
            })
        try:
            PUSHED_STREAMS_PATH.write_text(json.dumps(safe[-40:], ensure_ascii=False, indent=2), encoding='utf-8')
        except OSError:
            pass

    def status(self) -> dict:
        saved_sid, _ = read_sibling_credentials()
        with self._lock:
            return {
                'logged_in': bool(self.login_name and self.class_id),
                'student_id': self.student_id or saved_sid or '',
                'real_name': self.real_name or '',
                'has_saved_credentials': bool(saved_sid),
                'saved_student_id': saved_sid or '',
                'cached_course_count': len((self.cached_catalog or {}).get('courses', [])),
                'pushed_streams_count': len([x for x in self.pushed_streams if x.get('media_url')]),
            }

    def login(self, student_id: str | None = None, password: str | None = None) -> dict:
        sid = (student_id or '').strip().lower()
        pwd = (password or '').strip()
        if not sid or not pwd:
            saved_sid, saved_pwd = read_sibling_credentials()
            sid = sid or (saved_sid or '')
            pwd = pwd or (saved_pwd or '')
        if not sid or not pwd:
            raise ValueError('请输入北航学号和统一认证密码（或先在同级目录保存 账号密码.txt）')

        with self._lock:
            self._perform_sso_login(sid, pwd)
            return self.status()

    def _perform_sso_login(self, student_id: str, password: str):
        direct, follow, tracker, jar = _make_sso_openers()
        st, _, body, _ = _raw_http(direct, SSO_LOGIN_URL, 'GET')
        if st not in (301, 302, 303, 307, 308):
            html = body.decode('utf-8', 'replace')
            if 'captcha' in html.lower() and 'name="captcha"' in html.lower():
                raise RuntimeError('统一认证触发了图形验证码，请先在浏览器登录一次 SSO 或使用下方的「浏览器回放一键推送」')
            execution = _extract_execution(html)
            if not execution:
                raise RuntimeError(f'无法解析统一认证页面 execution 参数 (HTTP {st})')
            form = urllib.parse.urlencode({
                'username': student_id,
                'password': password,
                'submit': '登录',
                'type': 'username_password',
                'execution': execution,
                '_eventId': 'submit',
            }).encode('utf-8')
            st2, _, body2, _ = _raw_http(
                direct, SSO_LOGIN_URL, 'POST', data=form,
                headers={'Content-Type': 'application/x-www-form-urlencoded'},
            )
            if st2 not in (301, 302, 303, 307, 308):
                html2 = body2.decode('utf-8', 'replace')
                if 'continueForm' in html2:
                    exec2 = _extract_execution(html2)
                    if not exec2:
                        raise RuntimeError('SSO 风险确认页缺少 execution 参数')
                    form2 = urllib.parse.urlencode({'execution': exec2, '_eventId': 'ignoreAndContinue'}).encode('utf-8')
                    st3, _, _, _ = _raw_http(
                        direct, SSO_LOGIN_URL, 'POST', data=form2,
                        headers={'Content-Type': 'application/x-www-form-urlencoded'},
                    )
                    if st3 >= 400:
                        raise RuntimeError(f'SSO 风险确认提交失败 (HTTP {st3})')
                else:
                    raise RuntimeError('统一认证登录失败，请检查学号/密码或校园网连接')

        tracker.urls.clear()
        _, _, _, final_url = _raw_http(follow, JUMP_URL, 'GET')
        login_name = _extract_login_name(final_url)
        if not login_name:
            for u in reversed(tracker.urls):
                login_name = _extract_login_name(u)
                if login_name:
                    break
        if not login_name:
            raise RuntimeError('未能从智慧教室获取 loginName，请确认已接入北航校园网 / VPN')

        qs = urllib.parse.urlencode({
            'phone': login_name,
            'password': '',
            'verificationType': '2',
            'verificationUrl': '',
            'userLevel': '1',
        })
        _, _, body_l, _ = _raw_http(direct, f'{LOGIN_BUAA_URL}?{qs}', 'GET')
        data_l = json.loads(body_l.decode('utf-8', 'replace'))
        if str(data_l.get('STATUS')) != '0':
            raise RuntimeError(data_l.get('ERRMSG') or '智慧教室登录失败')
        result = data_l.get('result') or {}
        class_id = str(result.get('id') or '')
        if not class_id:
            raise RuntimeError('智慧教室未返回用户 ID')

        self.student_id = student_id
        self.password = password
        self.login_name = login_name
        self.class_id = class_id
        self.real_name = result.get('realName') or student_id
        self.logged_in_at = time.time()
        self.cookie_jar = jar

    def _ensure_login(self):
        with self._lock:
            if not (self.login_name and self.class_id):
                self.login()

    def _iclass_post(self, url: str, params: dict, allow_empty=False):
        self._ensure_login()
        opener = _make_direct_opener()

        def call():
            with self._lock:
                cid, lname = self.class_id, self.login_name
            q = {'id': cid, **params}
            _, _, body, _ = _raw_http(
                opener, f'{url}?{urllib.parse.urlencode(q)}', 'POST',
                data=b'', headers={'Sessionid': lname},
            )
            return json.loads(body.decode('utf-8', 'replace'))

        res = call()
        st = str(res.get('STATUS', ''))
        if st in ('4001', '401'):
            self.login(self.student_id, self.password)
            res = call()
            st = str(res.get('STATUS', ''))
        if st == '2' and allow_empty:
            return res
        if st != '0':
            raise RuntimeError(res.get('ERRMSG') or f'智慧教室返回异常 STATUS={st}')
        return res

    def _query_day(self, ymd: str) -> list[dict]:
        res = self._iclass_post(SCHEDULE_URL, {'dateStr': ymd}, allow_empty=True)
        raw_list = res.get('result') or [] if str(res.get('STATUS')) == '0' else []
        if isinstance(raw_list, dict):
            raw_list = [raw_list]
        out = []
        for item in raw_list:
            b_name = item.get('teachBuildName') or ''
            c_name = item.get('classroomName') or ''
            classroom = f'{b_name} {c_name}'.strip() if b_name and not c_name.startswith(b_name) else c_name
            out.append({
                'course_id': str(item.get('courseId') or ''),
                'course_name': item.get('courseName') or '未知课程',
                'course_num': item.get('courseNum') or '',
                'course_type': item.get('courseType') or '',
                'teacher': item.get('teacherName') or '',
                'classroom': classroom,
            })
        return out

    def _query_course_sessions(self, course_id: str) -> list[dict]:
        res = self._iclass_post(COURSE_DETAIL_URL, {'courseId': str(course_id)}, allow_empty=True)
        raw_list = res.get('result') or [] if str(res.get('STATUS')) == '0' else []
        sessions = []
        for row in raw_list:
            begin = row.get('classBeginTime') or ''
            end = row.get('classEndTime') or ''
            t_raw = str(row.get('teachTime') or '')
            teach_date = _fmt_iso(t_raw) if len(t_raw) == 8 and t_raw.isdigit() else (begin[:10] if len(begin) >= 10 else t_raw)
            sessions.append({
                'schedule_id': str(row.get('courseSchedId') or row.get('id') or ''),
                'course_id': str(row.get('courseId') or course_id),
                'teach_date': teach_date,
                'begin_time': begin,
                'end_time': end,
            })
        return _infer_week_and_session(sessions)

    def fetch_semester_courses(self, anchor_date: str = '', force: bool = False) -> dict:
        if not force and self.cached_catalog:
            return self.cached_catalog
        self._ensure_login()
        dt = datetime.strptime(anchor_date, '%Y-%m-%d').date() if re.fullmatch(r'\d{4}-\d{2}-\d{2}', anchor_date or '') else datetime.now().date()
        monday = dt - timedelta(days=dt.weekday())
        # Scan 3 weeks window (-14d .. +6d) to catch odd/even week and recently concluded courses
        scan_dates = [(monday - timedelta(days=14) + timedelta(days=i)).strftime('%Y%m%d') for i in range(21)]

        course_meta: dict[str, dict] = {}
        with ThreadPoolExecutor(max_workers=7) as pool:
            for items in pool.map(self._query_day, scan_dates):
                for s in items:
                    if s['course_id']:
                        course_meta[s['course_name']] = s

        courses = []
        with ThreadPoolExecutor(max_workers=6) as pool:
            fut_map = {pool.submit(self._query_course_sessions, meta['course_id']): meta for meta in course_meta.values()}
            for fut in as_completed(fut_map):
                meta = fut_map[fut]
                sessions = fut.result()
                courses.append({
                    **meta,
                    'session_count': len(sessions),
                    'sessions': sessions,
                })

        courses.sort(key=lambda c: c['course_name'])
        catalog = {
            'fetched_at': datetime.now(timezone.utc).isoformat(),
            'student_id': self.student_id,
            'real_name': self.real_name,
            'course_count': len(courses),
            'courses': courses,
        }
        self.cached_catalog = catalog
        return catalog

    # --- Browser Push Receiver for classroom.msa.buaa.edu.cn streams ---

    def push_stream(self, payload: dict) -> dict:
        media_url = str(payload.get('media_url') or '').strip()
        if not media_url.startswith(('http://', 'https://')):
            raise ValueError('media_url 必须是有效的 HTTP(S) 视频地址')
        item = {
            'id': uuid.uuid4().hex[:12],
            'course_name': str(payload.get('course_name') or '未命名课程').strip(),
            'title': str(payload.get('title') or '').strip(),
            'date': str(payload.get('date') or datetime.now().strftime('%Y-%m-%d')).strip()[:10],
            'page_url': str(payload.get('page_url') or '').strip(),
            'media_url': media_url,
            'stream_role': str(payload.get('stream_role') or 'teacher').strip(),
            'duration_seconds': payload.get('duration_seconds'),
            'width': payload.get('width'),
            'height': payload.get('height'),
            'received_at': datetime.now(timezone.utc).isoformat(),
        }
        with self._lock:
            # Replace duplicate stream_role + page_url if already pushed
            self.pushed_streams = [
                x for x in self.pushed_streams
                if not (x.get('page_url') and x.get('page_url') == item['page_url'] and x.get('stream_role') == item['stream_role'])
            ]
            self.pushed_streams.insert(0, item)
            self._save_pushed_streams()
        return self._public_stream_view(item)

    def list_pushed_streams(self) -> list[dict]:
        with self._lock:
            return [self._public_stream_view(x) for x in self.pushed_streams]

    def get_pushed_stream(self, stream_id: str) -> dict | None:
        with self._lock:
            return next((x for x in self.pushed_streams if x.get('id') == stream_id), None)

    def remove_pushed_stream(self, stream_id: str) -> None:
        with self._lock:
            self.pushed_streams = [x for x in self.pushed_streams if x.get('id') != stream_id]
            self._save_pushed_streams()

    @staticmethod
    def _public_stream_view(item: dict) -> dict:
        raw_url = item.get('media_url') or ''
        parsed = urllib.parse.urlsplit(raw_url)
        host_preview = f'{parsed.scheme}://{parsed.netloc}{parsed.path}' if parsed.netloc else ''
        return {
            'id': item['id'],
            'course_name': item.get('course_name', ''),
            'title': item.get('title', ''),
            'date': item.get('date', ''),
            'page_url': item.get('page_url', ''),
            'stream_role': item.get('stream_role', 'teacher'),
            'duration_seconds': item.get('duration_seconds'),
            'width': item.get('width'),
            'height': item.get('height'),
            'received_at': item.get('received_at'),
            'has_live_url': bool(raw_url),
            'media_preview': host_preview,
        }


class BatchQueueManager:
    """Sequential queue so multiple selected courses download & analyze without VRAM contention."""

    def __init__(self):
        self._lock = threading.Lock()
        self.items: list[dict] = []
        self._worker_thread: threading.Thread | None = None
        self._runner_fn = None

    def configure_runner(self, runner_fn):
        self._runner_fn = runner_fn

    def enqueue(self, tasks: list[dict]) -> list[dict]:
        created = []
        with self._lock:
            for t in tasks:
                item = {
                    'id': uuid.uuid4().hex[:10],
                    'subject': t['subject'],
                    'week': int(t.get('week', 1)),
                    'session': int(t.get('session', 1)),
                    'title': t.get('title') or f'{t.get("date", "")} 课堂',
                    'date': t.get('date') or datetime.now().strftime('%Y-%m-%d'),
                    'source': t.get('source', ''),
                    'stream_id': t.get('stream_id', ''),
                    'mode': t.get('mode', 'download_and_analyze'),  # 'download_only' | 'download_and_analyze'
                    'output_dir': t.get('output_dir') or '',
                    'roi': t.get('roi') or [0, 0, 1920, 1080],
                    'status': 'queued',
                    'lesson_path': t.get('lesson_path') or '',
                    'message': '等待队列执行',
                    'created_at': datetime.now(timezone.utc).isoformat(),
                }
                self.items.append(item)
                created.append(dict(item))
            if self._worker_thread is None or not self._worker_thread.is_alive():
                self._worker_thread = threading.Thread(target=self._loop, daemon=True)
                self._worker_thread.start()
        return created

    def list_items(self) -> list[dict]:
        with self._lock:
            return [dict(x) for x in self.items[-30:]]

    def clear_finished(self) -> None:
        with self._lock:
            self.items = [x for x in self.items if x['status'] in {'queued', 'running'}]

    def _loop(self):
        while True:
            current = None
            with self._lock:
                for item in self.items:
                    if item['status'] == 'queued':
                        item['status'] = 'running'
                        item['message'] = '正在初始化并执行...'
                        current = item
                        break
            if current is None:
                return
            try:
                if not self._runner_fn:
                    raise RuntimeError('队列执行器未初始化')
                result = self._runner_fn(current)
                with self._lock:
                    current['status'] = 'completed'
                    current['lesson_path'] = result.get('lesson_path', current.get('lesson_path', ''))
                    current['message'] = result.get('message', '已完成')
            except Exception as err:
                with self._lock:
                    current['status'] = 'failed'
                    current['message'] = str(err)
