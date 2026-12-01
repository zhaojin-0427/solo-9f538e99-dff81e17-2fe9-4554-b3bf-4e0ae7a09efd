#!/usr/bin/env bash
# 核查功能交付自测编排（在仓库根目录运行：bash scripts/run_verification_demo.sh）
#
# 流程：
#   1. 全量 pytest（含旧分同秒多对调枚举、新分重启持久化、旧卷迁移）
#   2. 用与 Dockerfile 相同的 CMD / 环境约定启动 uvicorn，SQLite 卷放在临时目录
#   3. scripts/verification_check.py all：待阅 / 旧分同秒 3 对调 4 位置 / 新分唯一
#   4. scripts/smoke_test.py：原有 32 项端到端回归
#   5. 杀掉进程并用同一个 SQLite 文件重启（模拟容器/进程重启）
#   6. recheck 新分结论 + legacy 旧分歧义枚举在重启后仍然成立
#
# 环境变量：PORT（默认 8000）、DEMO_DIR（默认 /tmp/exam-verification-demo）、
#          TAG（默认 demo）、PYTHON（指定解释器，默认优先 .venv/bin/python）。
set -u

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

PORT="${PORT:-8000}"
BASE="http://127.0.0.1:${PORT}"
DEMO_DIR="${DEMO_DIR:-/tmp/exam-verification-demo}"
DB="${DEMO_DIR}/exam.db"
STATE="${DEMO_DIR}/new-state.json"
TAG="${TAG:-demo}"
LOG="${DEMO_DIR}/uvicorn.log"

if [ -z "${PYTHON:-}" ]; then
  if [ -x ".venv/bin/python" ]; then PYTHON=".venv/bin/python"; else PYTHON="python3"; fi
fi
echo "使用解释器: $PYTHON"
"$PYTHON" -c "import fastapi, httpx, pytest" 2>/dev/null || {
  echo "缺少依赖，请先: $PYTHON -m pip install -r requirements.txt -r requirements-dev.txt"
  exit 2
}

mkdir -p "$DEMO_DIR"
rm -f "$DB" "$DB-wal" "$DB-shm" "$STATE" "$LOG"

SRV_PID=""
cleanup() {
  if [ -n "$SRV_PID" ] && kill -0 "$SRV_PID" 2>/dev/null; then
    kill -TERM "$SRV_PID" 2>/dev/null || true
  fi
}
trap cleanup EXIT

wait_health() {
  curl -sS --retry 40 --retry-connrefused --retry-delay 1 "$BASE/health" >/dev/null 2>&1
}

start_server() {
  EXAM_DB_PATH="$DB" "$PYTHON" -m uvicorn app.main:app --host 127.0.0.1 --port "$PORT" \
    >"$LOG" 2>&1 &
  SRV_PID=$!
  if ! wait_health; then
    echo "服务未就绪，最近日志："
    tail -40 "$LOG"
    return 1
  fi
  echo "服务已启动 (pid=$SRV_PID, $BASE, DB=$DB)"
}

stop_server() {
  [ -n "$SRV_PID" ] && kill -TERM "$SRV_PID" 2>/dev/null || true
  wait "$SRV_PID" 2>/dev/null || true
  SRV_PID=""
  # 等端口释放
  for _ in $(seq 1 30); do
    curl -sS --max-time 1 "$BASE/health" >/dev/null 2>&1 || return 0
  done
}

echo "============================================================"
echo "== 1/6 全量 pytest =="
echo "============================================================"
"$PYTHON" -m pytest tests/ -q || exit 1

echo "============================================================"
echo "== 2/6 启动服务（等价 Dockerfile CMD，EXAM_DB_PATH=$DB）=="
echo "============================================================"
start_server || exit 1

echo "============================================================"
echo "== 3/6 核查接口端到端自测（待阅/旧分同秒枚举/新分唯一）=="
echo "============================================================"
"$PYTHON" scripts/verification_check.py all --db "$DB" --base "$BASE" \
  --tag "$TAG" --state "$STATE" || exit 1

echo "============================================================"
echo "== 4/6 原有冒烟脚本回归（32 项）=="
echo "============================================================"
"$PYTHON" scripts/smoke_test.py "$BASE" || exit 1

echo "============================================================"
echo "== 5/6 重启服务，复用同一 SQLite 卷 =="
echo "============================================================"
stop_server
start_server || exit 1

echo "============================================================"
echo "== 6/6 重启后复检：新分唯一归属 + 旧分多位置枚举 =="
echo "============================================================"
"$PYTHON" scripts/verification_check.py recheck --state "$STATE" --base "$BASE" || exit 1
"$PYTHON" scripts/verification_check.py legacy --db "$DB" --tag "$TAG" --base "$BASE" || exit 1

echo
echo "全部自测通过：pytest + 核查 E2E + 冒烟回归 + 重启复检。"
echo "演示文档: $BASE/docs  （核查接口: GET $BASE/verification?page_no=<扫描页号>）"
