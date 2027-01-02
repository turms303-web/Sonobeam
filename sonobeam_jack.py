#!/usr/bin/env python3
"""
sonobeam_jack.py - Client nativo libjack a 32-bit float (f32le) con callback C lock-free
Compatibile con PipeWire-JACK (Kubuntu/Linux) e JACK (NetBSD/FreeBSD/OpenBSD).
"""

import ctypes
import ctypes.util
import hashlib
import os
import select
import shutil
import subprocess
import threading
import time
from typing import List, Optional, Tuple

_C_HELPER_SRC = r"""
#include <dlfcn.h>
#include <fcntl.h>
#include <math.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <unistd.h>

#define SB_MAX_BANDS 32
#define SB_NUM_BANKS 6
#define SB_NUM_MICS  4

typedef struct {
    int enabled;
    double b0, b1, b2, a1, a2;
} sb_biquad_coeffs_t;

typedef struct {
    double z1, z2;
} sb_biquad_state_t;

typedef struct {
    int bypass;
    int mode; /* 0 = stereo, 1 = dual_mono, 2 = mid_side */
    double preamp_lin;
    double out_gain_lin;
    int limiter_enable;
    sb_biquad_coeffs_t ch0[SB_MAX_BANDS]; /* Stereo / Left / Mid */
    sb_biquad_coeffs_t ch1[SB_MAX_BANDS]; /* Right / Side */
} sb_eq_bank_params_t;

typedef struct {
    sb_eq_bank_params_t buffers[2];
    volatile int active_idx;
    sb_biquad_state_t st0[SB_MAX_BANDS];
    sb_biquad_state_t st1[SB_MAX_BANDS];
} sb_eq_bank_t;

typedef struct {
    int mic_active[SB_NUM_MICS];
    int mic_off_air[SB_NUM_MICS];
    int mic_is_minus[SB_NUM_MICS];
    float mic_gain_lin[SB_NUM_MICS];
    int global_off_air;
    int duck_enable;
    float duck_thresh_lin;
    float duck_range_lin;
    float duck_att_coeff;
    float duck_rel_coeff;
    int monitor_enable;
    int monitor_exclude_voice;
    int monitor_post_master;
} sb_voice_ctrl_t;

typedef uint32_t jack_nframes_t;
typedef struct _jack_client jack_client_t;
typedef struct _jack_port jack_port_t;
typedef int (*JackProcessCallback)(jack_nframes_t nframes, void *arg);

#define JACK_NO_START_SERVER  0x01
#define JACK_PORT_IS_INPUT    0x1
#define JACK_PORT_IS_OUTPUT   0x2
#define JACK_PORT_IS_PHYSICAL 0x4
#define JACK_DEFAULT_AUDIO_TYPE "32 bit float mono audio"

#include <pthread.h>
#include <time.h>

typedef jack_client_t *(*fn_client_open)(const char *, int, int *, ...);
typedef int (*fn_client_close)(jack_client_t *);
typedef int (*fn_set_process_cb)(jack_client_t *, JackProcessCallback, void *);
typedef jack_port_t *(*fn_port_register)(jack_client_t *, const char *, const char *, unsigned long, unsigned long);
typedef void *(*fn_port_get_buffer)(jack_port_t *, jack_nframes_t);
typedef int (*fn_activate)(jack_client_t *);
typedef int (*fn_deactivate)(jack_client_t *);
typedef jack_nframes_t (*fn_get_sample_rate)(jack_client_t *);
typedef const char **(*fn_get_ports)(jack_client_t *, const char *, const char *, unsigned long);
typedef jack_port_t *(*fn_port_by_name)(jack_client_t *, const char *);
typedef int (*fn_port_flags)(const jack_port_t *);
typedef const char **(*fn_port_get_all_connections)(const jack_client_t *, const jack_port_t *);
typedef void (*fn_free)(void *);
typedef uint32_t jack_port_id_t;
typedef void (*JackPortRegistrationCallback)(jack_port_id_t port, int reg, void *arg);
typedef void (*JackPortConnectCallback)(jack_port_id_t a, jack_port_id_t b, int connect, void *arg);
typedef void (*JackShutdownCallback)(void *arg);

typedef int (*fn_connect)(jack_client_t *, const char *, const char *);
typedef int (*fn_disconnect)(jack_client_t *, const char *, const char *);
typedef int (*fn_set_port_reg_cb)(jack_client_t *, JackPortRegistrationCallback, void *);
typedef int (*fn_set_port_conn_cb)(jack_client_t *, JackPortConnectCallback, void *);
typedef void (*fn_on_shutdown)(jack_client_t *, JackShutdownCallback, void *);
typedef struct sb_jack_ctx {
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

    pthread_mutex_t wake_mtx;
    pthread_cond_t wake_cond;

    volatile float out_gain;
    volatile int running;
    volatile int server_gone;
    struct sb_jack_ctx *next;
} sb_jack_ctx_t;

static void on_ctx_shutdown(void *arg) {
    sb_jack_ctx_t *ctx = (sb_jack_ctx_t *)arg;
    if (!ctx) return;
    ctx->server_gone = 1;
    ctx->running = 0;
    pthread_mutex_lock(&ctx->wake_mtx);
    pthread_cond_broadcast(&ctx->wake_cond);
    pthread_mutex_unlock(&ctx->wake_mtx);
}

static pthread_mutex_t g_ctx_list_mtx = PTHREAD_MUTEX_INITIALIZER;
static sb_jack_ctx_t *g_ctx_list = NULL;
static int g_atexit_registered = 0;

static void sb_close_probe_internal(void);

static void sb_cleanup_all_atexit(void) {
    pthread_mutex_lock(&g_ctx_list_mtx);
    sb_jack_ctx_t *cur = g_ctx_list;
    while (cur) {
        cur->running = 0;
        if (cur->client) {
            cur->p_deact(cur->client);
            cur->p_close(cur->client);
            cur->client = NULL;
        }
        cur = cur->next;
    }
    pthread_mutex_unlock(&g_ctx_list_mtx);
    sb_close_probe_internal();
}

static int rt_process_cb(jack_nframes_t nframes, void *arg) {
    sb_jack_ctx_t *ctx = (sb_jack_ctx_t *)arg;
    if (!ctx || !__atomic_load_n(&ctx->running, __ATOMIC_ACQUIRE) || nframes == 0) return 0;

    if (ctx->n_in > 0 && ctx->in_ring) {
        size_t cap = ctx->in_cap;
        size_t w = __atomic_load_n(&ctx->in_w, __ATOMIC_RELAXED);
        size_t r = __atomic_load_n(&ctx->in_r, __ATOMIC_ACQUIRE);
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
            __atomic_store_n(&ctx->in_w, w, __ATOMIC_RELEASE);
            if (pthread_mutex_trylock(&ctx->wake_mtx) == 0) {
                pthread_cond_signal(&ctx->wake_cond);
                pthread_mutex_unlock(&ctx->wake_mtx);
            }
        }
    }

    if (ctx->n_out > 0 && ctx->out_ring) {
        size_t cap = ctx->out_cap;
        size_t w = __atomic_load_n(&ctx->out_w, __ATOMIC_ACQUIRE);
        size_t r = __atomic_load_n(&ctx->out_r, __ATOMIC_RELAXED);
        size_t avail = (w >= r) ? (w - r) : (cap - r + w);
        size_t need = (size_t)nframes * (size_t)ctx->n_out;
        float *ch_ptrs[16];
        for (int c = 0; c < ctx->n_out; c++) {
            ch_ptrs[c] = (float *)ctx->p_buf(ctx->out_ports[c], nframes);
        }
        if (avail >= need) {
            float g = ctx->out_gain;
            for (jack_nframes_t i = 0; i < nframes; i++) {
                for (int c = 0; c < ctx->n_out; c++) {
                    float v = ctx->out_ring[r] * g;
                    r = (r + 1 == cap) ? 0 : (r + 1);
                    if (ch_ptrs[c]) ch_ptrs[c][i] = v;
                }
            }
            __atomic_store_n(&ctx->out_r, r, __ATOMIC_RELEASE);
        } else {
            for (int c = 0; c < ctx->n_out; c++) {
                if (ch_ptrs[c]) memset(ch_ptrs[c], 0, (size_t)nframes * sizeof(float));
            }
        }
    }
    return 0;
}

void sb_jack_set_out_gain(void *ptr, float gain) {
    sb_jack_ctx_t *ctx = (sb_jack_ctx_t *)ptr;
    if (!ctx) return;
    if (gain < 0.0f) gain = 0.0f;
    if (gain > 4.0f) gain = 4.0f;
    ctx->out_gain = gain;
}

#include <stdio.h>

static void sb_register_ctx(sb_jack_ctx_t *ctx) {
    pthread_mutex_lock(&g_ctx_list_mtx);
    if (!g_atexit_registered) {
        atexit(sb_cleanup_all_atexit);
        g_atexit_registered = 1;
    }
    ctx->next = g_ctx_list;
    g_ctx_list = ctx;
    pthread_mutex_unlock(&g_ctx_list_mtx);
}

static void sb_unregister_ctx(sb_jack_ctx_t *ctx) {
    pthread_mutex_lock(&g_ctx_list_mtx);
    sb_jack_ctx_t **pp = &g_ctx_list;
    while (*pp) {
        if (*pp == ctx) {
            *pp = ctx->next;
            break;
        }
        pp = &(*pp)->next;
    }
    ctx->next = NULL;
    pthread_mutex_unlock(&g_ctx_list_mtx);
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
    pthread_mutex_init(&ctx->wake_mtx, NULL);
    pthread_cond_init(&ctx->wake_cond, NULL);

    ctx->p_open  = (fn_client_open)dlsym(dl, "jack_client_open");
    ctx->p_close = (fn_client_close)dlsym(dl, "jack_client_close");
    ctx->p_set_cb= (fn_set_process_cb)dlsym(dl, "jack_set_process_callback");
    ctx->p_reg   = (fn_port_register)dlsym(dl, "jack_port_register");
    ctx->p_buf   = (fn_port_get_buffer)dlsym(dl, "jack_port_get_buffer");
    ctx->p_act   = (fn_activate)dlsym(dl, "jack_activate");
    ctx->p_deact = (fn_deactivate)dlsym(dl, "jack_deactivate");
    ctx->p_sr    = (fn_get_sample_rate)dlsym(dl, "jack_get_sample_rate");

    if (!ctx->p_open || !ctx->p_close || !ctx->p_set_cb || !ctx->p_reg || !ctx->p_buf || !ctx->p_act || !ctx->p_deact || !ctx->p_sr) {
        pthread_cond_destroy(&ctx->wake_cond);
        pthread_mutex_destroy(&ctx->wake_mtx);
        dlclose(dl); free(ctx); return NULL;
    }

    int status = 0;
    ctx->client = ctx->p_open(client_name, JACK_NO_START_SERVER, &status);
    if (!ctx->client) {
        pthread_cond_destroy(&ctx->wake_cond);
        pthread_mutex_destroy(&ctx->wake_mtx);
        dlclose(dl); free(ctx); return NULL;
    }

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

    fn_on_shutdown p_shut = (fn_on_shutdown)dlsym(dl, "jack_on_shutdown");
    if (p_shut) p_shut(ctx->client, on_ctx_shutdown, ctx);

    ctx->out_gain = 1.0f;
    ctx->running = 1;
    sb_register_ctx(ctx);

    ctx->p_set_cb(ctx->client, rt_process_cb, ctx);
    if (ctx->p_act(ctx->client) != 0) goto fail;
    return ctx;

fail:
    ctx->running = 0;
    sb_unregister_ctx(ctx);
    ctx->p_close(ctx->client);
    free(ctx->in_ring);
    free(ctx->out_ring);
    pthread_cond_destroy(&ctx->wake_cond);
    pthread_mutex_destroy(&ctx->wake_mtx);
    dlclose(dl);
    free(ctx);
    return NULL;
}

size_t sb_jack_read_wait(void *ptr, float *dst, size_t max_floats, int timeout_ms) {
    sb_jack_ctx_t *ctx = (sb_jack_ctx_t *)ptr;
    if (!ctx || !__atomic_load_n(&ctx->running, __ATOMIC_ACQUIRE) || !ctx->in_ring || max_floats == 0) return 0;
    size_t cap = ctx->in_cap;
    size_t w = __atomic_load_n(&ctx->in_w, __ATOMIC_ACQUIRE);
    size_t r = __atomic_load_n(&ctx->in_r, __ATOMIC_RELAXED);
    size_t avail = (w >= r) ? (w - r) : (cap - r + w);
    if (avail == 0 && timeout_ms > 0) {
        struct timespec ts;
        clock_gettime(CLOCK_REALTIME, &ts);
        ts.tv_nsec += (long)timeout_ms * 1000000L;
        if (ts.tv_nsec >= 1000000000L) {
            ts.tv_sec += ts.tv_nsec / 1000000000L;
            ts.tv_nsec %= 1000000000L;
        }
        pthread_mutex_lock(&ctx->wake_mtx);
        if (__atomic_load_n(&ctx->running, __ATOMIC_ACQUIRE) &&
            __atomic_load_n(&ctx->in_w, __ATOMIC_ACQUIRE) == r) {
            pthread_cond_timedwait(&ctx->wake_cond, &ctx->wake_mtx, &ts);
        }
        pthread_mutex_unlock(&ctx->wake_mtx);
        if (!__atomic_load_n(&ctx->running, __ATOMIC_ACQUIRE)) return 0;
        w = __atomic_load_n(&ctx->in_w, __ATOMIC_ACQUIRE);
        r = __atomic_load_n(&ctx->in_r, __ATOMIC_RELAXED);
        avail = (w >= r) ? (w - r) : (cap - r + w);
    }
    if (avail == 0) return 0;
    size_t to_read = (avail < max_floats) ? avail : max_floats;
    for (size_t i = 0; i < to_read; i++) {
        dst[i] = ctx->in_ring[r];
        r = (r + 1 == cap) ? 0 : (r + 1);
    }
    __atomic_store_n(&ctx->in_r, r, __ATOMIC_RELEASE);
    return to_read;
}

size_t sb_jack_write(void *ptr, const float *src, size_t count_floats) {
    sb_jack_ctx_t *ctx = (sb_jack_ctx_t *)ptr;
    if (!ctx || !__atomic_load_n(&ctx->running, __ATOMIC_ACQUIRE) || !ctx->out_ring || count_floats == 0) return 0;
    size_t cap = ctx->out_cap;
    size_t w = __atomic_load_n(&ctx->out_w, __ATOMIC_RELAXED);
    size_t r = __atomic_load_n(&ctx->out_r, __ATOMIC_ACQUIRE);
    size_t used = (w >= r) ? (w - r) : (cap - r + w);
    size_t free_sp = (cap > used + 1) ? (cap - used - 1) : 0;
    size_t to_write = (free_sp < count_floats) ? free_sp : count_floats;
    for (size_t i = 0; i < to_write; i++) {
        ctx->out_ring[w] = src[i];
        w = (w + 1 == cap) ? 0 : (w + 1);
    }
    __atomic_store_n(&ctx->out_w, w, __ATOMIC_RELEASE);
    return to_write;
}

void sb_jack_stop_client(void *ptr) {
    sb_jack_ctx_t *ctx = (sb_jack_ctx_t *)ptr;
    if (!ctx) return;
    ctx->running = 0;
    pthread_mutex_lock(&ctx->wake_mtx);
    pthread_cond_broadcast(&ctx->wake_cond);
    pthread_mutex_unlock(&ctx->wake_mtx);
    sb_unregister_ctx(ctx);
    if (ctx->client) {
        if (!ctx->server_gone) {
            ctx->p_deact(ctx->client);
            ctx->p_close(ctx->client);
        }
        ctx->client = NULL;
    }
}

void sb_jack_destroy(void *ptr) {
    sb_jack_ctx_t *ctx = (sb_jack_ctx_t *)ptr;
    if (!ctx) return;
    sb_jack_stop_client(ctx);
    free(ctx->in_ring);
    free(ctx->out_ring);
    pthread_cond_destroy(&ctx->wake_cond);
    pthread_mutex_destroy(&ctx->wake_mtx);
    if (ctx->dl_handle) dlclose(ctx->dl_handle);
    free(ctx);
}

static pthread_mutex_t g_probe_mtx = PTHREAD_MUTEX_INITIALIZER;
static void *g_probe_dl = NULL;
static jack_client_t *g_probe_cli = NULL;
static fn_client_open g_p_open = NULL;
static fn_client_close g_p_close = NULL;
static fn_get_sample_rate g_p_sr = NULL;
static fn_get_ports g_p_ports = NULL;
static fn_port_by_name g_p_by_name = NULL;
static fn_port_flags g_p_flags = NULL;
static fn_port_get_all_connections g_p_conns = NULL;
static fn_free g_p_free = NULL;
static fn_activate g_p_act = NULL;
static fn_connect g_p_conn = NULL;
static fn_disconnect g_p_disc = NULL;
static fn_set_port_reg_cb g_p_reg_cb = NULL;
static fn_set_port_conn_cb g_p_conn_cb = NULL;
static fn_on_shutdown g_p_shut_cb = NULL;
static volatile uint64_t g_graph_epoch = 1;
static volatile int g_probe_alive = 0;
static void on_probe_port_reg(jack_port_id_t port, int reg, void *arg) {
    (void)port; (void)reg; (void)arg;
    __sync_fetch_and_add(&g_graph_epoch, 1);
}

static void on_probe_port_conn(jack_port_id_t a, jack_port_id_t b, int connect, void *arg) {
    (void)a; (void)b; (void)connect; (void)arg;
    __sync_fetch_and_add(&g_graph_epoch, 1);
}

static void on_probe_shutdown(void *arg) {
    (void)arg;
    g_probe_alive = 0;
    __sync_fetch_and_add(&g_graph_epoch, 1);
}

static void sb_close_probe_internal(void) {
    pthread_mutex_lock(&g_probe_mtx);
    if (g_probe_cli && g_p_close) {
        g_probe_alive = 0;
        g_p_close(g_probe_cli);
        g_probe_cli = NULL;
    }
    if (g_probe_dl) {
        dlclose(g_probe_dl);
        g_probe_dl = NULL;
    }
    pthread_mutex_unlock(&g_probe_mtx);
}

void sb_jack_close_probe(void) {
    sb_close_probe_internal();
}

uint64_t sb_jack_get_graph_epoch(void) {
    return g_graph_epoch;
}

int sb_jack_query_graph(const char *lib_path, const char *probe_name,
                        char *out_buf, size_t out_buf_sz, int *out_sr) {
    if (!out_buf || out_buf_sz == 0) return -1;
    out_buf[0] = '\0';

    pthread_mutex_lock(&g_probe_mtx);
    if (!g_probe_dl) {
        g_probe_dl = dlopen(lib_path, RTLD_NOW | RTLD_LOCAL);
        if (!g_probe_dl) {
            pthread_mutex_unlock(&g_probe_mtx);
            return -1;
        }
        g_p_open    = (fn_client_open)dlsym(g_probe_dl, "jack_client_open");
        g_p_close   = (fn_client_close)dlsym(g_probe_dl, "jack_client_close");
        g_p_sr      = (fn_get_sample_rate)dlsym(g_probe_dl, "jack_get_sample_rate");
        g_p_ports   = (fn_get_ports)dlsym(g_probe_dl, "jack_get_ports");
        g_p_by_name = (fn_port_by_name)dlsym(g_probe_dl, "jack_port_by_name");
        g_p_flags   = (fn_port_flags)dlsym(g_probe_dl, "jack_port_flags");
        g_p_conns   = (fn_port_get_all_connections)dlsym(g_probe_dl, "jack_port_get_all_connections");
        g_p_free    = (fn_free)dlsym(g_probe_dl, "jack_free");
        g_p_act     = (fn_activate)dlsym(g_probe_dl, "jack_activate");
        g_p_conn    = (fn_connect)dlsym(g_probe_dl, "jack_connect");
        g_p_disc    = (fn_disconnect)dlsym(g_probe_dl, "jack_disconnect");
        g_p_reg_cb  = (fn_set_port_reg_cb)dlsym(g_probe_dl, "jack_set_port_registration_callback");
        g_p_conn_cb = (fn_set_port_conn_cb)dlsym(g_probe_dl, "jack_set_port_connect_callback");
        g_p_shut_cb = (fn_on_shutdown)dlsym(g_probe_dl, "jack_on_shutdown");
    }

    if (!g_p_open || !g_p_close || !g_p_sr || !g_p_ports || !g_p_by_name || !g_p_flags || !g_p_conns) {
        pthread_mutex_unlock(&g_probe_mtx);
        return -1;
    }

    if (g_probe_cli && !g_probe_alive) {
        g_p_close(g_probe_cli);
        g_probe_cli = NULL;
    }

    if (!g_probe_cli) {
        int status = 0;
        g_probe_cli = g_p_open(probe_name, JACK_NO_START_SERVER, &status);
        if (!g_probe_cli) {
            pthread_mutex_unlock(&g_probe_mtx);
            return -1;
        }
        g_probe_alive = 1;
        if (g_p_reg_cb)  g_p_reg_cb(g_probe_cli, on_probe_port_reg, NULL);
        if (g_p_conn_cb) g_p_conn_cb(g_probe_cli, on_probe_port_conn, NULL);
        if (g_p_shut_cb) g_p_shut_cb(g_probe_cli, on_probe_shutdown, NULL);
        if (g_p_act)     g_p_act(g_probe_cli);
        __sync_fetch_and_add(&g_graph_epoch, 1);
    }

    if (out_sr) *out_sr = (int)g_p_sr(g_probe_cli);
    const char **ports = g_p_ports(g_probe_cli, NULL, JACK_DEFAULT_AUDIO_TYPE, 0);
    size_t pos = 0;
    size_t needed = 1;
    int truncated = 0;
    char scratch[2];
    if (ports) {
        for (size_t i = 0; ports[i] != NULL; i++) {
            jack_port_t *jp = g_p_by_name(g_probe_cli, ports[i]);
            if (!jp) continue;
            int fl = g_p_flags(jp);
            char dir = (fl & JACK_PORT_IS_OUTPUT) ? 'O' : ((fl & JACK_PORT_IS_INPUT) ? 'I' : '?');
            int is_phys = (fl & JACK_PORT_IS_PHYSICAL) ? 1 : 0;
            size_t avail = (out_buf_sz > pos) ? (out_buf_sz - pos) : 0;
            char *dst_p = (avail > 0) ? (out_buf + pos) : scratch;
            int n = snprintf(dst_p, avail, "P\t%c\t%s\t%d\n", dir, ports[i], is_phys);
            if (n > 0) {
                needed += (size_t)n;
                if ((size_t)n < avail) {
                    pos += (size_t)n;
                } else {
                    pos = out_buf_sz;
                    truncated = 1;
                }
            }
            if (dir == 'O') {
                const char **cs = g_p_conns(g_probe_cli, jp);
                if (cs) {
                    for (size_t j = 0; cs[j] != NULL; j++) {
                        size_t avail_c = (out_buf_sz > pos) ? (out_buf_sz - pos) : 0;
                        char *dst_c = (avail_c > 0) ? (out_buf + pos) : scratch;
                        int m = snprintf(dst_c, avail_c, "L\t%s\t%s\n", ports[i], cs[j]);
                        if (m > 0) {
                            needed += (size_t)m;
                            if ((size_t)m < avail_c) {
                                pos += (size_t)m;
                            } else {
                                pos = out_buf_sz;
                                truncated = 1;
                            }
                        }
                    }
                    if (g_p_free) g_p_free((void *)cs);
                }
            }
        }
        if (g_p_free) g_p_free((void *)ports);
    }

    pthread_mutex_unlock(&g_probe_mtx);
    if (truncated) {
        if (out_sr) *out_sr = (int)needed;
        return -2;
    }
    return 0;
}

int sb_jack_native_link(const char *src, const char *dst, int do_connect) {
    int rc = -1;
    pthread_mutex_lock(&g_probe_mtx);
    if (g_probe_cli && g_probe_alive) {
        if (do_connect && g_p_conn) {
            rc = g_p_conn(g_probe_cli, src, dst);
        } else if (!do_connect && g_p_disc) {
            rc = g_p_disc(g_probe_cli, src, dst);
        }
    }
    pthread_mutex_unlock(&g_probe_mtx);
    return rc;
}

#define SB_LIM_LOOKAHEAD_MAX 512

typedef struct {
    int enable;
    int route_music;
    int route_jingle;
    int route_voice;
    float drive_lin;
    float thresh_lin;
    float ceiling_lin;
    float lookahead_ms;
    float hold_ms;
    float release_ms;
    int soft_clip;
} sb_limiter_ctrl_t;

typedef struct {
    uint32_t magic;
    sb_eq_bank_params_t eq_bufs[SB_NUM_BANKS][3];
    uint32_t eq_write_seq[SB_NUM_BANKS];
    int eq_active_idx[SB_NUM_BANKS];
    sb_voice_ctrl_t voice_bufs[3];
    uint32_t voice_write_seq;
    int voice_active_idx;
    sb_limiter_ctrl_t lim_bufs[3];
    uint32_t lim_write_seq;
    int lim_active_idx;
    volatile float lim_gr_min;
    volatile float peak_music_l;
    volatile float peak_music_r;
    volatile float peak_voice;
    volatile float peak_mics[SB_NUM_MICS];
} sb_hub_shm_t;

static sb_hub_shm_t *g_hub_shm = NULL;

static sb_hub_shm_t *sb_get_hub_shm(void) {
    if (g_hub_shm != NULL) return g_hub_shm;
    char shm_name[64];
    snprintf(shm_name, sizeof(shm_name), "/sb_hub_%d", (int)getuid());
    int fd = shm_open(shm_name, O_CREAT | O_RDWR, 0600);
    if (fd < 0) return NULL;
    if (ftruncate(fd, (off_t)sizeof(sb_hub_shm_t)) != 0) {
        close(fd);
        return NULL;
    }
    void *mem = mmap(NULL, sizeof(sb_hub_shm_t), PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    close(fd);
    if (mem == MAP_FAILED || !mem) return NULL;
    sb_hub_shm_t *shm = (sb_hub_shm_t *)mem;
    if (__atomic_load_n(&shm->magic, __ATOMIC_ACQUIRE) != 0x53424837U) {
        memset(shm, 0, sizeof(sb_hub_shm_t));
        for (int b = 0; b < SB_NUM_BANKS; b++) {
            for (int k = 0; k < 3; k++) {
                shm->eq_bufs[b][k].bypass = 1;
                shm->eq_bufs[b][k].preamp_lin = 1.0;
                shm->eq_bufs[b][k].out_gain_lin = 1.0;
            }
        }
        for (int k = 0; k < 3; k++) {
            for (int m = 0; m < SB_NUM_MICS; m++) {
                shm->voice_bufs[k].mic_gain_lin[m] = 1.0f;
            }
            shm->voice_bufs[k].duck_thresh_lin = 0.03981f;
            shm->voice_bufs[k].duck_range_lin = 0.25119f;
            shm->voice_bufs[k].duck_att_coeff = 0.001f;
            shm->voice_bufs[k].duck_rel_coeff = 0.00005f;
            shm->voice_bufs[k].monitor_enable = 1;
            shm->voice_bufs[k].monitor_exclude_voice = 1;
            shm->voice_bufs[k].monitor_post_master = 0;
            shm->lim_bufs[k].enable = 1;
            shm->lim_bufs[k].route_music = 0;
            shm->lim_bufs[k].route_jingle = 0;
            shm->lim_bufs[k].route_voice = 1;
            shm->lim_bufs[k].drive_lin = 1.0f;
            shm->lim_bufs[k].thresh_lin = 0.84140f;  /* -1.5 dBFS */
            shm->lim_bufs[k].ceiling_lin = 0.89125f; /* -1.0 dBFS */
            shm->lim_bufs[k].lookahead_ms = 2.0f;
            shm->lim_bufs[k].hold_ms = 18.0f;
            shm->lim_bufs[k].release_ms = 65.0f;
            shm->lim_bufs[k].soft_clip = 1;
        }
        shm->lim_gr_min = 1.0f;
        __atomic_store_n(&shm->magic, 0x53424837U, __ATOMIC_RELEASE);
    }

    g_hub_shm = shm;
    return shm;
}

typedef struct sb_hub_ctx {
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
    jack_port_t *in_ports[12];  /* 0..1 music, 2..3 mic1, 4..5 mic2, 6..7 jingle, 8..9 mic3, 10..11 mic4 */
    jack_port_t *out_ports[14]; /* 0..1 music, 2..3 broadcast, 4..5 monitor, 6..13 mixminus_1..4 */
    sb_hub_shm_t *shm;
    sb_biquad_state_t eq_st0[SB_NUM_BANKS][SB_MAX_BANDS];
    sb_biquad_state_t eq_st1[SB_NUM_BANKS][SB_MAX_BANDS];

    double sc_hp_b0, sc_hp_b1, sc_hp_b2, sc_hp_a1, sc_hp_a2;
    double sc_hp_z1, sc_hp_z2;
    float duck_env;
    float duck_gain;

    double sample_rate;
    float lim_delay_l[SB_LIM_LOOKAHEAD_MAX];
    float lim_delay_r[SB_LIM_LOOKAHEAD_MAX];
    int lim_delay_len;
    int lim_delay_pos;
    int lim_hold_cnt;
    float lim_gain;

    int running;
    int server_gone;
} sb_hub_ctx_t;

static inline double sb_process_biquad(double x, const sb_biquad_coeffs_t *c, sb_biquad_state_t *s) {
    double y = c->b0 * x + s->z1;
    s->z1 = c->b1 * x - c->a1 * y + s->z2;
    s->z2 = c->b2 * x - c->a2 * y;
    if (fabs(s->z1) < 1e-24) s->z1 = 0.0;
    if (fabs(s->z2) < 1e-24) s->z2 = 0.0;
    return y;
}

static inline void sb_process_eq_bank(const sb_eq_bank_params_t *p,
                                      sb_biquad_state_t *st0,
                                      sb_biquad_state_t *st1,
                                      double *l, double *r) {
    if (!p || p->bypass) return;

    double s0 = (*l) * p->preamp_lin;
    double s1 = (*r) * p->preamp_lin;

    if (p->mode == 2) {
        double m = 0.5 * (s0 + s1);
        double side = 0.5 * (s0 - s1);
        for (int b = 0; b < SB_MAX_BANDS; b++) {
            if (p->ch0[b].enabled) m = sb_process_biquad(m, &p->ch0[b], &st0[b]);
            if (p->ch1[b].enabled) side = sb_process_biquad(side, &p->ch1[b], &st1[b]);
        }
        s0 = m + side;
        s1 = m - side;
    } else if (p->mode == 1) {
        for (int b = 0; b < SB_MAX_BANDS; b++) {
            if (p->ch0[b].enabled) s0 = sb_process_biquad(s0, &p->ch0[b], &st0[b]);
            if (p->ch1[b].enabled) s1 = sb_process_biquad(s1, &p->ch1[b], &st1[b]);
        }
    } else {
        for (int b = 0; b < SB_MAX_BANDS; b++) {
            if (p->ch0[b].enabled) {
                s0 = sb_process_biquad(s0, &p->ch0[b], &st0[b]);
                s1 = sb_process_biquad(s1, &p->ch0[b], &st1[b]);
            }
        }
    }

    s0 *= p->out_gain_lin;
    s1 *= p->out_gain_lin;
    if (p->limiter_enable) {
        const double knee = 0.89125; /* -1.0 dBFS */
        const double head = 0.09730; /* tetto a ~ -0.1 dBFS */
        double a0 = fabs(s0);
        if (a0 > knee) {
            double over = (a0 - knee) / head;
            double shaped = knee + head * (over / (1.0 + over));
            s0 = (s0 >= 0.0) ? shaped : -shaped;
        }
        double a1 = fabs(s1);
        if (a1 > knee) {
            double over = (a1 - knee) / head;
            double shaped = knee + head * (over / (1.0 + over));
            s1 = (s1 >= 0.0) ? shaped : -shaped;
        }
    }
    *l = s0;
    *r = s1;
}

static void on_hub_shutdown(void *arg) {
    sb_hub_ctx_t *h = (sb_hub_ctx_t *)arg;
    if (!h) return;
    h->server_gone = 1;
    h->running = 0;
}

static inline int sb_clamp_slot3(int idx) {
    return (idx >= 0 && idx < 3) ? idx : 0;
}

static int rt_hub_process_cb(jack_nframes_t nframes, void *arg) {
    sb_hub_ctx_t *h = (sb_hub_ctx_t *)arg;
    if (!h || !__atomic_load_n(&h->running, __ATOMIC_ACQUIRE) || !h->shm || nframes == 0) return 0;

    const float *in_b[12];
    float *out_b[14];
    for (int i = 0; i < 12; i++) {
        in_b[i] = h->in_ports[i] ? (const float *)h->p_buf(h->in_ports[i], nframes) : NULL;
    }
    for (int i = 0; i < 14; i++) {
        out_b[i] = h->out_ports[i] ? (float *)h->p_buf(h->out_ports[i], nframes) : NULL;
    }

    sb_hub_shm_t *shm = h->shm;
    const sb_eq_bank_params_t *p_eq_music  = &shm->eq_bufs[0][sb_clamp_slot3(__atomic_load_n(&shm->eq_active_idx[0], __ATOMIC_ACQUIRE))];
    const sb_eq_bank_params_t *p_eq_jingle = &shm->eq_bufs[3][sb_clamp_slot3(__atomic_load_n(&shm->eq_active_idx[3], __ATOMIC_ACQUIRE))];
    const sb_eq_bank_params_t *p_eq_mics[SB_NUM_MICS] = {
        &shm->eq_bufs[1][sb_clamp_slot3(__atomic_load_n(&shm->eq_active_idx[1], __ATOMIC_ACQUIRE))],
        &shm->eq_bufs[2][sb_clamp_slot3(__atomic_load_n(&shm->eq_active_idx[2], __ATOMIC_ACQUIRE))],
        &shm->eq_bufs[4][sb_clamp_slot3(__atomic_load_n(&shm->eq_active_idx[4], __ATOMIC_ACQUIRE))],
        &shm->eq_bufs[5][sb_clamp_slot3(__atomic_load_n(&shm->eq_active_idx[5], __ATOMIC_ACQUIRE))],
    };
    const int mic_eq_bank_idx[SB_NUM_MICS] = {1, 2, 4, 5};
    const int mic_in_port_idx[SB_NUM_MICS] = {2, 4, 8, 10};
    const sb_voice_ctrl_t *vc = &shm->voice_bufs[sb_clamp_slot3(__atomic_load_n(&shm->voice_active_idx, __ATOMIC_ACQUIRE))];
    const sb_limiter_ctrl_t *lc = &shm->lim_bufs[sb_clamp_slot3(__atomic_load_n(&shm->lim_active_idx, __ATOMIC_ACQUIRE))];

    float pk_ml = shm->peak_music_l * 0.92f;
    float pk_mr = shm->peak_music_r * 0.92f;
    float pk_v  = shm->peak_voice * 0.92f;
    float pk_m[SB_NUM_MICS];
    for (int m = 0; m < SB_NUM_MICS; m++) {
        pk_m[m] = shm->peak_mics[m] * 0.92f;
    }

    double fs = (h->sample_rate >= 8000.0) ? h->sample_rate : 48000.0;
    int lim_active = (lc->enable && (lc->route_music || lc->route_jingle || lc->route_voice));
    int target_la = (int)(fs * ((double)lc->lookahead_ms / 1000.0) + 0.5);
    if (target_la < 1) target_la = 1;
    if (target_la > SB_LIM_LOOKAHEAD_MAX) target_la = SB_LIM_LOOKAHEAD_MAX;
    if (target_la != h->lim_delay_len) {
        memset(h->lim_delay_l, 0, sizeof(h->lim_delay_l));
        memset(h->lim_delay_r, 0, sizeof(h->lim_delay_r));
        h->lim_delay_len = target_la;
        h->lim_delay_pos = 0;
    }
    int d_len = h->lim_delay_len;
    int d_pos = h->lim_delay_pos;
    int hold_samples = (int)(fs * ((double)lc->hold_ms / 1000.0) + 0.5);
    if (hold_samples < 0) hold_samples = 0;
    float att_step = 1.0f / (float)d_len;
    double rel_sec = (lc->release_ms > 1.0f) ? ((double)lc->release_ms / 1000.0) : 0.001;
    float rel_coeff = (float)(1.0 - exp(-1.0 / (fs * rel_sec)));
    float lim_drive = lc->drive_lin;
    float lim_th = lc->thresh_lin;
    float lim_ceil = lc->ceiling_lin;
    float lim_head = fmaxf(0.01f, 0.99f - lim_ceil);
    float block_gr_min = 1.0f;

    for (jack_nframes_t s = 0; s < nframes; s++) {
        double m_only_l = in_b[0] ? (double)in_b[0][s] : 0.0;
        double m_only_r = in_b[1] ? (double)in_b[1][s] : 0.0;
        sb_process_eq_bank(p_eq_music, h->eq_st0[0], h->eq_st1[0], &m_only_l, &m_only_r);

        double j_only_l = in_b[6] ? (double)in_b[6][s] : 0.0;
        double j_only_r = in_b[7] ? (double)in_b[7][s] : 0.0;
        sb_process_eq_bank(p_eq_jingle, h->eq_st0[3], h->eq_st1[3], &j_only_l, &j_only_r);

        double m_l = m_only_l + j_only_l;
        double m_r = m_only_r + j_only_r;

        double u_l[SB_NUM_MICS] = {0.0, 0.0, 0.0, 0.0};
        double u_r[SB_NUM_MICS] = {0.0, 0.0, 0.0, 0.0};
        float on_air_l = 0.0f, on_air_r = 0.0f;
        float all_v_l  = 0.0f, all_v_r  = 0.0f;
        float mon_v_l  = 0.0f, mon_v_r  = 0.0f;
        int any_on_air = 0;

        for (int m = 0; m < SB_NUM_MICS; m++) {
            if (!vc->mic_active[m]) continue;
            int pi = mic_in_port_idx[m];
            int bi = mic_eq_bank_idx[m];
            double g = (double)vc->mic_gain_lin[m];
            double sl = (in_b[pi] ? (double)in_b[pi][s] : 0.0) * g;
            double sr = (in_b[pi + 1] ? (double)in_b[pi + 1][s] : sl) * g;
            sb_process_eq_bank(p_eq_mics[m], h->eq_st0[bi], h->eq_st1[bi], &sl, &sr);
            u_l[m] = sl;
            u_r[m] = sr;

            float fl = (float)sl;
            float fr = (float)sr;
            float m_abs = 0.5f * (fabsf(fl) + fabsf(fr));
            if (m_abs > pk_m[m]) pk_m[m] = m_abs;

            all_v_l += fl;
            all_v_r += fr;

            int is_off = (vc->global_off_air || vc->mic_off_air[m]);
            if (!is_off) {
                on_air_l += fl;
                on_air_r += fr;
                any_on_air = 1;
            }
            if (is_off || vc->mic_is_minus[m] || !vc->monitor_exclude_voice) {
                mon_v_l += fl;
                mon_v_r += fr;
            }
        }

        float v_mono_air = 0.5f * (on_air_l + on_air_r);
        float v_mono_all = 0.5f * (all_v_l + all_v_r);
        float v_abs = fabsf(v_mono_all);
        if (v_abs > pk_v) pk_v = v_abs;

        if (vc->duck_enable && any_on_air) {
            double sc_in = (double)v_mono_air;
            double sc_hp = h->sc_hp_b0 * sc_in + h->sc_hp_z1;
            h->sc_hp_z1 = h->sc_hp_b1 * sc_in - h->sc_hp_a1 * sc_hp + h->sc_hp_z2;
            h->sc_hp_z2 = h->sc_hp_b2 * sc_in - h->sc_hp_a2 * sc_hp;
            float det = (float)fabs(sc_hp);

            if (det > h->duck_env) {
                h->duck_env += vc->duck_att_coeff * (det - h->duck_env);
            } else {
                h->duck_env += vc->duck_rel_coeff * (det - h->duck_env);
            }
            float target_g = (h->duck_env > vc->duck_thresh_lin) ? vc->duck_range_lin : 1.0f;
            float smooth_c = (target_g < h->duck_gain) ? vc->duck_att_coeff : vc->duck_rel_coeff;
            h->duck_gain += smooth_c * (target_g - h->duck_gain);
        } else {
            h->duck_env *= 0.99f;
            h->duck_gain += 0.01f * (1.0f - h->duck_gain);
        }

        float ducked_mus_l = (float)m_only_l * h->duck_gain;
        float ducked_mus_r = (float)m_only_r * h->duck_gain;
        float ducked_jng_l = (float)j_only_l * h->duck_gain;
        float ducked_jng_r = (float)j_only_r * h->duck_gain;
        float ducked_ml = ducked_mus_l + ducked_jng_l;
        float ducked_mr = ducked_mus_r + ducked_jng_r;

        float a_ml = fabsf(ducked_ml);
        float a_mr = fabsf(ducked_mr);
        if (a_ml > pk_ml) pk_ml = a_ml;
        if (a_mr > pk_mr) pk_mr = a_mr;

        float b_l = 0.0f;
        float b_r = 0.0f;

        if (lim_active) {
            float lim_in_l = 0.0f, lim_in_r = 0.0f;
            float byp_l = 0.0f, byp_r = 0.0f;

            if (lc->route_music) { lim_in_l += ducked_mus_l; lim_in_r += ducked_mus_r; }
            else                 { byp_l    += ducked_mus_l; byp_r    += ducked_mus_r; }

            if (lc->route_jingle) { lim_in_l += ducked_jng_l; lim_in_r += ducked_jng_r; }
            else                  { byp_l    += ducked_jng_l; byp_r    += ducked_jng_r; }

            if (lc->route_voice) { lim_in_l += on_air_l; lim_in_r += on_air_r; }
            else                 { byp_l    += on_air_l; byp_r    += on_air_r; }

            lim_in_l *= lim_drive;
            lim_in_r *= lim_drive;

            float del_l = h->lim_delay_l[d_pos];
            float del_r = h->lim_delay_r[d_pos];
            h->lim_delay_l[d_pos] = lim_in_l;
            h->lim_delay_r[d_pos] = lim_in_r;
            d_pos = (d_pos + 1 >= d_len) ? 0 : (d_pos + 1);

            float sig_pk = fmaxf(fabsf(lim_in_l), fabsf(lim_in_r));
            float target_cap = (lim_th < lim_ceil) ? lim_th : lim_ceil;
            float req_lim = (sig_pk > target_cap) ? (target_cap / sig_pk) : 1.0f;

            if (req_lim < h->lim_gain) {
                h->lim_gain -= att_step * (h->lim_gain - req_lim);
                if (h->lim_gain < req_lim) h->lim_gain = req_lim;
                h->lim_hold_cnt = hold_samples;
            } else if (h->lim_hold_cnt > 0) {
                h->lim_hold_cnt--;
            } else {
                h->lim_gain += rel_coeff * (1.0f - h->lim_gain);
            }

            if (h->lim_gain < block_gr_min) {
                block_gr_min = h->lim_gain;
            }

            float lim_out_l = del_l * h->lim_gain;
            float lim_out_r = del_r * h->lim_gain;

            if (lc->soft_clip) {
                float va_l = fabsf(lim_out_l);
                if (va_l > lim_ceil) {
                    float over = (va_l - lim_ceil) / lim_head;
                    float shaped = lim_ceil + lim_head * (over / (1.0f + over));
                    lim_out_l = (lim_out_l >= 0.0f) ? shaped : -shaped;
                }
                float va_r = fabsf(lim_out_r);
                if (va_r > lim_ceil) {
                    float over = (va_r - lim_ceil) / lim_head;
                    float shaped = lim_ceil + lim_head * (over / (1.0f + over));
                    lim_out_r = (lim_out_r >= 0.0f) ? shaped : -shaped;
                }
            }

            b_l = byp_l + lim_out_l;
            b_r = byp_r + lim_out_r;
        } else {
            h->lim_gain += 0.01f * (1.0f - h->lim_gain);
            b_l = ducked_ml + on_air_l;
            b_r = ducked_mr + on_air_r;
        }

        float mon_l = vc->monitor_post_master ? b_l : (ducked_ml + mon_v_l);
        float mon_r = vc->monitor_post_master ? b_r : (ducked_mr + mon_v_r);

        if (out_b[0]) out_b[0][s] = (float)m_l;
        if (out_b[1]) out_b[1][s] = (float)m_r;
        if (out_b[2]) out_b[2][s] = b_l;
        if (out_b[3]) out_b[3][s] = b_r;
        if (out_b[4]) out_b[4][s] = mon_l;
        if (out_b[5]) out_b[5][s] = mon_r;

        for (int m = 0; m < SB_NUM_MICS; m++) {
            int out_idx = 6 + (m * 2);
            if (!out_b[out_idx] && !out_b[out_idx + 1]) continue;
            float mm_l = vc->mic_is_minus[m] ? (ducked_ml + all_v_l - (float)u_l[m]) : 0.0f;
            float mm_r = vc->mic_is_minus[m] ? (ducked_mr + all_v_r - (float)u_r[m]) : 0.0f;
            if (out_b[out_idx])     out_b[out_idx][s]     = mm_l;
            if (out_b[out_idx + 1]) out_b[out_idx + 1][s] = mm_r;
        }
    }

    h->lim_delay_pos = d_pos;
    float prev_gr = shm->lim_gr_min;
    float next_gr = (block_gr_min < prev_gr) ? block_gr_min : (prev_gr + 0.25f * (block_gr_min - prev_gr));
    shm->lim_gr_min = next_gr;
    shm->peak_music_l = pk_ml;
    shm->peak_music_r = pk_mr;
    shm->peak_voice = pk_v;
    for (int m = 0; m < SB_NUM_MICS; m++) {
        shm->peak_mics[m] = pk_m[m];
    }
    return 0;
}

void sb_jack_hub_set_eq_bank(void *ptr, int bank_id, int bypass, int mode,

                             double preamp_lin, double out_gain_lin, int limiter_enable,
                             const int *en0, const double *c0,
                             const int *en1, const double *c1) {
    (void)ptr;
    sb_hub_shm_t *shm = sb_get_hub_shm();
    if (!shm || bank_id < 0 || bank_id >= SB_NUM_BANKS) return;
    uint32_t seq = __atomic_add_fetch(&shm->eq_write_seq[bank_id], 1U, __ATOMIC_RELAXED);
    int next_idx = (int)(seq % 3U);
    sb_eq_bank_params_t *dst = &shm->eq_bufs[bank_id][next_idx];
    dst->bypass = bypass;
    dst->mode = mode;
    dst->preamp_lin = preamp_lin;
    dst->out_gain_lin = out_gain_lin;
    dst->limiter_enable = limiter_enable;
    for (int i = 0; i < SB_MAX_BANDS; i++) {
        dst->ch0[i].enabled = en0 ? en0[i] : 0;
        if (c0) {
            dst->ch0[i].b0 = c0[i * 5 + 0];
            dst->ch0[i].b1 = c0[i * 5 + 1];
            dst->ch0[i].b2 = c0[i * 5 + 2];
            dst->ch0[i].a1 = c0[i * 5 + 3];
            dst->ch0[i].a2 = c0[i * 5 + 4];
        }
        dst->ch1[i].enabled = en1 ? en1[i] : 0;
        if (c1) {
            dst->ch1[i].b0 = c1[i * 5 + 0];
            dst->ch1[i].b1 = c1[i * 5 + 1];
            dst->ch1[i].b2 = c1[i * 5 + 2];
            dst->ch1[i].a1 = c1[i * 5 + 3];
            dst->ch1[i].a2 = c1[i * 5 + 4];
        }
    }
    __atomic_store_n(&shm->eq_active_idx[bank_id], next_idx, __ATOMIC_RELEASE);
}

void sb_jack_hub_set_voice_ctrl(void *ptr,
                                const int *mic_act, const int *mic_off,
                                const int *mic_minus, const float *mic_gains,
                                int global_off_air,
                                int duck_en, float duck_th, float duck_rng,
                                float duck_att, float duck_rel,
                                int mon_en, int mon_excl_voice,
                                int mon_post_master) {
    (void)ptr;
    sb_hub_shm_t *shm = sb_get_hub_shm();
    if (!shm) return;
    uint32_t seq = __atomic_add_fetch(&shm->voice_write_seq, 1U, __ATOMIC_RELAXED);
    int next_idx = (int)(seq % 3U);
    sb_voice_ctrl_t *dst = &shm->voice_bufs[next_idx];
    for (int m = 0; m < SB_NUM_MICS; m++) {
        dst->mic_active[m]   = mic_act ? mic_act[m] : 0;
        dst->mic_off_air[m]  = mic_off ? mic_off[m] : 0;
        dst->mic_is_minus[m] = mic_minus ? mic_minus[m] : 0;
        dst->mic_gain_lin[m] = mic_gains ? mic_gains[m] : 1.0f;
    }
    dst->global_off_air = global_off_air;
    dst->duck_enable = duck_en;
    dst->duck_thresh_lin = duck_th;
    dst->duck_range_lin = duck_rng;
    dst->duck_att_coeff = duck_att;
    dst->duck_rel_coeff = duck_rel;
    dst->monitor_enable = mon_en;
    dst->monitor_exclude_voice = mon_excl_voice;
    dst->monitor_post_master = mon_post_master;
    __atomic_store_n(&shm->voice_active_idx, next_idx, __ATOMIC_RELEASE);
}

void sb_jack_hub_get_peaks(void *ptr, float *out_ml, float *out_mr, float *out_v) {
    (void)ptr;
    sb_hub_shm_t *shm = sb_get_hub_shm();
    if (!shm) {
        if (out_ml) *out_ml = 0.0f;
        if (out_mr) *out_mr = 0.0f;
        if (out_v)  *out_v  = 0.0f;
        return;
    }
    if (out_ml) *out_ml = shm->peak_music_l;
    if (out_mr) *out_mr = shm->peak_music_r;
    if (out_v)  *out_v  = shm->peak_voice;
}

void sb_jack_hub_get_eq_states(void *ptr, int *out_active_6) {
    (void)ptr;
    if (!out_active_6) return;
    sb_hub_shm_t *shm = sb_get_hub_shm();
    if (!shm) {
        for (int b = 0; b < SB_NUM_BANKS; b++) out_active_6[b] = 0;
        return;
    }
    for (int b = 0; b < SB_NUM_BANKS; b++) {
        int idx = sb_clamp_slot3(__atomic_load_n(&shm->eq_active_idx[b], __ATOMIC_ACQUIRE));
        out_active_6[b] = shm->eq_bufs[b][idx].bypass ? 0 : 1;
    }
}

void sb_jack_hub_set_limiter(void *ptr, int enable,
                             int route_music, int route_jingle, int route_voice,
                             float drive_lin, float thresh_lin, float ceiling_lin,
                             float lookahead_ms, float hold_ms, float release_ms,
                             int soft_clip) {
    (void)ptr;
    sb_hub_shm_t *shm = sb_get_hub_shm();
    if (!shm) return;
    uint32_t seq = __atomic_add_fetch(&shm->lim_write_seq, 1U, __ATOMIC_RELAXED);
    int next_idx = (int)(seq % 3U);
    sb_limiter_ctrl_t *dst = &shm->lim_bufs[next_idx];
    dst->enable = enable;
    dst->route_music = route_music;
    dst->route_jingle = route_jingle;
    dst->route_voice = route_voice;
    dst->drive_lin = drive_lin;
    dst->thresh_lin = thresh_lin;
    dst->ceiling_lin = ceiling_lin;
    dst->lookahead_ms = lookahead_ms;
    dst->hold_ms = hold_ms;
    dst->release_ms = release_ms;
    dst->soft_clip = soft_clip;
    __atomic_store_n(&shm->lim_active_idx, next_idx, __ATOMIC_RELEASE);
}

float sb_jack_hub_get_lim_gr(void *ptr) {
    (void)ptr;
    sb_hub_shm_t *shm = sb_get_hub_shm();
    if (!shm) return 1.0f;
    return shm->lim_gr_min;
}

void *sb_jack_hub_create(const char *lib_path, const char *client_name) {

    sb_hub_shm_t *shm = sb_get_hub_shm();
    if (!shm) return NULL;
    void *dl = dlopen(lib_path, RTLD_NOW | RTLD_LOCAL);
    if (!dl) return NULL;
    sb_hub_ctx_t *h = (sb_hub_ctx_t *)calloc(1, sizeof(sb_hub_ctx_t));
    if (!h) { dlclose(dl); return NULL; }
    h->shm = shm;
    h->dl_handle = dl;
    h->p_open  = (fn_client_open)dlsym(dl, "jack_client_open");
    h->p_close = (fn_client_close)dlsym(dl, "jack_client_close");
    h->p_set_cb= (fn_set_process_cb)dlsym(dl, "jack_set_process_callback");
    h->p_reg   = (fn_port_register)dlsym(dl, "jack_port_register");
    h->p_buf   = (fn_port_get_buffer)dlsym(dl, "jack_port_get_buffer");
    h->p_act   = (fn_activate)dlsym(dl, "jack_activate");
    h->p_deact = (fn_deactivate)dlsym(dl, "jack_deactivate");
    h->p_sr    = (fn_get_sample_rate)dlsym(dl, "jack_get_sample_rate");
    if (!h->p_open || !h->p_close || !h->p_set_cb || !h->p_reg || !h->p_buf || !h->p_act || !h->p_deact) {
        dlclose(dl); free(h); return NULL;
    }
    int status = 0;
    h->client = h->p_open(client_name, JACK_NO_START_SERVER, &status);
    if (!h->client) { dlclose(dl); free(h); return NULL; }

    double fs = h->p_sr ? (double)h->p_sr(h->client) : 48000.0;
    if (fs < 8000.0) fs = 48000.0;
    h->sample_rate = fs;
    double w0 = 2.0 * 3.14159265358979323846 * 85.0 / fs;
    double cos_w = cos(w0);
    double alpha = sin(w0) / 1.4142135623730951;
    double a0 = 1.0 + alpha;
    h->sc_hp_b0 = ((1.0 + cos_w) * 0.5) / a0;
    h->sc_hp_b1 = (-(1.0 + cos_w)) / a0;
    h->sc_hp_b2 = ((1.0 + cos_w) * 0.5) / a0;
    h->sc_hp_a1 = (-2.0 * cos_w) / a0;
    h->sc_hp_a2 = (1.0 - alpha) / a0;
    h->duck_gain = 1.0f;

    int la_samples = (int)(fs * 0.002 + 0.5);
    if (la_samples < 16) la_samples = 16;
    if (la_samples > SB_LIM_LOOKAHEAD_MAX) la_samples = SB_LIM_LOOKAHEAD_MAX;
    h->lim_delay_len = la_samples;
    h->lim_delay_pos = 0;
    h->lim_hold_cnt = 0;
    h->lim_gain  = 1.0f;

    const char *in_names[12]  = {
        "music_in_1", "music_in_2", "mic1_in_1", "mic1_in_2",
        "mic2_in_1", "mic2_in_2", "jingle_in_1", "jingle_in_2",
        "mic3_in_1", "mic3_in_2", "mic4_in_1", "mic4_in_2"
    };
    const char *out_names[14] = {
        "music_out_1", "music_out_2", "broadcast_out_1", "broadcast_out_2",
        "monitor_out_1", "monitor_out_2",
        "mixminus_1_out_1", "mixminus_1_out_2",
        "mixminus_2_out_1", "mixminus_2_out_2",
        "mixminus_3_out_1", "mixminus_3_out_2",
        "mixminus_4_out_1", "mixminus_4_out_2"
    };
    for (int i = 0; i < 12; i++) {
        h->in_ports[i] = h->p_reg(h->client, in_names[i], JACK_DEFAULT_AUDIO_TYPE, JACK_PORT_IS_INPUT, 0);
        if (!h->in_ports[i]) {
            h->p_close(h->client); dlclose(dl); free(h); return NULL;
        }
    }
    for (int i = 0; i < 14; i++) {
        h->out_ports[i] = h->p_reg(h->client, out_names[i], JACK_DEFAULT_AUDIO_TYPE, JACK_PORT_IS_OUTPUT, 0);
        if (!h->out_ports[i]) {
            h->p_close(h->client); dlclose(dl); free(h); return NULL;
        }
    }

    fn_on_shutdown p_shut = (fn_on_shutdown)dlsym(dl, "jack_on_shutdown");
    if (p_shut) p_shut(h->client, on_hub_shutdown, h);

    h->running = 1;
    h->p_set_cb(h->client, rt_hub_process_cb, h);
    if (h->p_act(h->client) != 0) {
        h->running = 0; h->p_close(h->client); dlclose(dl); free(h); return NULL;
    }
    return h;
}

int sb_jack_hub_is_alive(void *ptr) {
    sb_hub_ctx_t *h = (sb_hub_ctx_t *)ptr;
    if (!h) return 0;
    return (__atomic_load_n(&h->running, __ATOMIC_ACQUIRE) && !h->server_gone && h->client != NULL) ? 1 : 0;
}

void sb_jack_hub_destroy(void *ptr) {
    sb_hub_ctx_t *h = (sb_hub_ctx_t *)ptr;
    if (!h) return;
    h->running = 0;
    if (h->client) {
        if (!h->server_gone) {
            h->p_deact(h->client);
            h->p_close(h->client);
        }
        h->client = NULL;
    }
    if (h->dl_handle) dlclose(h->dl_handle);
    free(h);
}

"""

_HELPER_LIB: Optional[ctypes.CDLL] = None
_HELPER_BUILD_FAILED: bool = False
_HELPER_LOCK = threading.Lock()
_C_BUILD_ERROR: str = ""


def get_c_helper_error() -> str:
    """Restituisce l'eventuale messaggio di errore della compilazione/caricamento della libreria C."""
    return _C_BUILD_ERROR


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
    global _HELPER_LIB, _HELPER_BUILD_FAILED, _C_BUILD_ERROR
    if _HELPER_LIB is not None:
        return _HELPER_LIB
    if _HELPER_BUILD_FAILED:
        return None
    with _HELPER_LOCK:
        if _HELPER_LIB is not None:
            return _HELPER_LIB
        if _HELPER_BUILD_FAILED:
            return None
        cc = shutil.which("cc") or shutil.which("gcc") or shutil.which("clang")
        if not cc:
            _HELPER_BUILD_FAILED = True
            _C_BUILD_ERROR = "Compilatore C (cc/gcc/clang) non trovato: motore DSP/Hub C disabilitato."
            return None
        cfg_dir = os.path.expanduser("~/.config/sonobeam")
        os.makedirs(cfg_dir, mode=0o700, exist_ok=True)
        digest = hashlib.sha256(_C_HELPER_SRC.encode("utf-8")).hexdigest()[:12]
        so_path = os.path.join(cfg_dir, f"libsonobeam_jack_{digest}.so")
        if not os.path.exists(so_path):
            c_path = os.path.join(cfg_dir, f"libsonobeam_jack_{digest}.c")
            tmp_so = f"{so_path}.tmp.{os.getpid()}"
            last_cc_err = ""
            try:
                with open(c_path, "w", encoding="utf-8") as fp:
                    fp.write(_C_HELPER_SRC)
                for extra_libs in (["-lm", "-lrt", "-ldl"], ["-lm", "-lrt"], ["-lm"]):
                    cmd = [cc, "-O2", "-shared", "-fPIC", "-pthread", c_path, "-o", tmp_so] + extra_libs
                    res = subprocess.run(cmd, capture_output=True, text=True, timeout=10.0, check=False)
                    if res.returncode == 0 and os.path.exists(tmp_so):
                        os.replace(tmp_so, so_path)
                        last_cc_err = ""
                        break
                    err_lines = [ln.strip() for ln in (res.stderr or "").splitlines() if ln.strip()]
                    real_errs = [ln for ln in err_lines if "error:" in ln.lower()]
                    if real_errs:
                        last_cc_err = real_errs[0][:180]
                    elif err_lines:
                        last_cc_err = " | ".join(err_lines[:2])[:180]
            except (OSError, subprocess.SubprocessError) as exc:
                last_cc_err = str(exc)[:180]
            finally:
                for p_rem in (c_path, tmp_so):
                    if os.path.lexists(p_rem):
                        try:
                            os.remove(p_rem)
                        except OSError:
                            pass
            if not os.path.exists(so_path):
                _HELPER_BUILD_FAILED = True
                _C_BUILD_ERROR = f"Compilazione libreria C fallita ({os.path.basename(cc)}): {last_cc_err or 'errore sconosciuto'}"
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
            lib.sb_jack_read_wait.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_float), ctypes.c_size_t, ctypes.c_int]
            lib.sb_jack_read_wait.restype = ctypes.c_size_t
            lib.sb_jack_write.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_float), ctypes.c_size_t]
            lib.sb_jack_write.restype = ctypes.c_size_t
            lib.sb_jack_set_out_gain.argtypes = [ctypes.c_void_p, ctypes.c_float]
            lib.sb_jack_set_out_gain.restype = None
            lib.sb_jack_stop_client.argtypes = [ctypes.c_void_p]
            lib.sb_jack_stop_client.restype = None
            lib.sb_jack_destroy.argtypes = [ctypes.c_void_p]
            lib.sb_jack_destroy.restype = None
            lib.sb_jack_close_probe.argtypes = []
            lib.sb_jack_close_probe.restype = None
            lib.sb_jack_get_graph_epoch.argtypes = []
            lib.sb_jack_get_graph_epoch.restype = ctypes.c_uint64
            lib.sb_jack_query_graph.argtypes = [
                ctypes.c_char_p, ctypes.c_char_p,
                ctypes.c_char_p, ctypes.c_size_t,
                ctypes.POINTER(ctypes.c_int),
            ]
            lib.sb_jack_query_graph.restype = ctypes.c_int
            lib.sb_jack_native_link.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_int]
            lib.sb_jack_native_link.restype = ctypes.c_int
            lib.sb_jack_hub_set_eq_bank.argtypes = [
                ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                ctypes.c_double, ctypes.c_double, ctypes.c_int,
                ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_double),
                ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_double),
            ]
            lib.sb_jack_hub_set_eq_bank.restype = None
            lib.sb_jack_hub_set_voice_ctrl.argtypes = [
                ctypes.c_void_p,
                ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int),
                ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_float),
                ctypes.c_int,
                ctypes.c_int, ctypes.c_float, ctypes.c_float,
                ctypes.c_float, ctypes.c_float,
                ctypes.c_int, ctypes.c_int, ctypes.c_int,
            ]
            lib.sb_jack_hub_set_voice_ctrl.restype = None
            lib.sb_jack_hub_get_peaks.argtypes = [
                ctypes.c_void_p,
                ctypes.POINTER(ctypes.c_float),
                ctypes.POINTER(ctypes.c_float),
                ctypes.POINTER(ctypes.c_float),
            ]
            lib.sb_jack_hub_get_peaks.restype = None
            lib.sb_jack_hub_get_eq_states.argtypes = [
                ctypes.c_void_p,
                ctypes.POINTER(ctypes.c_int),
            ]
            lib.sb_jack_hub_get_eq_states.restype = None
            lib.sb_jack_hub_set_limiter.argtypes = [
                ctypes.c_void_p, ctypes.c_int,
                ctypes.c_int, ctypes.c_int, ctypes.c_int,
                ctypes.c_float, ctypes.c_float, ctypes.c_float,
                ctypes.c_float, ctypes.c_float, ctypes.c_float,
                ctypes.c_int,
            ]
            lib.sb_jack_hub_set_limiter.restype = None
            lib.sb_jack_hub_get_lim_gr.argtypes = [ctypes.c_void_p]
            lib.sb_jack_hub_get_lim_gr.restype = ctypes.c_float
            lib.sb_jack_hub_create.argtypes = [ctypes.c_char_p, ctypes.c_char_p]
            lib.sb_jack_hub_create.restype = ctypes.c_void_p
            lib.sb_jack_hub_is_alive.argtypes = [ctypes.c_void_p]
            lib.sb_jack_hub_is_alive.restype = ctypes.c_int
            lib.sb_jack_hub_destroy.argtypes = [ctypes.c_void_p]
            lib.sb_jack_hub_destroy.restype = None
            _HELPER_LIB = lib
            return lib

        except OSError:
            return None


def is_native_libjack_available() -> bool:
    return (_find_libjack_path() is not None) and (_get_c_helper() is not None)


_CACHED_GRAPH_EPOCH: int = -1
_CACHED_GRAPH_DATA = None


def close_native_jack_probe() -> None:
    global _CACHED_GRAPH_EPOCH, _CACHED_GRAPH_DATA
    _CACHED_GRAPH_EPOCH = -1
    _CACHED_GRAPH_DATA = None
    helper = _HELPER_LIB
    if helper is not None:
        try:
            helper.sb_jack_close_probe()
        except Exception:
            pass


def get_native_jack_graph_epoch() -> int:
    helper = _get_c_helper()
    if helper is None:
        return 0
    return int(helper.sb_jack_get_graph_epoch())


def native_jack_link(src: str, dst: str, connect: bool = True) -> Optional[bool]:
    helper = _get_c_helper()
    if helper is None:
        return None
    if _CACHED_GRAPH_DATA is None:
        query_native_jack_graph()
    rc = int(helper.sb_jack_native_link(src.encode("utf-8"), dst.encode("utf-8"), 1 if connect else 0))
    if rc == 0:
        return True
    return None

def query_native_jack_graph(force: bool = False):
    """Restituisce lo snapshot del grafo JACK; rilegge le porte solo se è arrivato un evento callback."""
    global _CACHED_GRAPH_EPOCH, _CACHED_GRAPH_DATA
    lib_path = _find_libjack_path()
    helper = _get_c_helper()
    if not lib_path or helper is None:
        return None
    cur_epoch = int(helper.sb_jack_get_graph_epoch())
    if not force and _CACHED_GRAPH_DATA is not None and cur_epoch == _CACHED_GRAPH_EPOCH and cur_epoch > 1:
        return _CACHED_GRAPH_DATA

    buf_sz = 131072
    sr_out = ctypes.c_int(0)
    probe_name_b = f"SonoBeam_Probe_{os.getpid()}".encode("utf-8")
    lib_path_b = lib_path.encode("utf-8")
    rc = -1
    buf = ctypes.create_string_buffer(buf_sz)

    for _ in range(3):
        rc = int(helper.sb_jack_query_graph(
            lib_path_b,
            probe_name_b,
            buf,
            buf_sz,
            ctypes.byref(sr_out),
        ))
        if rc == -2:
            req_sz = int(sr_out.value) + 4096
            if req_sz <= buf_sz or req_sz > 4194304:
                break
            buf_sz = req_sz
            buf = ctypes.create_string_buffer(buf_sz)
            sr_out = ctypes.c_int(0)
        else:
            break

    if rc != 0:
        _CACHED_GRAPH_DATA = None
        _CACHED_GRAPH_EPOCH = -1
        return None

    raw = buf.value.decode("utf-8", errors="ignore")
    out_ports: List[str] = []
    in_ports: List[str] = []
    phys_out_ports: List[str] = []
    links = set()
    for line in raw.splitlines():
        parts = line.split("\t")
        if len(parts) >= 3 and parts[0] == "P":
            is_phys = (len(parts) >= 4 and parts[3] == "1")
            if parts[1] == "O":
                out_ports.append(parts[2])
                if is_phys:
                    phys_out_ports.append(parts[2])
            elif parts[1] == "I":
                in_ports.append(parts[2])
        elif len(parts) == 3 and parts[0] == "L":
            links.add((parts[1], parts[2]))
            links.add((parts[2], parts[1]))
    _CACHED_GRAPH_DATA = (raw, out_ports, in_ports, links, int(sr_out.value), phys_out_ports)
    _CACHED_GRAPH_EPOCH = int(helper.sb_jack_get_graph_epoch())
    return _CACHED_GRAPH_DATA


def get_physical_jack_capture_ports() -> List[str]:
    """Restituisce tutte le porte hardware fisiche di ingresso microfono (JACK_PORT_IS_PHYSICAL) su qualsiasi OS."""
    snap = query_native_jack_graph()
    if snap is not None and len(snap) >= 6:
        return list(snap[5])
    return []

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
        if self.target_stdin is None:
            return
        try:
            fd = self.target_stdin.fileno()
        except (OSError, ValueError):
            return
        while not self._closed and self._ctx:
            got = int(self._helper.sb_jack_read_wait(ctypes.c_void_p(self._ctx), buf, max_floats, 40))
            if self._closed:
                break
            if got > 0:
                raw = ctypes.string_at(buf, got * 4)
                view = memoryview(raw)
                offset = 0
                total = len(raw)
                while offset < total and not self._closed:
                    try:
                        written = os.write(fd, view[offset:])
                        if written <= 0:
                            self._closed = True
                            break
                        offset += written
                    except (OSError, ValueError):
                        self._closed = True
                        break

    def close(self) -> None:
        with self._lock:
            if self._closed and not self._ctx:
                return
            self._closed = True
            ctx = self._ctx
            self._ctx = 0
        # 1. Chiude subito il fd della pipe per sbloccare istantaneamente os.write() nel pump thread
        if self.target_stdin is not None:
            try:
                fd = self.target_stdin.fileno()
                os.close(fd)
            except (OSError, ValueError):
                pass
            try:
                self.target_stdin.close()
            except (OSError, ValueError):
                pass
        # 2. Disattiva e distrugge il client JACK in background per non bloccare mai la GUI (BSD/Linux)
        def _bg_destroy() -> None:
            if ctx:
                try:
                    self._helper.sb_jack_stop_client(ctypes.c_void_p(ctx))
                except Exception:
                    pass
            if self._pump_thread.is_alive() and threading.current_thread() is not self._pump_thread:
                self._pump_thread.join(timeout=1.0)
            if ctx:
                try:
                    self._helper.sb_jack_destroy(ctypes.c_void_p(ctx))
                except Exception:
                    pass

        threading.Thread(target=_bg_destroy, daemon=True).start()

_HUB_HANDLE: int = 0
_HUB_LOCK = threading.Lock()


def ensure_persistent_jack_hub(hub_name: str = "SonoBeam_Hub") -> bool:
    """Attiva o verifica il patchbay multi-porta persistente SonoBeam_Hub in C senza mai ricrearlo se già attivo."""
    global _HUB_HANDLE
    lib_path = _find_libjack_path()
    helper = _get_c_helper()
    if not lib_path or helper is None:
        return False
    with _HUB_LOCK:
        if _HUB_HANDLE:
            if int(helper.sb_jack_hub_is_alive(ctypes.c_void_p(_HUB_HANDLE))) == 1:
                return True
            helper.sb_jack_hub_destroy(ctypes.c_void_p(_HUB_HANDLE))
            _HUB_HANDLE = 0
        snap = query_native_jack_graph()
        if snap is not None and f"{hub_name}:broadcast_out_1" in snap[0]:
            return True
        ptr = helper.sb_jack_hub_create(lib_path.encode("utf-8"), hub_name.encode("utf-8"))
        if ptr:
            _HUB_HANDLE = int(ptr)
            return True
    return False

def update_hub_eq_bank(
    bank_id: int,
    bypass: bool,
    mode: int,
    preamp_lin: float,
    out_gain_lin: float,
    limiter_enable: bool,
    en0: List[int],
    coeffs0: List[float],
    en1: List[int],
    coeffs1: List[float],
) -> bool:
    """Aggiorna a latenza zero i coefficienti biquad 64-bit del banco EQ nella SHM dell'Hub C."""
    helper = _get_c_helper()
    if helper is None:
        return False
    c_en0 = (ctypes.c_int * 32)(*[int(x) for x in en0[:32]])
    c_en1 = (ctypes.c_int * 32)(*[int(x) for x in en1[:32]])
    c_c0 = (ctypes.c_double * 160)(*[float(x) for x in coeffs0[:160]])
    c_c1 = (ctypes.c_double * 160)(*[float(x) for x in coeffs1[:160]])
    helper.sb_jack_hub_set_eq_bank(
        None,
        int(bank_id),
        1 if bypass else 0,
        int(mode),
        float(preamp_lin),
        float(out_gain_lin),
        1 if limiter_enable else 0,
        c_en0,
        c_c0,
        c_en1,
        c_c1,
    )
    return True


def update_hub_voice_ctrl(
    mic_actives: List[bool],
    mic_off_airs: List[bool],
    mic_is_minus: List[bool],
    mic_gains_lin: List[float],
    global_off_air: bool,
    duck_enable: bool,
    duck_thresh_lin: float,
    duck_range_lin: float,
    duck_att_coeff: float,
    duck_rel_coeff: float,
    monitor_enable: bool,
    monitor_exclude_voice: bool,
    monitor_post_master: bool = False,
) -> bool:
    """Aggiorna a latenza zero i 4 canali voce, fuori onda, mix-minus e ducking nell'Hub C."""
    helper = _get_c_helper()
    if helper is None:
        return False
    act_arr = (ctypes.c_int * 4)(*[1 if (i < len(mic_actives) and mic_actives[i]) else 0 for i in range(4)])
    off_arr = (ctypes.c_int * 4)(*[1 if (i < len(mic_off_airs) and mic_off_airs[i]) else 0 for i in range(4)])
    min_arr = (ctypes.c_int * 4)(*[1 if (i < len(mic_is_minus) and mic_is_minus[i]) else 0 for i in range(4)])
    gn_arr = (ctypes.c_float * 4)(*[float(mic_gains_lin[i]) if i < len(mic_gains_lin) else 1.0 for i in range(4)])
    helper.sb_jack_hub_set_voice_ctrl(
        None,
        act_arr,
        off_arr,
        min_arr,
        gn_arr,
        1 if global_off_air else 0,
        1 if duck_enable else 0,
        float(duck_thresh_lin),
        float(duck_range_lin),
        float(duck_att_coeff),
        float(duck_rel_coeff),
        1 if monitor_enable else 0,
        1 if monitor_exclude_voice else 0,
        1 if monitor_post_master else 0,
    )
    return True

def get_hub_peaks_db() -> Tuple[float, float, float]:
    """Legge i picchi istantanei (music_L_dB, music_R_dB, voice_dB) calcolati in C dall'Hub."""
    import math as _math
    helper = _get_c_helper()
    if helper is None:
        return -96.0, -96.0, -60.0
    ml = ctypes.c_float(0.0)
    mr = ctypes.c_float(0.0)
    mv = ctypes.c_float(0.0)
    helper.sb_jack_hub_get_peaks(None, ctypes.byref(ml), ctypes.byref(mr), ctypes.byref(mv))
    def _lin_to_db(v: float, floor: float) -> float:
        return floor if v <= 1e-5 else max(floor, min(6.0, 20.0 * _math.log10(v)))
    return _lin_to_db(ml.value, -96.0), _lin_to_db(mr.value, -96.0), _lin_to_db(mv.value, -60.0)


def get_hub_eq_states() -> List[bool]:
    """Restituisce lo stato reale [music, mic1, mic2, jingle, mic3, mic4] dalla SHM dell'Hub C."""
    helper = _get_c_helper()
    if helper is None:
        return [False] * 6
    arr = (ctypes.c_int * 6)()
    helper.sb_jack_hub_get_eq_states(None, arr)
    return [bool(arr[i]) for i in range(6)]


def update_hub_limiter(
    enable: bool,
    route_music: bool,
    route_jingle: bool,
    route_voice: bool,
    drive_db: float,
    thresh_db: float,
    ceiling_db: float,
    lookahead_ms: float,
    hold_ms: float,
    release_ms: float,
    soft_clip: bool = True,
) -> bool:
    """Aggiorna a latenza zero il Limiter parametrico e il routing sorgenti nell'Hub C."""
    helper = _get_c_helper()
    if helper is None:
        return False
    drv_lin = 10.0 ** (max(-12.0, min(18.0, float(drive_db))) / 20.0)
    th_lin = 10.0 ** (max(-30.0, min(0.0, float(thresh_db))) / 20.0)
    ceil_lin = 10.0 ** (max(-12.0, min(-0.1, float(ceiling_db))) / 20.0)
    la_ms = max(0.1, min(10.0, float(lookahead_ms)))
    hd_ms = max(0.0, min(100.0, float(hold_ms)))
    rl_ms = max(5.0, min(1000.0, float(release_ms)))
    helper.sb_jack_hub_set_limiter(
        None,
        1 if enable else 0,
        1 if route_music else 0,
        1 if route_jingle else 0,
        1 if route_voice else 0,
        float(drv_lin),
        float(th_lin),
        float(ceil_lin),
        float(la_ms),
        float(hd_ms),
        float(rl_ms),
        1 if soft_clip else 0,
    )
    return True


def get_hub_limiter_gr_db() -> float:
    """Restituisce l'attenuazione istantanea (Gain Reduction in dB, <= 0.0) applicata dal Limiter."""
    import math as _math
    helper = _get_c_helper()
    if helper is None:
        return 0.0
    gr_lin = float(helper.sb_jack_hub_get_lim_gr(None))
    if gr_lin >= 0.9999:
        return 0.0
    if gr_lin <= 1e-4:
        return -60.0
    return max(-60.0, min(0.0, 20.0 * _math.log10(gr_lin)))


def stop_persistent_jack_hub() -> None:

    """Chiude l'istanza locale di SonoBeam_Hub se avviata da questo processo."""
    global _HUB_HANDLE
    helper = _get_c_helper()
    with _HUB_LOCK:
        ptr = _HUB_HANDLE
        _HUB_HANDLE = 0
    if ptr and helper is not None:
        helper.sb_jack_hub_destroy(ctypes.c_void_p(ptr))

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

        self._out_channels = max(1, len(out_names))
        self._helper, self._ctx, self.sample_rate = _open_c_ctx(self.client_name, in_names, out_names)
        self._in_thread = threading.Thread(target=self._in_loop, daemon=True)
        self._out_thread = threading.Thread(target=self._out_loop, daemon=True)
        self._in_thread.start()
        self._out_thread.start()

    def set_out_gain(self, gain: float) -> None:
        if not self._closed and self._ctx:
            self._helper.sb_jack_set_out_gain(ctypes.c_void_p(self._ctx), ctypes.c_float(gain))

    def _in_loop(self) -> None:

        max_floats = 4096
        buf = (ctypes.c_float * max_floats)()
        if self.proc.stdin is None:
            return
        try:
            fd = self.proc.stdin.fileno()
        except (OSError, ValueError):
            return
        while not self._closed and self._ctx:
            got = int(self._helper.sb_jack_read_wait(ctypes.c_void_p(self._ctx), buf, max_floats, 40))
            if self._closed:
                break
            if got > 0:
                raw = ctypes.string_at(buf, got * 4)
                view = memoryview(raw)
                offset = 0
                total = len(raw)
                while offset < total and not self._closed:
                    try:
                        written = os.write(fd, view[offset:])
                        if written <= 0:
                            return
                        offset += written
                    except (OSError, ValueError):
                        return

    def _flush_pending_zero_copy(self, pending: bytearray, frame_bytes: int) -> None:
        n_frames = len(pending) // frame_bytes
        n_floats = n_frames * self._out_channels
        if n_floats <= 0:
            return
        mv = memoryview(pending)
        try:
            arr = (ctypes.c_float * n_floats).from_buffer(mv)
            written = int(self._helper.sb_jack_write(ctypes.c_void_p(self._ctx), arr, n_floats))
            del arr
        finally:
            mv.release()
        written_aligned = written - (written % self._out_channels)
        if written_aligned > 0:
            del pending[: written_aligned * 4]

    def _out_loop(self) -> None:
        pending = bytearray()
        frame_bytes = self._out_channels * 4
        max_pending_bytes = max(32768, (self.sample_rate // 6) * frame_bytes)
        max_pending_bytes -= (max_pending_bytes % frame_bytes)
        if self.proc.stdout is None:
            return
        try:
            fd = self.proc.stdout.fileno()
            os.set_blocking(fd, False)
        except (OSError, ValueError):
            return
        while not self._closed and self._ctx:
            try:
                rlist, _, _ = select.select([fd], [], [], 0.02)
                if not rlist:
                    if pending:
                        self._flush_pending_zero_copy(pending, frame_bytes)
                    continue
                chunk = os.read(fd, 16384)
                if not chunk:
                    break
                pending.extend(chunk)
                if len(pending) > max_pending_bytes:
                    excess = len(pending) - max_pending_bytes
                    trim = excess - (excess % frame_bytes)
                    if trim > 0:
                        del pending[:trim]
                self._flush_pending_zero_copy(pending, frame_bytes)
            except (BlockingIOError, OSError, ValueError):
                if self._closed:
                    break
                time.sleep(0.005)

    def close(self) -> None:
        with self._lock:
            if self._closed and not self._ctx:
                return
            self._closed = True
            ctx = self._ctx
            self._ctx = 0
        # 1. Chiude subito i fd raw di stdin/stdout per sbloccare istantaneamente os.write/os.read
        for pipe_obj in (self.proc.stdin, self.proc.stdout):
            if pipe_obj is not None:
                try:
                    os.close(pipe_obj.fileno())
                except (OSError, ValueError):
                    pass
                try:
                    pipe_obj.close()
                except (OSError, ValueError):
                    pass
        # 2. Disattiva e distrugge il client JACK in background per non bloccare mai la GUI (BSD/Linux)
        def _bg_destroy() -> None:
            if ctx:
                try:
                    self._helper.sb_jack_stop_client(ctypes.c_void_p(ctx))
                except Exception:
                    pass
            cur_th = threading.current_thread()
            for th in (self._in_thread, self._out_thread):
                if th.is_alive() and cur_th is not th:
                    th.join(timeout=1.0)
            if ctx:
                try:
                    self._helper.sb_jack_destroy(ctypes.c_void_p(ctx))
                except Exception:
                    pass

        threading.Thread(target=_bg_destroy, daemon=True).start()


