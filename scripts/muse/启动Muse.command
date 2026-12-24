#!/bin/zsh -f
set -eu
cd "${0:a:h}"
if [[ ! -x .venv/bin/python ]]; then
    print -u2 "请从图像识别/muse 目录运行，需先安装本地 MLX 环境。"
    exit 1
fi

# 把推理环境限制在部署目录，离线加载本机权重。
export HOME="$PWD" XDG_CACHE_HOME="$PWD/.cache" HF_HOME="$PWD/.cache/hf"
export HF_HUB_OFFLINE=1 HF_HUB_DISABLE_TELEMETRY=1 TOKENIZERS_PARALLELISM=false
export TMPDIR="$PWD/tmp"
mkdir -p "$TMPDIR"
print "正在加载 Muse Glimmer 1.5 · 30B · MLX 4bit…"
exec .venv/bin/python -IB chat.py
