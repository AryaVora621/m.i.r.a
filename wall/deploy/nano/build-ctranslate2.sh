#!/bin/sh
# Build CTranslate2 with CUDA for nano (Jetson Orin NX, JetPack 6.2, CUDA 12.6, cuDNN 9, sm_87) and its Python wheel.
# Why: no prebuilt wheel fits. PyPI's aarch64 wheel is CPU only, and the Jetson AI Lab wheels (jp6/cu128, cu129) leave
# out libctranslate2.so and target a newer CUDA than JetPack 6.2's apt repo has.
# Run as a sudo user (claude), never as mira. Needs: cuda-nvcc-12-6 cuda-cudart-dev-12-6 libcublas-dev-12-6
# libcurand-dev-12-6 libcudnn9-dev-cuda-12 cmake (see README.md). Takes about 5 minutes with 3 jobs; peak memory was
# small (MemAvailable never under 10 GB), but keep the jobs at 3 so the wall and Hermes stay responsive.
# Output: /opt/mira-ct2 (the C++ library) and OUT/ctranslate2-4.5.0-*.whl (RUNPATH /opt/mira-ct2/lib), the only file
# copied out of the private work folder; install it into the speech venv from there (README.md).
# The work folder is private to the builder: `sudo make install` runs what is in it, so a folder another user could have
# made or written (a fixed name under /tmp) is refused.
set -eu
WORK="${WORK:-$HOME/.cache/mira-ct2-build}"
OUT="${OUT:-$WORK/out}"
TAG="${CT2_TAG:-v4.5.0}"          # commit 383d063daf0bf338a22b491864cb2018eb8efd15 on 2026-12-14
PREFIX="${CT2_PREFIX:-/opt/mira-ct2}"
JOBS="${JOBS:-3}"
mkdir -p -m 0700 "$WORK"
if [ "$(stat -c %u "$WORK")" != "$(id -u)" ] || [ -n "$(find "$WORK" -maxdepth 0 -perm /022)" ]; then
    echo "refusing $WORK: not owned by $(id -un) or writable by others" >&2
    exit 2
fi
cd "$WORK"
[ -d ct2-src ] || git clone -q --depth 1 --branch "$TAG" --recurse-submodules --shallow-submodules \
    https://github.com/OpenNMT/CTranslate2.git ct2-src
cd ct2-src
echo "CTranslate2 $(git rev-parse HEAD)"
mkdir -p build
cd build
cmake .. -DCMAKE_BUILD_TYPE=Release -DCMAKE_INSTALL_PREFIX="$PREFIX" -DWITH_CUDA=ON -DWITH_CUDNN=ON \
    -DCUDA_TOOLKIT_ROOT_DIR=/usr/local/cuda -DCUDA_ARCH_LIST=8.7 -DWITH_MKL=OFF -DWITH_RUY=ON -DOPENMP_RUNTIME=COMP \
    -DBUILD_CLI=OFF -DCUDA_DYNAMIC_LOADING=OFF
nice -n 10 make -j"$JOBS"
sudo make install
cd ../python
[ -x "$WORK/ct2-buildvenv/bin/python" ] || /usr/bin/python3.10 -m venv "$WORK/ct2-buildvenv"
"$WORK/ct2-buildvenv/bin/pip" install -q "pybind11==2.11.1" setuptools wheel
rm -rf dist build
CTRANSLATE2_ROOT="$PREFIX" LDFLAGS="-Wl,-rpath,$PREFIX/lib" "$WORK/ct2-buildvenv/bin/python" setup.py -q bdist_wheel
mkdir -p "$OUT"
for whl in dist/*.whl; do install -m 0644 "$whl" "$OUT/"; done
ls -l "$OUT"
