#!/usr/bin/env bash
# 本地開發起 daemon（fixture 政策）。正式部署用 systemd/egressd.service。
set -euo pipefail
cd "$(dirname "$0")/.."
SOCK="${EGRESSD_SOCK:-/tmp/egressd-dev.sock}"
POLICY="${EGRESSD_POLICY:-policy/buckets.example.yaml}"
exec .venv/bin/python -m egressd --socket "$SOCK" --policy "$POLICY" "$@"
