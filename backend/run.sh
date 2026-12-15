#!/usr/bin/env bash
# Backend চালানোর স্ক্রিপ্ট — repo-র যেকোনো জায়গা থেকে চালানো যাবে।
set -e
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
exec python3 backend/task.py
