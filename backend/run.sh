#!/usr/bin/env bash
# Backend চালানোর স্ক্রিপ্ট — repo-র যেকোনো জায়গা থেকে চালানো যাবে।
set -e
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
HOST="${HOST:-0.0.0.0}"
PORT="${PORT:-8000}"
echo "ওয়েবসাইট চলছে: http://$HOST:$PORT  (এই ডিভাইসে http://127.0.0.1:$PORT)"
exec python3 -m uvicorn task:app --app-dir backend --host "$HOST" --port "$PORT"
