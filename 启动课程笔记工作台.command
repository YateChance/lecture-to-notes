#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

PORT="${LECTURE_WEB_PORT:-18765}"
URL="http://127.0.0.1:${PORT}"

if curl --noproxy '*' -fsS --max-time 2 "${URL}/api/ping" >/dev/null 2>&1; then
  open "${URL}"
  echo "课程笔记可视化工作台已在运行，已打开 ${URL}"
  exit 0
fi

# 清理占用端口的旧失效进程
OLD_PIDS="$(lsof -iTCP:${PORT} -sTCP:LISTEN -t 2>/dev/null || true)"
if [[ -n "${OLD_PIDS}" ]]; then
  kill ${OLD_PIDS} 2>/dev/null || true
  sleep 0.5
fi

# 优先使用已配置好的项目虚拟环境 Python，找不到则回退到系统 python3
RUNTIME_PY="${LECTURE_AGENT_PYTHON:-$HOME/.local/share/codex-course-tools/venv/bin/python}"
if [[ ! -x "${RUNTIME_PY}" ]]; then
  if [[ -x "$PWD/.venv/bin/python" ]]; then
    RUNTIME_PY="$PWD/.venv/bin/python"
  else
    RUNTIME_PY="$(command -v python3)"
  fi
fi

nohup "${RUNTIME_PY}" ./web/server.py --host 127.0.0.1 --port "${PORT}" >>./web_server.log 2>&1 </dev/null &
PID=$!

for _ in {1..15}; do
  if curl --noproxy '*' -fsS --max-time 1 "${URL}/api/ping" >/dev/null 2>&1; then
    break
  fi
  sleep 0.25
done

open "${URL}"
echo "已在后台启动 Lecture-to-Notes 可视化工作台（PID=${PID}，Python=${RUNTIME_PY}）"
echo "访问地址：${URL}"
