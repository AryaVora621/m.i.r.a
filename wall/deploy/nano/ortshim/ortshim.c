/* libonnxruntime.so stand-in for the sherpa-onnx wheel on Jetson (mira speech server on nano).
 *
 * Why: the sherpa-onnx 1.12.40 wheel bundles a CPU-only onnxruntime 1.24.4 and imports exactly one symbol from it,
 * OrtGetApiBase@VERS_1.24.4. The Jetson AI Lab onnxruntime-gpu wheel (jp6/cu126) ships the same C API (ORT_API_VERSION 24)
 * with the CUDA provider, but tags its symbols VERS_1.24.0, so the dynamic linker refuses a plain swap. This library
 * exports OrtGetApiBase under the version sherpa asks for and hands every call to the GPU build, so provider "cuda"
 * works with no rebuild of sherpa-onnx. Everything else (sessions, providers) comes from the real library.
 *
 * The GPU library is opened by its real path (ORT finds libonnxruntime_providers_cuda.so next to itself): the path is
 * MIRA_ORT_GPU_LIB when set, else "libonnxruntime-gpu.so" beside this file (a symlink made by the installer).
 */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <limits.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

typedef const void *(*get_api_base_fn)(void);
static get_api_base_fn real_get_api_base;

const void *OrtGetApiBase(void);

__attribute__((constructor)) static void ortshim_init(void) {
    char guess[PATH_MAX], resolved[PATH_MAX];
    const char *target = getenv("MIRA_ORT_GPU_LIB");
    if (target == NULL || target[0] == '\0') {
        Dl_info info;
        if (dladdr((void *)&OrtGetApiBase, &info) == 0 || info.dli_fname == NULL) {
            fprintf(stderr, "ortshim: cannot find my own path\n");
            abort();
        }
        snprintf(guess, sizeof guess, "%s", info.dli_fname);
        char *slash = strrchr(guess, '/');
        if (slash != NULL) {
            slash[1] = '\0';
        } else {
            guess[0] = '\0';
        }
        strncat(guess, "libonnxruntime-gpu.so", sizeof guess - strlen(guess) - 1);
        target = guess;
    }
    if (realpath(target, resolved) == NULL) {
        fprintf(stderr, "ortshim: GPU onnxruntime not found at %s\n", target);
        abort();
    }
    void *handle = dlopen(resolved, RTLD_NOW | RTLD_LOCAL);
    if (handle == NULL) {
        fprintf(stderr, "ortshim: cannot load %s: %s\n", resolved, dlerror());
        abort();
    }
    real_get_api_base = (get_api_base_fn)dlsym(handle, "OrtGetApiBase");
    if (real_get_api_base == NULL) {
        fprintf(stderr, "ortshim: %s has no OrtGetApiBase\n", resolved);
        abort();
    }
}

const void *OrtGetApiBase(void) { return real_get_api_base(); }
