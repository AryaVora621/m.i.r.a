#!/bin/sh
# The speech server's venv on nano (user mira): Python 3.10 because the Jetson GPU wheels are cp310.
#   sh install-speech.sh CT2_WHEEL ORT_GPU_WHEEL
# CT2_WHEEL is the CUDA CTranslate2 wheel from build-ctranslate2.sh. ORT_GPU_WHEEL is onnxruntime_gpu-1.24.0 cp310 from
# https://pypi.jetson-ai-lab.io/jp6/cu126 (sha256 below, checked here). What it does and why:
#  1. venv with the pinned packages (sherpa-onnx 1.12.40 like the listener; faster-whisper for Whisper).
#  2. CTranslate2 with CUDA replaces the CPU-only PyPI wheel that faster-whisper pulls in.
#  3. onnxruntime-gpu replaces the CPU onnxruntime (same Python package, never both).
#  4. sherpa-onnx's bundled CPU libonnxruntime.so is kept as libonnxruntime.so.cpu-1.24.4 and replaced by ortshim
#     (ortshim/ortshim.c), which forwards to the GPU build so Kokoro can use provider "cuda". Undo: move the .cpu file
#     back over libonnxruntime.so.
# Re-running is safe. It never touches the listener's venv.
set -eu
CT2_WHEEL="$1"
ORT_WHEEL="$2"
ORT_SHA=d980b934b9a29c1a9d6f39751edd7662b69fadd75556a10ff363773a58ce0950
ROOT="${MIRA_SPEECH_ROOT:-$HOME/mira-speech}"
HERE="$(cd "$(dirname "$0")" && pwd)"
[ "$(id -un)" = mira ] || { echo "run as mira" >&2; exit 2; }
echo "$ORT_SHA  $ORT_WHEEL" | sha256sum -c -
mkdir -p "$ROOT/models"
[ -x "$ROOT/venv/bin/python" ] || /usr/bin/python3.10 -m venv "$ROOT/venv"
PIP="$ROOT/venv/bin/pip"
"$PIP" install -q --upgrade pip
"$PIP" install -q "sherpa-onnx==1.12.40" numpy "faster-whisper==1.2.1"
"$PIP" install -q --force-reinstall --no-deps "$CT2_WHEEL"
# faster-whisper depends on the CPU onnxruntime, so every run above brings it back; it shares the onnxruntime package
# folder with onnxruntime-gpu, so removing it breaks the GPU one too: remove, then force the GPU wheel back in.
"$PIP" uninstall -q -y onnxruntime 2>/dev/null || true
"$PIP" install -q --force-reinstall --no-deps "$ORT_WHEEL"
SITE="$("$ROOT/venv/bin/python" -c 'import sysconfig; print(sysconfig.get_paths()["purelib"])')"
LIB="$SITE/sherpa_onnx/lib"
[ -e "$LIB/libonnxruntime.so.cpu-1.24.4" ] || cp -p "$LIB/libonnxruntime.so" "$LIB/libonnxruntime.so.cpu-1.24.4"
gcc -O2 -Wall -Wextra -shared -fPIC -Wl,--version-script="$HERE/ortshim/ortshim.map" -Wl,-soname,libonnxruntime.so \
    -o "$LIB/libonnxruntime.so.shim" "$HERE/ortshim/ortshim.c" -ldl
mv -f "$LIB/libonnxruntime.so.shim" "$LIB/libonnxruntime.so"
ln -sfn ../../onnxruntime/capi/libonnxruntime.so.1.24.0 "$LIB/libonnxruntime-gpu.so"
"$ROOT/venv/bin/python" -I -c '
import ctranslate2, onnxruntime, sherpa_onnx, faster_whisper
assert ctranslate2.get_cuda_device_count() > 0, "CTranslate2 sees no GPU"
assert "CUDAExecutionProvider" in onnxruntime.get_available_providers(), "onnxruntime has no CUDA provider"
print("ok: ctranslate2", ctranslate2.__version__, "onnxruntime", onnxruntime.__version__, "sherpa-onnx", sherpa_onnx.__version__)
'
