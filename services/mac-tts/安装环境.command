#!/bin/bash
# 在独立项目环境中安装语音推理及服务依赖。
set -eu
cd "$(dirname "$0")"
source env.sh
mkdir -p "$TMPDIR"
uv venv --allow-existing --python /opt/homebrew/opt/python@3.11/bin/python3.11 "$TTS_DIR/.venv"
uv pip install --python "$TTS_DIR/.venv/bin/python" -r requirements.lock
