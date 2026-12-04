# 所有模型、缓存、临时文件和音色均定位至项目数据目录。
export TTS_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../../语音合成" && pwd)"
export XDG_CACHE_HOME="$TTS_DIR/runtime/cache" HF_HOME="$TTS_DIR/runtime/hf" TMPDIR="$TTS_DIR/runtime/tmp" MPLCONFIGDIR="$TTS_DIR/runtime/mpl"
export NUMBA_CACHE_DIR="$TTS_DIR/runtime/numba" UV_CACHE_DIR="$TTS_DIR/runtime/uv" TORCH_HOME="$TTS_DIR/runtime/torch" PYTHONDONTWRITEBYTECODE=1
export PYTHONPATH="$TTS_DIR/engine" HF_HUB_OFFLINE=1 PYTORCH_ENABLE_MPS_FALLBACK=1
export PYTHONUNBUFFERED=1
