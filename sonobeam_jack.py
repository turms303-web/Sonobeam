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
            if (pthread_mutex_trylock(&ctx->wake_mtx) == 0) {
                pthread_cond_signal(&ctx->wake_cond);
                pthread_mutex_unlock(&ctx->wake_mtx);
            }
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
    if (!ctx || !ctx->running || !ctx->in_ring || max_floats == 0) return 0;
    size_t cap = ctx->in_cap;
    size_t w = ctx->in_w;
    size_t r = ctx->in_r;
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
        if (ctx->running && ctx->in_w == ctx->in_r) {
            pthread_cond_timedwait(&ctx->wake_cond, &ctx->wake_mtx, &ts);
        }
        pthread_mutex_unlock(&ctx->wake_mtx);
        if (!ctx->running) return 0;
        w = ctx->in_w;
        r = ctx->in_r;
        avail = (w >= r) ? (w - r) : (cap - r + w);
    }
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
    if (ports) {
        for (size_t i = 0; ports[i] != NULL && pos + 64 < out_buf_sz; i++) {
            jack_port_t *jp = g_p_by_name(g_probe_cli, ports[i]);
            if (!jp) continue;
            int fl = g_p_flags(jp);
            char dir = (fl & JACK_PORT_IS_OUTPUT) ? 'O' : ((fl & JACK_PORT_IS_INPUT) ? 'I' : '?');
            int n = snprintf(out_buf + pos, out_buf_sz - pos, "P\t%c\t%s\n", dir, ports[i]);
            if (n > 0) pos += (size_t)n;
            if (dir == 'O') {
                const char **cs = g_p_conns(g_probe_cli, jp);
                if (cs) {
                    for (size_t j = 0; cs[j] != NULL && pos + 64 < out_buf_sz; j++) {
                        int m = snprintf(out_buf + pos, out_buf_sz - pos, "L\t%s\t%s\n", ports[i], cs[j]);
                        if (m > 0) pos += (size_t)m;
                    }
                    if (g_p_free) g_p_free((void *)cs);
                }
            }
        }
        if (g_p_free) g_p_free((void *)ports);
    }

    pthread_mutex_unlock(&g_probe_mtx);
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

typedef struct sb_hub_ctx {

    void *dl_handle;
    fn_client_open p_open;
    fn_client_close p_close;
    fn_set_process_cb p_set_cb;
    fn_port_register p_reg;
    fn_port_get_buffer p_buf;
    fn_activate p_act;
    fn_deactivate p_deact;
    jack_client_t *client;
    jack_port_t *in_ports[6];
    jack_port_t *out_ports[6];
    volatile int running;
    volatile int server_gone;
} sb_hub_ctx_t;

static void on_hub_shutdown(void *arg) {
    sb_hub_ctx_t *h = (sb_hub_ctx_t *)arg;
    if (!h) return;
    h->server_gone = 1;
    h->running = 0;
}

static int rt_hub_process_cb(jack_nframes_t nframes, void *arg) {
    sb_hub_ctx_t *h = (sb_hub_ctx_t *)arg;
    if (!h || !h->running || nframes == 0) return 0;

    const float *in_b[6];
    float *out_b[6];
    for (int i = 0; i < 6; i++) {
        in_b[i] = h->in_ports[i] ? (const float *)h->p_buf(h->in_ports[i], nframes) : NULL;
        out_b[i] = h->out_ports[i] ? (float *)h->p_buf(h->out_ports[i], nframes) : NULL;
    }

    for (jack_nframes_t s = 0; s < nframes; s++) {
        float v_m1 = in_b[0] ? in_b[0][s] : 0.0f;
        float v_m2 = in_b[1] ? in_b[1][s] : 0.0f;
        float v_a1 = in_b[2] ? in_b[2][s] : 0.0f;
        float v_a2 = in_b[3] ? in_b[3][s] : 0.0f;
        float v_x1 = in_b[4] ? in_b[4][s] : 0.0f;
        float v_x2 = in_b[5] ? in_b[5][s] : 0.0f;

        if (out_b[0]) out_b[0][s] = v_m1;
        if (out_b[1]) out_b[1][s] = v_m2;
        if (out_b[2]) out_b[2][s] = v_a1;
        if (out_b[3]) out_b[3][s] = v_a2;
        if (out_b[4]) out_b[4][s] = v_m1 + v_a1 + v_x1;
        if (out_b[5]) out_b[5][s] = v_m2 + v_a2 + v_x2;
    }
    return 0;
}

void *sb_jack_hub_create(const char *lib_path, const char *client_name) {
    void *dl = dlopen(lib_path, RTLD_NOW | RTLD_LOCAL);
    if (!dl) return NULL;
    sb_hub_ctx_t *h = (sb_hub_ctx_t *)calloc(1, sizeof(sb_hub_ctx_t));
    if (!h) { dlclose(dl); return NULL; }
    h->dl_handle = dl;
    h->p_open  = (fn_client_open)dlsym(dl, "jack_client_open");
    h->p_close = (fn_client_close)dlsym(dl, "jack_client_close");
    h->p_set_cb= (fn_set_process_cb)dlsym(dl, "jack_set_process_callback");
    h->p_reg   = (fn_port_register)dlsym(dl, "jack_port_register");
    h->p_buf   = (fn_port_get_buffer)dlsym(dl, "jack_port_get_buffer");
    h->p_act   = (fn_activate)dlsym(dl, "jack_activate");
    h->p_deact = (fn_deactivate)dlsym(dl, "jack_deactivate");
    if (!h->p_open || !h->p_close || !h->p_set_cb || !h->p_reg || !h->p_buf || !h->p_act || !h->p_deact) {
        dlclose(dl); free(h); return NULL;
    }
    int status = 0;
    h->client = h->p_open(client_name, JACK_NO_START_SERVER, &status);
    if (!h->client) { dlclose(dl); free(h); return NULL; }

    const char *in_names[6]  = {"music_in_1", "music_in_2", "aux_in_1", "aux_in_2", "ext_in_1", "ext_in_2"};
    const char *out_names[6] = {"music_out_1", "music_out_2", "aux_out_1", "aux_out_2", "mix_out_1", "mix_out_2"};
    for (int i = 0; i < 6; i++) {
        h->in_ports[i] = h->p_reg(h->client, in_names[i], JACK_DEFAULT_AUDIO_TYPE, JACK_PORT_IS_INPUT, 0);
        h->out_ports[i] = h->p_reg(h->client, out_names[i], JACK_DEFAULT_AUDIO_TYPE, JACK_PORT_IS_OUTPUT, 0);
        if (!h->in_ports[i] || !h->out_ports[i]) {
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
                cmd = [cc, "-O2", "-shared", "-fPIC", "-pthread", c_path, "-o", tmp_so, "-ldl"]
                res = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10.0, check=False)
                if res.returncode != 0:
                    cmd_no_dl = [cc, "-O2", "-shared", "-fPIC", "-pthread", c_path, "-o", tmp_so]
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
            lib.sb_jack_read_wait.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_float), ctypes.c_size_t, ctypes.c_int]
            lib.sb_jack_read_wait.restype = ctypes.c_size_t
            lib.sb_jack_write.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_float), ctypes.c_size_t]
            lib.sb_jack_write.restype = ctypes.c_size_t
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
            lib.sb_jack_hub_create.argtypes = [ctypes.c_char_p, ctypes.c_char_p]
            lib.sb_jack_hub_create.restype = ctypes.c_void_p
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

    buf = ctypes.create_string_buffer(65536)
    sr_out = ctypes.c_int(0)
    rc = int(helper.sb_jack_query_graph(
        lib_path.encode("utf-8"),
        f"SonoBeam_Probe_{os.getpid()}".encode("utf-8"),
        buf,
        len(buf),
        ctypes.byref(sr_out),
    ))
    if rc != 0:
        _CACHED_GRAPH_DATA = None
        _CACHED_GRAPH_EPOCH = -1
        return None
    raw = buf.value.decode("utf-8", errors="ignore")
    out_ports: List[str] = []
    in_ports: List[str] = []
    links = set()
    for line in raw.splitlines():
        parts = line.split("\t")
        if len(parts) == 3 and parts[0] == "P":
            if parts[1] == "O":
                out_ports.append(parts[2])
            elif parts[1] == "I":
                in_ports.append(parts[2])
        elif len(parts) == 3 and parts[0] == "L":
            links.add((parts[1], parts[2]))
            links.add((parts[2], parts[1]))
    _CACHED_GRAPH_DATA = (raw, out_ports, in_ports, links, int(sr_out.value))
    _CACHED_GRAPH_EPOCH = int(helper.sb_jack_get_graph_epoch())
    return _CACHED_GRAPH_DATA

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
            os.set_blocking(fd, False)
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
                        _, wlist, _ = select.select([], [fd], [], 0.02)
                        if not wlist:
                            continue
                        written = os.write(fd, view[offset:])
                        if written <= 0:
                            self._closed = True
                            break
                        offset += written
                    except BlockingIOError:
                        continue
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
        # 1. Disattiva subito client JACK e chiude la pipe per sbloccare istantaneamente os.write()
        if ctx:
            self._helper.sb_jack_stop_client(ctypes.c_void_p(ctx))
        if self.target_stdin is not None:
            try:
                self.target_stdin.close()
            except (OSError, ValueError):
                pass
        # 2. Attende uscita pulita del thread prima di liberare i ring buffer
        if self._pump_thread.is_alive() and threading.current_thread() is not self._pump_thread:
            self._pump_thread.join(timeout=1.0)
        if ctx:
            self._helper.sb_jack_destroy(ctypes.c_void_p(ctx))

_HUB_HANDLE: int = 0
_HUB_LOCK = threading.Lock()


def ensure_persistent_jack_hub(hub_name: str = "SonoBeam_Hub") -> bool:
    """Attiva o verifica il patchbay multi-porta persistente SonoBeam_Hub in C (auto-ripristino al riavvio server)."""
    global _HUB_HANDLE
    snap = query_native_jack_graph()
    if snap is not None and f"{hub_name}:mix_out_1" in snap[0]:
        return True
    lib_path = _find_libjack_path()
    helper = _get_c_helper()
    if not lib_path or helper is None:
        return False
    with _HUB_LOCK:
        if _HUB_HANDLE:
            helper.sb_jack_hub_destroy(ctypes.c_void_p(_HUB_HANDLE))
            _HUB_HANDLE = 0
        ptr = helper.sb_jack_hub_create(lib_path.encode("utf-8"), hub_name.encode("utf-8"))
        if ptr:
            _HUB_HANDLE = int(ptr)
            return True
    return False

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

    def _in_loop(self) -> None:
        max_floats = 4096
        buf = (ctypes.c_float * max_floats)()
        if self.proc.stdin is None:
            return
        try:
            fd = self.proc.stdin.fileno()
            os.set_blocking(fd, False)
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
                        _, wlist, _ = select.select([], [fd], [], 0.02)
                        if not wlist:
                            continue
                        written = os.write(fd, view[offset:])
                        if written <= 0:
                            return
                        offset += written
                    except BlockingIOError:
                        continue
                    except (OSError, ValueError):
                        return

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
                        n_frames = len(pending) // frame_bytes
                        n_floats = n_frames * self._out_channels
                        if n_floats > 0:
                            raw_slice = bytes(pending[: n_floats * 4])
                            arr = (ctypes.c_float * n_floats).from_buffer_copy(raw_slice)
                            written = int(self._helper.sb_jack_write(ctypes.c_void_p(self._ctx), arr, n_floats))
                            written_aligned = written - (written % self._out_channels)
                            if written_aligned > 0:
                                del pending[: written_aligned * 4]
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
                n_frames = len(pending) // frame_bytes
                n_floats = n_frames * self._out_channels
                if n_floats > 0:
                    raw_slice = bytes(pending[: n_floats * 4])
                    arr = (ctypes.c_float * n_floats).from_buffer_copy(raw_slice)
                    written = int(self._helper.sb_jack_write(ctypes.c_void_p(self._ctx), arr, n_floats))
                    written_aligned = written - (written % self._out_channels)
                    if written_aligned > 0:
                        del pending[: written_aligned * 4]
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
        # 1. Disattiva subito client JACK e chiude stdin/stdout per sbloccare os.write/os.read
        if ctx:
            self._helper.sb_jack_stop_client(ctypes.c_void_p(ctx))
        for pipe_obj in (self.proc.stdin, self.proc.stdout):
            if pipe_obj is not None:
                try:
                    pipe_obj.close()
                except (OSError, ValueError):
                    pass
        # 2. Attende uscita pulita dei thread prima di liberare memoria
        for th in (self._in_thread, self._out_thread):
            if th.is_alive() and threading.current_thread() is not th:
                th.join(timeout=1.0)
        if ctx:
            self._helper.sb_jack_destroy(ctypes.c_void_p(ctx))

