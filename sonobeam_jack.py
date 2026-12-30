#!/usr/bin/env python3
"""
sonobeam_jack.py - Client nativo libjack a 32-bit float (f32le) con callback C lock-free
Compatibile con PipeWire-JACK (Kubuntu/Linux) e JACK (NetBSD/FreeBSD/OpenBSD).
"""

import ctypes
import ctypes.util
import hashlib
import os
import shutil
import subprocess
import threading
import time
from typing import List, Optional, Tuple

_C_HELPER_SRC = r"""
#include <dlfcn.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

typedef uint32_t jack_nframes_t;
typedef struct _jack_client jack_client_t;
typedef struct _jack_port jack_port_t;
typedef int (*JackProcessCallback)(jack_nframes_t nframes, void *arg);

#define JACK_NO_START_SERVER 0x01
#define JACK_PORT_IS_INPUT   0x1
#define JACK_PORT_IS_OUTPUT  0x2
#define JACK_DEFAULT_AUDIO_TYPE "32 bit float mono audio"

typedef jack_client_t *(*fn_client_open)(const char *, int, int *, ...);
typedef int (*fn_client_close)(jack_client_t *);
typedef int (*fn_set_process_cb)(jack_client_t *, JackProcessCallback, void *);
typedef jack_port_t *(*fn_port_register)(jack_client_t *, const char *, const char *, unsigned long, unsigned long);
typedef void *(*fn_port_get_buffer)(jack_port_t *, jack_nframes_t);
typedef int (*fn_activate)(jack_client_t *);
typedef int (*fn_deactivate)(jack_client_t *);
typedef jack_nframes_t (*fn_get_sample_rate)(jack_client_t *);

typedef struct {
    void *dl_handle;
    fn_client_open p_open;
    fn_client_close p_close;
    fn_set_process_cb p_set_cb;
    fn_port_register p_reg;
    fn_port_get_buffer p_buf;
    fn_activate p_act;
    fn_deactivate p_deact;
    fn_get_sample_rate p_sr;

    jack_client_t *client;
    int n_in;
    int n_out;
    jack_port_t *in_ports[16];
    jack_port_t *out_ports[16];

    float *in_ring;
    size_t in_cap;
    volatile size_t in_w;
    volatile size_t in_r;

    float *out_ring;
    size_t out_cap;
    volatile size_t out_w;
    volatile size_t out_r;

    volatile int running;
} sb_jack_ctx_t;

static int rt_process_cb(jack_nframes_t nframes, void *arg) {
    sb_jack_ctx_t *ctx = (sb_jack_ctx_t *)arg;
    if (!ctx || !ctx->running || nframes == 0) return 0;

    if (ctx->n_in > 0 && ctx->in_ring) {
        size_t cap = ctx->in_cap;
        size_t w = ctx->in_w;
        size_t r = ctx->in_r;
        size_t used = (w >= r) ? (w - r) : (cap - r + w);
        size_t free_sp = (cap > used + 1) ? (cap - used - 1) : 0;
        size_t need = (size_t)nframes * (size_t)ctx->n_in;
        const float *ch_ptrs[16];
        for (int c = 0; c < ctx->n_in; c++) {
            ch_ptrs[c] = (const float *)ctx->p_buf(ctx->in_ports[c], nframes);
        }
        if (free_sp >= need) {
            for (jack_nframes_t i = 0; i < nframes; i++) {
                for (int c = 0; c < ctx->n_in; c++) {
                    ctx->in_ring[w] = ch_ptrs[c] ? ch_ptrs[c][i] : 0.0f;
                    w = (w + 1 == cap) ? 0 : (w + 1);
                }
            }
            ctx->in_w = w;
        }
    }

    if (ctx->n_out > 0 && ctx->out_ring) {
        size_t cap = ctx->out_cap;
        size_t w = ctx->out_w;
        size_t r = ctx->out_r;
        size_t avail = (w >= r) ? (w - r) : (cap - r + w);
        size_t need = (size_t)nframes * (size_t)ctx->n_out;
        float *ch_ptrs[16];
        for (int c = 0; c < ctx->n_out; c++) {
            ch_ptrs[c] = (float *)ctx->p_buf(ctx->out_ports[c], nframes);
        }
        if (avail >= need) {
            for (jack_nframes_t i = 0; i < nframes; i++) {
                for (int c = 0; c < ctx->n_out; c++) {
                    float v = ctx->out_ring[r];
                    r = (r + 1 == cap) ? 0 : (r + 1);
                    if (ch_ptrs[c]) ch_ptrs[c][i] = v;
                }
            }
            ctx->out_r = r;
        } else {
            for (int c = 0; c < ctx->n_out; c++) {
                if (ch_ptrs[c]) memset(ch_ptrs[c], 0, (size_t)nframes * sizeof(float));
            }
        }
    }
    return 0;
}

void *sb_jack_create(const char *lib_path, const char *client_name,
                     const char **in_names, int n_in,
                     const char **out_names, int n_out,
                     int *out_sr) {
    if (n_in < 0 || n_in > 16 || n_out < 0 || n_out > 16) return NULL;
    void *dl = dlopen(lib_path, RTLD_NOW | RTLD_LOCAL);
    if (!dl) return NULL;

    sb_jack_ctx_t *ctx = (sb_jack_ctx_t *)calloc(1, sizeof(sb_jack_ctx_t));
    if (!ctx) { dlclose(dl); return NULL; }
    ctx->dl_handle = dl;

    ctx->p_open  = (fn_client_open)dlsym(dl, "jack_client_open");
    ctx->p_close = (fn_client_close)dlsym(dl, "jack_client_close");
    ctx->p_set_cb= (fn_set_process_cb)dlsym(dl, "jack_set_process_callback");
    ctx->p_reg   = (fn_port_register)dlsym(dl, "jack_port_register");
    ctx->p_buf   = (fn_port_get_buffer)dlsym(dl, "jack_port_get_buffer");
    ctx->p_act   = (fn_activate)dlsym(dl, "jack_activate");
    ctx->p_deact = (fn_deactivate)dlsym(dl, "jack_deactivate");
    ctx->p_sr    = (fn_get_sample_rate)dlsym(dl, "jack_get_sample_rate");

    if (!ctx->p_open || !ctx->p_close || !ctx->p_set_cb || !ctx->p_reg || !ctx->p_buf || !ctx->p_act || !ctx->p_deact || !ctx->p_sr) {
        dlclose(dl); free(ctx); return NULL;
    }

    int status = 0;
    ctx->client = ctx->p_open(client_name, JACK_NO_START_SERVER, &status);
    if (!ctx->client) { dlclose(dl); free(ctx); return NULL; }

    int sr = (int)ctx->p_sr(ctx->client);
    if (out_sr) *out_sr = sr;

    ctx->n_in = n_in;
    ctx->n_out = n_out;
    if (n_in > 0) {
        ctx->in_cap = (size_t)(sr > 0 ? sr : 48000) * (size_t)n_in * 2;
        ctx->in_ring = (float *)calloc(ctx->in_cap, sizeof(float));
    }
    if (n_out > 0) {
        ctx->out_cap = (size_t)(sr > 0 ? sr : 48000) * (size_t)n_out * 2;
        ctx->out_ring = (float *)calloc(ctx->out_cap, sizeof(float));
    }

    for (int i = 0; i < n_in; i++) {
        ctx->in_ports[i] = ctx->p_reg(ctx->client, in_names[i], JACK_DEFAULT_AUDIO_TYPE, JACK_PORT_IS_INPUT, 0);
        if (!ctx->in_ports[i]) goto fail;
    }
    for (int i = 0; i < n_out; i++) {
        ctx->out_ports[i] = ctx->p_reg(ctx->client, out_names[i], JACK_DEFAULT_AUDIO_TYPE, JACK_PORT_IS_OUTPUT, 0);
        if (!ctx->out_ports[i]) goto fail;
    }

    ctx->running = 1;
    ctx->p_set_cb(ctx->client, rt_process_cb, ctx);
    if (ctx->p_act(ctx->client) != 0) goto fail;
    return ctx;

fail:
    ctx->running = 0;
    ctx->p_close(ctx->client);
    free(ctx->in_ring);
    free(ctx->out_ring);
    dlclose(dl);
    free(ctx);
    return NULL;
}

size_t sb_jack_read(void *ptr, float *dst, size_t max_floats) {
    sb_jack_ctx_t *ctx = (sb_jack_ctx_t *)ptr;
    if (!ctx || !ctx->running || !ctx->in_ring || max_floats == 0) return 0;
    size_t cap = ctx->in_cap;
    size_t w = ctx->in_w;
    size_t r = ctx->in_r;
    size_t avail = (w >= r) ? (w - r) : (cap - r + w);
    if (avail == 0) return 0;
    size_t to_read = (avail < max_floats) ? avail : max_floats;
    for (size_t i = 0; i < to_read; i++) {
        dst[i] = ctx->in_ring[r];
        r = (r + 1 == cap) ? 0 : (r + 1);
    }
    ctx->in_r = r;
    return to_read;
}

size_t sb_jack_write(void *ptr, const float *src, size_t count_floats) {
    sb_jack_ctx_t *ctx = (sb_jack_ctx_t *)ptr;
    if (!ctx || !ctx->running || !ctx->out_ring || count_floats == 0) return 0;
    size_t cap = ctx->out_cap;
    size_t w = ctx->out_w;
    size_t r = ctx->out_r;
    size_t used = (w >= r) ? (w - r) : (cap - r + w);
    size_t free_sp = (cap > used + 1) ? (cap - used - 1) : 0;
    size_t to_write = (free_sp < count_floats) ? free_sp : count_floats;
    for (size_t i = 0; i < to_write; i++) {
        ctx->out_ring[w] = src[i];
        w = (w + 1 == cap) ? 0 : (w + 1);
    }
    ctx->out_w = w;
    return to_write;
}

void sb_jack_destroy(void *ptr) {
    sb_jack_ctx_t *ctx = (sb_jack_ctx_t *)ptr;
    if (!ctx) return;
    ctx->running = 0;
    if (ctx->client) {
        ctx->p_deact(ctx->client);
        ctx->p_close(ctx->client);
        ctx->client = NULL;
    }
    free(ctx->in_ring);
    free(ctx->out_ring);
    if (ctx->dl_handle) dlclose(ctx->dl_handle);
    free(ctx);
}
"""
_HELPER_LIB: Optional[ctypes.CDLL] = None
_HELPER_LOCK = threading.Lock()


def _find_libjack_path() -> Optional[str]:
    candidates = [
        "/usr/lib/x86_64-linux-gnu/pipewire-0.3/jack/libjack.so.0",
        "/usr/lib/aarch64-linux-gnu/pipewire-0.3/jack/libjack.so.0",
        "/usr/lib64/pipewire-0.3/jack/libjack.so.0",
        "/usr/lib/pipewire-0.3/jack/libjack.so.0",
        "libjack.so.0",
        "libjack.so",
        "/usr/pkg/lib/libjack.so.0",
        "/usr/local/lib/libjack.so.0",
    ]
    found = ctypes.util.find_library("jack")
    if found and found not in candidates:
        candidates.append(found)
    for path in candidates:
        try:
            lib = ctypes.CDLL(path)
            del lib
            return path
        except OSError:
            continue
    return None


def _get_c_helper() -> Optional[ctypes.CDLL]:
    global _HELPER_LIB
    if _HELPER_LIB is not None:
        return _HELPER_LIB
    with _HELPER_LOCK:
        if _HELPER_LIB is not None:
            return _HELPER_LIB
        cc = shutil.which("cc") or shutil.which("gcc") or shutil.which("clang")
        if not cc:
            return None
        cfg_dir = os.path.expanduser("~/.config/sonobeam")
        os.makedirs(cfg_dir, mode=0o700, exist_ok=True)
        digest = hashlib.sha256(_C_HELPER_SRC.encode("utf-8")).hexdigest()[:12]
        so_path = os.path.join(cfg_dir, f"libsonobeam_jack_{digest}.so")
        if not os.path.exists(so_path):
            c_path = os.path.join(cfg_dir, f"libsonobeam_jack_{digest}.c")
            tmp_so = f"{so_path}.tmp.{os.getpid()}"
            try:
                with open(c_path, "w", encoding="utf-8") as fp:
                    fp.write(_C_HELPER_SRC)
                cmd = [cc, "-O2", "-shared", "-fPIC", c_path, "-o", tmp_so, "-ldl"]
                res = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10.0, check=False)
                if res.returncode != 0:
                    cmd_no_dl = [cc, "-O2", "-shared", "-fPIC", c_path, "-o", tmp_so]
                    res = subprocess.run(cmd_no_dl, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10.0, check=False)
                if res.returncode == 0 and os.path.exists(tmp_so):
                    os.replace(tmp_so, so_path)
            except (OSError, subprocess.SubprocessError):
                pass
            finally:
                for p_rem in (c_path, tmp_so):
                    if os.path.lexists(p_rem):
                        try:
                            os.remove(p_rem)
                        except OSError:
                            pass
        if not os.path.exists(so_path):
            return None
        try:
            lib = ctypes.CDLL(so_path)
            lib.sb_jack_create.argtypes = [
                ctypes.c_char_p, ctypes.c_char_p,
                ctypes.POINTER(ctypes.c_char_p), ctypes.c_int,
                ctypes.POINTER(ctypes.c_char_p), ctypes.c_int,
                ctypes.POINTER(ctypes.c_int),
            ]
            lib.sb_jack_create.restype = ctypes.c_void_p
            lib.sb_jack_read.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_float), ctypes.c_size_t]
            lib.sb_jack_read.restype = ctypes.c_size_t
            lib.sb_jack_write.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_float), ctypes.c_size_t]
            lib.sb_jack_write.restype = ctypes.c_size_t
            lib.sb_jack_destroy.argtypes = [ctypes.c_void_p]
            lib.sb_jack_destroy.restype = None
            _HELPER_LIB = lib
            return lib
        except OSError:
            return None


def is_native_libjack_available() -> bool:
    return (_find_libjack_path() is not None) and (_get_c_helper() is not None)


def _open_c_ctx(client_name: str, in_names: List[str], out_names: List[str]) -> Tuple[ctypes.CDLL, int, int]:
    lib_path = _find_libjack_path()
    helper = _get_c_helper()
    if not lib_path or helper is None:
        raise RuntimeError("Helper C libjack o compilatore C non disponibile.")
    n_in = len(in_names)
    n_out = len(out_names)
    in_arr = (ctypes.c_char_p * max(1, n_in))(*[s.encode("utf-8") for s in in_names]) if n_in else (ctypes.c_char_p * 1)(None)
    out_arr = (ctypes.c_char_p * max(1, n_out))(*[s.encode("utf-8") for s in out_names]) if n_out else (ctypes.c_char_p * 1)(None)
    sr_out = ctypes.c_int(48000)
    ctx = helper.sb_jack_create(
        lib_path.encode("utf-8"),
        client_name.encode("utf-8"),
        in_arr,
        n_in,
        out_arr,
        n_out,
        ctypes.byref(sr_out),
    )
    if not ctx:
        raise RuntimeError(f"Impossibile aprire client JACK '{client_name}'.")
    return helper, int(ctx), int(sr_out.value)


class JackCaptureFeeder:
    """Client JACK nativo a 32-bit float con callback C lock-free."""

    def __init__(self, client_name: str, channels: int, target_stdin) -> None:
        self.client_name = client_name
        self.channels = max(1, min(2, int(channels)))
        self.target_stdin = target_stdin
        self._closed = False
        self._lock = threading.Lock()
        in_ports = [f"input_{i}" for i in range(1, self.channels + 1)]
        self._helper, self._ctx, self.sample_rate = _open_c_ctx(self.client_name, in_ports, [])
        self._pump_thread = threading.Thread(target=self._pump_loop, daemon=True)
        self._pump_thread.start()

    def _pump_loop(self) -> None:
        max_floats = 4096
        buf = (ctypes.c_float * max_floats)()
        while not self._closed and self._ctx and self.target_stdin is not None:
            got = int(self._helper.sb_jack_read(ctypes.c_void_p(self._ctx), buf, max_floats))
            if got > 0:
                try:
                    os.write(self.target_stdin.fileno(), ctypes.string_at(buf, got * 4))
                except (OSError, ValueError):
                    self._closed = True
                    break
            else:
                time.sleep(0.004)

    def close(self) -> None:
        with self._lock:
            if self._closed and not self._ctx:
                return
            self._closed = True
            ctx = self._ctx
            self._ctx = 0
        if self._pump_thread.is_alive() and threading.current_thread() is not self._pump_thread:
            self._pump_thread.join(timeout=0.5)
        if ctx:
            self._helper.sb_jack_destroy(ctypes.c_void_p(ctx))
        if self.target_stdin is not None:
            try:
                self.target_stdin.close()
            except (OSError, ValueError):
                pass


class JackDuplexBridge:
    """Ponte nativo JACK 32-bit float con callback C lock-free per EQ e VoiceBus."""

    def __init__(
        self,
        client_name: str,
        in_groups: List[Tuple[str, int]],
        out_groups: List[Tuple[str, int]],
        ffmpeg_proc: subprocess.Popen,
    ) -> None:
        self.client_name = client_name
        self.proc = ffmpeg_proc
        self._closed = False
        self._lock = threading.Lock()

        in_names: List[str] = []
        for prefix, ch_cnt in in_groups:
            for idx in range(1, ch_cnt + 1):
                in_names.append(f"{prefix}:input_{idx}" if prefix else f"input_{idx}")

        out_names: List[str] = []
        for prefix, ch_cnt in out_groups:
            for idx in range(1, ch_cnt + 1):
                out_names.append(f"{prefix}:output_{idx}" if prefix else f"output_{idx}")

        self._helper, self._ctx, self.sample_rate = _open_c_ctx(self.client_name, in_names, out_names)
        self._in_thread = threading.Thread(target=self._in_loop, daemon=True)
        self._out_thread = threading.Thread(target=self._out_loop, daemon=True)
        self._in_thread.start()
        self._out_thread.start()

    def _in_loop(self) -> None:
        max_floats = 4096
        buf = (ctypes.c_float * max_floats)()
        while not self._closed and self._ctx and self.proc.stdin is not None:
            got = int(self._helper.sb_jack_read(ctypes.c_void_p(self._ctx), buf, max_floats))
            if got > 0:
                try:
                    os.write(self.proc.stdin.fileno(), ctypes.string_at(buf, got * 4))
                except (OSError, ValueError):
                    break
            else:
                time.sleep(0.004)

    def _out_loop(self) -> None:
        pending = bytearray()
        while not self._closed and self._ctx and self.proc.stdout is not None:
            try:
                chunk = os.read(self.proc.stdout.fileno(), 16384)
                if not chunk:
                    break
                pending.extend(chunk)
                n_floats = len(pending) // 4
                if n_floats > 0:
                    raw_slice = bytes(pending[: n_floats * 4])
                    arr = (ctypes.c_float * n_floats).from_buffer_copy(raw_slice)
                    written = int(self._helper.sb_jack_write(ctypes.c_void_p(self._ctx), arr, n_floats))
                    if written > 0:
                        del pending[: written * 4]
            except (BlockingIOError, OSError, ValueError):
                time.sleep(0.004)

    def close(self) -> None:
        with self._lock:
            if self._closed and not self._ctx:
                return
            self._closed = True
            ctx = self._ctx
            self._ctx = 0
        for th in (self._in_thread, self._out_thread):
            if th.is_alive() and threading.current_thread() is not th:
                th.join(timeout=0.5)
        if ctx:
            self._helper.sb_jack_destroy(ctypes.c_void_p(ctx))
        if self.proc.stdin is not None:
            try:
                self.proc.stdin.close()
            except (OSError, ValueError):
                pass
