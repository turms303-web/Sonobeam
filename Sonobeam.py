#!/usr/bin/env python3
"""
Sonobeam.py - Broadcast encoder in Python per NetBSD 11.1
Compatibile con player ICY/Ogg (es. Strawberry): invia titoli brano in tempo reale,
gestisce Content-Type corretti e permette di configurare la qualità per codec/protocollo.
"""

import argparse
import base64
from collections import deque
from dataclasses import asdict, dataclass, field
import json
import math
import os
import re
import select
import shutil
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
from typing import Any, Deque, Dict, List, Optional, Tuple
import urllib.parse

RUNNING = True

# Percorsi di configurazione in stile Aggro Fortezza per NetBSD
BASE_CONFIG_DIR = os.path.expanduser("~/.config/sonobeam")
PRESETS_DIR = os.path.join(BASE_CONFIG_DIR, "presets.d")
CONFIG_PATH = os.path.join(BASE_CONFIG_DIR, "sonobeam.conf")
BACKUP_PATH = os.path.join(BASE_CONFIG_DIR, "sonobeam.conf.bak")
INIT_MARKER_PATH = os.path.join(BASE_CONFIG_DIR, ".sonobeam-initialized")
PAD_ACTIVE_PATH = os.path.join(BASE_CONFIG_DIR, "10-pad-loopback.conf")
PAD_DISABLED_PATH = os.path.join(BASE_CONFIG_DIR, "10-pad-loopback.disable")


def handle_sig(signum, frame):
    global RUNNING
    RUNNING = False


def remove_if_exists(path: str) -> None:
    if os.path.lexists(path):
        os.remove(path)


def is_pad_loopback_active() -> bool:
    return os.path.exists(PAD_ACTIVE_PATH)


def generate_pad_loopback_content(pad_dev: str = "/dev/pad0", sample_rate: int = 48000, channels: int = 2) -> str:
    data = {
        "description": "SonoBeam Virtual Loopback (NetBSD pad)",
        "device": pad_dev,
        "sample_rate": int(sample_rate),
        "channels": int(channels),
        "precision": 16,
        "encoding": "slinear_le",
    }
    return json.dumps(data, indent=2, ensure_ascii=False) + "\n"

@dataclass
class ProtocolQualityConfig:
    """Qualità e parametri specifici per ciascun protocollo di streaming."""
    icecast_bitrate_kbps: int = 128
    icecast_vbr_quality: float = 4.0
    icecast_use_vbr: bool = False
    shoutcast_bitrate_kbps: int = 128
    shoutcast_vbr_quality: float = 4.0
    shoutcast_use_vbr: bool = False


@dataclass
class ServerConfig:
    name: str = "NetBSD Strawberry Radio"
    genre: str = "Live"
    url: str = "https://netbsd.org"
    proto: str = "icecast"  # "icecast" | "shoutcast"
    host: str = "127.0.0.1"
    port: int = 8000
    mount: str = "/live.opus"
    user: str = "source"
    password: str = "hackme"
    public: bool = False
    quality: ProtocolQualityConfig = field(default_factory=ProtocolQualityConfig)


@dataclass
class BroadcastConfig:
    audio_dev: str = "/dev/audio"
    sample_rate: int = 48000
    channels: int = 2
    # Gerarchia qualitativa: 1. opus -> 2. vorbis -> 3. aac -> 4. mp3 -> 5. flac -> 6. wav
    codec: str = "opus"
    bitrate_kbps: int = 128

    # 1. Opus opzioni dettagliate (Priorità Massima)
    opus_mode: str = "vbr"            # "vbr" | "cbr" | "constrained_vbr"
    opus_bitrate_kbps: int = 128
    opus_frame_ms: str = "20"         # "2.5" | "5" | "10" | "20" | "40" | "60"
    opus_complexity: int = 10         # 0 .. 10
    opus_channels: int = 2
    # 2. Vorbis opzioni dettagliate (Seconda Scelta Lossy)
    vorbis_mode: str = "vbr"          # "vbr" | "cbr" | "abr"
    vorbis_q: float = 5.0             # -1.0 .. 10.0
    vorbis_bitrate_kbps: int = 160
    vorbis_channels: int = 2
    # 3. AAC opzioni dettagliate (Terza Scelta Lossy)
    aac_profile: str = "aac_lc"       # "aac_lc" | "he_aac" | "he_aac_v2"
    aac_rate_mode: str = "cbr"        # "cbr" | "vbr" | "abr"
    aac_bitrate_kbps: int = 128
    aac_vbr_q: int = 3                # 1 .. 5
    aac_stereo_mode: str = "stereo"   # "joint_stereo" | "stereo" | "mono"
    # 4. MP3 opzioni dettagliate (Quarta Scelta Lossy)
    mp3_mode: str = "cbr"             # "cbr" | "vbr" | "abr"
    mp3_bitrate_kbps: int = 192
    mp3_vbr_q: int = 2                # 0 .. 9
    mp3_stereo_mode: str = "joint_stereo"  # "joint_stereo" fino a 192k, "stereo" a 320k
    mp3_enc_quality: str = "standard" # "high" | "standard" | "fast"
    # 5. FLAC opzioni dettagliate (Quinto Livello Lossless)
    flac_level: int = 5               # 0 .. 8
    flac_rate: int = 48000
    flac_channels: int = 2
    # 6. WAV opzioni dettagliate (Sesto Livello PCM Non Compresso)
    wav_sample_fmt: str = "pcm_s16le" # "pcm_s16le" | "pcm_s24le" | "pcm_f32le"
    wav_rate: int = 48000
    wav_channels: int = 2
    # DSP, Resampler libsoxr & Dither (stile Aggro SPA)
    resample_disable: bool = True     # True = bit-perfect bypass se rate coincide
    resample_precision: int = 20      # 16 (veloce) .. 28 (VHQ master)
    resample_phase: str = "linear"    # "linear" | "minimum" (zero pre-ringing) | "intermediate"
    resample_cutoff: float = 0.0      # 0.00 = automatico, oppure 0.80 .. 0.99
    dither_method: str = "none"       # "none" | "rectangular" | "triangular" | "shibata" | "lipshitz"
    # Kernel NetBSD audioctl & Loopback pad(4)
    kernel_blk_ms: int = 20           # Dimensione blocco buffer kernel NetBSD in ms
    pad_device: str = "/dev/pad0"
    # Backend Cattura & JACK Audio Server (32-bit float + Ascolto Locale)
    capture_backend: str = "netbsd"   # "netbsd" (16-bit s16le) | "jack" (32-bit float f32le)
    jack_client_name: str = "SonoBeam_Capture"
    jack_driver: str = "sun"          # "sun" (hardware + ascolto locale) | "dummy" (regia silenziosa)
    jack_device: str = "/dev/audio"
    jack_period: int = 1024
    jack_nperiods: int = 2
    jack_auto_connect_source: bool = True
    jack_source_pattern: str = "strawberry|gst-launch|jackaudiosink"
    jack_local_monitor: bool = True
    jack_monitor_target: str = "system:playback"
    active_tx_tier: str = "custom"    # "custom" | "tx_96" | "tx_128" | "tx_192" | "tx_320"
    stereo_mode: str = "joint_stereo"
    input_gain_db: float = 0.0
    output_gain_db: float = 0.0
    auto_dbus: bool = True
    record_local: bool = False
    record_path: str = "broadcast_netbsd.opus"
    song_title: str = "Artista - Titolo Brano"

@dataclass
class VuMeterState:
    rms_db: List[float] = field(default_factory=lambda: [-96.0, -96.0])
    peak_db: List[float] = field(default_factory=lambda: [-96.0, -96.0])
    peak_hold_db: List[float] = field(default_factory=lambda: [-96.0, -96.0])
    hold_until: List[float] = field(default_factory=lambda: [0.0, 0.0])

CONTENT_TYPES: Dict[str, str] = {
    "aac": "audio/aacp",
    "mp3": "audio/mpeg",
    "vorbis": "audio/ogg",
    "opus": "audio/ogg",
    "flac": "audio/flac",
    "wav": "audio/x-wav",
}


def effective_output_params(cfg: BroadcastConfig) -> Tuple[int, int, int]:
    """Restituisce (out_rate, out_channels, effective_bitrate_kbps) effettivi dello stream codificato."""
    codec = cfg.codec.lower()
    out_rate = int(cfg.sample_rate)
    out_ch = int(cfg.channels)
    bitrate = int(cfg.bitrate_kbps)

    if codec == "opus":
        out_rate = 48000
        out_ch = int(cfg.opus_channels)
        bitrate = int(cfg.opus_bitrate_kbps)
    elif codec == "vorbis":
        out_ch = int(cfg.vorbis_channels)
        bitrate = int(cfg.vorbis_bitrate_kbps)
    elif codec == "aac":
        if cfg.aac_stereo_mode == "mono":
            out_ch = 1

        elif cfg.aac_profile == "he_aac_v2" or cfg.aac_stereo_mode in ("stereo", "joint_stereo"):
            out_ch = 2
        bitrate = int(cfg.aac_bitrate_kbps)
    elif codec == "mp3":
        out_ch = 1 if cfg.mp3_stereo_mode == "mono" else max(2, int(cfg.channels))
        bitrate = int(cfg.mp3_bitrate_kbps)

    elif codec == "flac":
        out_rate = int(cfg.flac_rate)
        out_ch = int(cfg.flac_channels)
        bitrate = max(1, (out_rate * out_ch * 16) // 2000)
    elif codec == "wav":
        out_rate = int(cfg.wav_rate)
        out_ch = int(cfg.wav_channels)
        bits = 32 if cfg.wav_sample_fmt == "pcm_f32le" else (24 if cfg.wav_sample_fmt == "pcm_s24le" else 16)
        bitrate = max(1, (out_rate * out_ch * bits) // 1000)

    return out_rate, out_ch, bitrate

def db_to_linear(db: float) -> float:
    return 10.0 ** (db / 20.0)


def linear_to_db(amp: float) -> float:
    if amp <= 1e-7:
        return -96.0
    val = 20.0 * math.log10(amp)
    return max(-96.0, val)


def apply_gain_pcm16(pcm_bytes: bytes, gain_db: float) -> bytes:
    if abs(gain_db) < 1e-6:
        return pcm_bytes
    gain = db_to_linear(gain_db)
    count = len(pcm_bytes) // 2
    samples = struct.unpack(f"<{count}h", pcm_bytes[: count * 2])
    out = []
    for s in samples:
        scaled = s * gain
        if scaled > 32767.0:
            scaled = 32767.0
        elif scaled < -32768.0:
            scaled = -32768.0
        out.append(int(round(scaled)))
    return struct.pack(f"<{count}h", *out)


def update_vu_meter(vu: VuMeterState, pcm_bytes: bytes, channels: int, fps: int = 0):
    count = len(pcm_bytes) // 2
    frames = count // max(1, channels)
    if frames <= 0:
        return
    samples = struct.unpack(f"<{frames * channels}h", pcm_bytes[: frames * channels * 2])

    now = time.monotonic()
    for ch in range(min(channels, 2)):
        ch_samples = [samples[f * channels + ch] / 32768.0 for f in range(frames)]
        rms_lin = math.sqrt(sum(x * x for x in ch_samples) / frames)
        peak_lin = max(abs(x) for x in ch_samples)

        vu.rms_db[ch] = linear_to_db(rms_lin)
        vu.peak_db[ch] = linear_to_db(peak_lin)

        decay_step = 12.0 / max(1, fps) if fps > 0 else 0.25
        if vu.peak_db[ch] >= vu.peak_hold_db[ch] or now >= vu.hold_until[ch]:
            vu.peak_hold_db[ch] = vu.peak_db[ch]
            vu.hold_until[ch] = now + 2.0
        else:
            vu.peak_hold_db[ch] = max(vu.peak_db[ch], vu.peak_hold_db[ch] - decay_step)


def apply_gain_f32(pcm_bytes: bytes, gain_db: float) -> bytes:
    """Applica il guadagno in virgola mobile a 64-bit su campioni 32-bit float (f32le)."""
    if abs(gain_db) < 1e-6:
        return pcm_bytes
    gain = db_to_linear(gain_db)
    count = len(pcm_bytes) // 4
    if count <= 0:
        return pcm_bytes
    samples = struct.unpack(f"<{count}f", pcm_bytes[: count * 4])
    out = []
    for s in samples:
        scaled = s * gain
        if scaled > 1.0:
            scaled = 1.0
        elif scaled < -1.0:
            scaled = -1.0
        out.append(scaled)
    return struct.pack(f"<{count}f", *out)


def update_vu_meter_f32(vu: VuMeterState, pcm_bytes: bytes, channels: int, fps: int = 0):
    """Calcola RMS e Peak Hold in virgola mobile a 64-bit su campioni 32-bit float (f32le)."""
    count = len(pcm_bytes) // 4
    frames = count // max(1, channels)
    if frames <= 0:
        return
    samples = struct.unpack(f"<{frames * channels}f", pcm_bytes[: frames * channels * 4])

    now = time.monotonic()
    for ch in range(min(channels, 2)):
        ch_samples = [float(samples[f * channels + ch]) for f in range(frames)]
        rms_lin = math.sqrt(sum(x * x for x in ch_samples) / frames)
        peak_lin = max(abs(x) for x in ch_samples)

        vu.rms_db[ch] = linear_to_db(rms_lin)
        vu.peak_db[ch] = linear_to_db(peak_lin)

        decay_step = 12.0 / max(1, fps) if fps > 0 else 0.25
        if vu.peak_db[ch] >= vu.peak_hold_db[ch] or now >= vu.hold_until[ch]:
            vu.peak_hold_db[ch] = vu.peak_db[ch]
            vu.hold_until[ch] = now + 2.0
        else:
            vu.peak_hold_db[ch] = max(vu.peak_db[ch], vu.peak_hold_db[ch] - decay_step)


def render_vu_bar(label: str, rms_db: float, peak_hold_db: float) -> str:

    width = 36
    norm = min(1.0, max(0.0, (rms_db + 60.0) / 60.0))
    filled = int(round(norm * width))

    hold_pos = int(round(((peak_hold_db + 60.0) / 60.0) * (width - 1)))
    hold_pos = min(width - 1, max(0, hold_pos))

    bar = []
    for i in range(width):
        if i == hold_pos and peak_hold_db > -59.0:
            bar.append("\033[1;37m|\033[0m")
        elif i < filled:
            if i < int(width * 0.70):
                bar.append("\033[32m#\033[0m")
            elif i < int(width * 0.88):
                bar.append("\033[33m#\033[0m")
            else:
                bar.append("\033[31m#\033[0m")
        else:
            bar.append(".")

    return f"  {label} [{''.join(bar)}] RMS {rms_db:6.1f} dB | PEAK {peak_hold_db:6.1f} dB"


def configure_netbsd_audio(audio_dev: str, sample_rate: int, channels: int, blk_ms: int = 20) -> bool:
    """Imposta formato record slinear_le 16-bit, rate e blk_ms su NetBSD se audioctl è disponibile."""
    audioctl_bin = shutil.which("audioctl")
    if not audioctl_bin:
        return False
    safe_blk = max(5, min(200, int(blk_ms)))
    cmd = [
        audioctl_bin,
        "-d",
        audio_dev,
        "-w",
        f"record.rate={int(sample_rate)}",
        f"record.channels={int(channels)}",
        "record.precision=16",
        "record.encoding=slinear_le",
        f"record.blk_ms={safe_blk}",
    ]
    try:
        res = subprocess.run(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=2.0,
            check=False,
        )
        if res.returncode != 0:
            # Fallback se il driver specifico non supporta record.blk_ms
            cmd_fallback = cmd[:-1]
            res = subprocess.run(
                cmd_fallback,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=2.0,
                check=False,
            )
        return res.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def read_netbsd_audio_status(audio_dev: str = "/dev/audio") -> str:
    """Legge lo stato live del kernel audio(4) tramite audioctl -a (equivalente pw-top)."""
    audioctl_bin = shutil.which("audioctl")
    if not audioctl_bin:
        return f"audioctl non trovato nel sistema (dispositivo configurato: {audio_dev})."
    try:
        res = subprocess.run(
            [audioctl_bin, "-d", audio_dev, "-a"],
            capture_output=True,
            text=True,
            timeout=2.5,
            check=False,
        )
        lines = [line.strip() for line in res.stdout.splitlines() if line.strip()]
        if not lines:
            err = res.stderr.strip()
            return f"Nessun dato da audioctl su {audio_dev}" + (f": {err}" if err else ".")
        return "\n".join(lines[:28])
    except (OSError, subprocess.SubprocessError) as exc:
        return f"Errore interrogazione audioctl ({audio_dev}): {exc}"


def detect_ffmpeg_encoders() -> Dict[str, bool]:
    """Verifica quali encoder audio della gerarchia sono disponibili in ffmpeg."""
    available = {
        "opus": False,
        "vorbis": False,
        "aac": False,
        "mp3": False,
        "flac": False,
        "wav": False,
    }
    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        return available
    try:
        res = subprocess.run(
            [ffmpeg_bin, "-hide_banner", "-encoders"],
            capture_output=True,
            text=True,
            timeout=3.0,
            check=False,
        )
        out = res.stdout
        available["opus"] = "libopus" in out
        available["vorbis"] = "libvorbis" in out
        available["aac"] = " aac " in out or "libfdk_aac" in out
        available["mp3"] = "libmp3lame" in out
        available["flac"] = " flac " in out
        available["wav"] = "pcm_s16le" in out
    except (OSError, subprocess.SubprocessError):
        pass
    return available


def detect_ffmpeg_jack_input() -> bool:
    """Verifica se ffmpeg supporta il demuxer in ingresso -f jack."""
    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        return False
    try:
        res = subprocess.run(
            [ffmpeg_bin, "-hide_banner", "-demuxers"],
            capture_output=True,
            text=True,
            timeout=3.0,
            check=False,
        )
        return bool(re.search(r"\bjack\b", res.stdout))
    except (OSError, subprocess.SubprocessError):
        return False


def is_jack_running() -> bool:
    """Controlla se il server JACK risponde tramite jack_lsp."""
    lsp_bin = shutil.which("jack_lsp")
    if not lsp_bin:
        return False
    try:
        res = subprocess.run(
            [lsp_bin],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=1.5,
            check=False,
        )
        return res.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def read_jack_status() -> str:
    """Restituisce l'elenco porte e connessioni attive del server JACK (jack_lsp -c)."""
    lsp_bin = shutil.which("jack_lsp")
    if not lsp_bin:
        return "jack_lsp non trovato (installa jack-audio-connection-kit su NetBSD)."
    try:
        res = subprocess.run(
            [lsp_bin, "-c"],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        if res.returncode != 0:
            err = res.stderr.strip() or "Server JACK non attivo."
            return f"Server JACK fermo o non raggiungibile: {err}"
        lines = [line.rstrip() for line in res.stdout.splitlines() if line.strip()]
        return "\n".join(lines[:36]) if lines else "Server JACK attivo (nessuna porta registrata)."
    except (OSError, subprocess.SubprocessError) as exc:
        return f"Errore interrogazione JACK: {exc}"


def start_jack_server(
    driver: str = "sun",
    sample_rate: int = 48000,
    period: int = 1024,
    nperiods: int = 2,
    device: str = "/dev/audio",
) -> Tuple[Optional[subprocess.Popen], str]:
    """Avvia jackd in background su NetBSD (driver 'sun' per ascolto locale o 'dummy')."""
    if is_jack_running():
        return None, "Server JACK già attivo."
    jackd_bin = shutil.which("jackd")
    if not jackd_bin:
        return None, "Eseguibile jackd non trovato nel sistema."

    drv = (driver or "sun").strip().lower()
    rate = max(8000, min(192000, int(sample_rate)))
    per = max(64, min(8192, int(period)))
    nper = max(2, min(8, int(nperiods)))

    if drv == "dummy":
        cmd = [jackd_bin, "-R", "-d", "dummy", "-r", str(rate), "-p", str(per)]
    else:
        dev = (device or "/dev/audio").strip()
        cmd = [jackd_bin, "-R", "-d", "sun", "-d", dev, "-r", str(rate), "-p", str(per), "-n", str(nper)]

    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        for _ in range(12):
            time.sleep(0.15)
            if is_jack_running():
                return proc, f"Server JACK avviato ({drv} @ {rate} Hz, period {per})."
            if proc.poll() is not None:
                return None, f"jackd terminato subito (codice {proc.returncode}). Verifica device o permessi."
        return proc, f"jackd avviato (PID {proc.pid}), in attesa di sincronizzazione..."
    except OSError as exc:
        return None, f"Errore avvio jackd: {exc}"


def stop_jack_server(proc: Optional[subprocess.Popen] = None) -> str:
    """Arresta il processo jackd avviato da SonoBeam o eventuali istanze utente."""
    if proc is not None and proc.poll() is None:
        try:
            proc.terminate()
            proc.wait(timeout=2.0)
            return "Server JACK fermato."
        except subprocess.TimeoutExpired:
            proc.kill()
            return "Server JACK terminato forzatamente."
        except OSError:
            pass
    pkill_bin = shutil.which("pkill")
    if pkill_bin:
        try:
            subprocess.run([pkill_bin, "-x", "jackd"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=1.5, check=False)
            time.sleep(0.2)
            if not is_jack_running():
                return "Server JACK arrestato."
        except (OSError, subprocess.SubprocessError):
            pass
    return "Nessun server JACK attivo da fermare."


def sync_jack_routing(cfg: BroadcastConfig) -> Tuple[int, int]:
    """
    Collega automaticamente le porte di uscita di Strawberry/GStreamer:
    1) verso SonoBeam_Capture (cattura broadcast 32-bit float)
    2) verso system:playback (ascolto locale su casse/cuffie)
    Restituisce (connessioni_cattura, connessioni_monitor_locale).
    """
    lsp_bin = shutil.which("jack_lsp")
    conn_bin = shutil.which("jack_connect")
    if not lsp_bin or not conn_bin:
        return 0, 0
    try:
        res = subprocess.run([lsp_bin, "-p"], capture_output=True, text=True, timeout=1.5, check=False)
        if res.returncode != 0:
            return 0, 0
    except (OSError, subprocess.SubprocessError):
        return 0, 0

    output_ports: List[str] = []
    input_ports: List[str] = []
    cur_port: Optional[str] = None
    for raw_line in res.stdout.splitlines():
        if not raw_line.startswith((" ", "\t")):
            cur_port = raw_line.strip()
        elif cur_port and "properties:" in raw_line:
            props = raw_line.split("properties:", 1)[1]
            if "output" in props:
                output_ports.append(cur_port)
            if "input" in props:
                input_ports.append(cur_port)

    pat_raw = (cfg.jack_source_pattern or "strawberry|gst-launch|jackaudiosink").strip()
    try:
        src_rx = re.compile(pat_raw, re.IGNORECASE)
    except re.error:
        src_rx = re.compile(re.escape(pat_raw), re.IGNORECASE)

    # Esclude le porte di cattura hardware (system:capture) a meno che l'utente non le richieda esplicitamente
    matched_sources = [p for p in output_ports if src_rx.search(p)]
    if not matched_sources and "system:capture" not in pat_raw.lower():
        matched_sources = [p for p in output_ports if not p.startswith("system:")]

    cap_prefix = f"{cfg.jack_client_name}:"
    cap_inputs = [p for p in input_ports if p.startswith(cap_prefix)]

    mon_prefix = (cfg.jack_monitor_target or "system:playback").strip()
    mon_inputs = [p for p in input_ports if p.startswith(mon_prefix)]

    cap_links = 0
    mon_links = 0

    if cfg.jack_auto_connect_source and matched_sources and cap_inputs:
        for idx, dst in enumerate(cap_inputs):
            src = matched_sources[idx % len(matched_sources)]
            try:
                r = subprocess.run([conn_bin, src, dst], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=1.0, check=False)
                if r.returncode == 0:
                    cap_links += 1
            except (OSError, subprocess.SubprocessError):
                pass

    if cfg.jack_local_monitor and matched_sources and mon_inputs:
        for idx, dst in enumerate(mon_inputs):
            src = matched_sources[idx % len(matched_sources)]
            try:
                r = subprocess.run([conn_bin, src, dst], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=1.0, check=False)
                if r.returncode == 0:
                    mon_links += 1
            except (OSError, subprocess.SubprocessError):
                pass

    return cap_links, mon_links


def build_jack_capture(cfg: BroadcastConfig) -> Optional[subprocess.Popen]:
    """Avvia un client JACK tramite ffmpeg che cattura PCM grezzo a 32-bit float (f32le)."""
    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin or not is_jack_running():
        return None
    client_name = (cfg.jack_client_name or "SonoBeam_Capture").strip() or "SonoBeam_Capture"
    ch = max(1, min(2, int(cfg.channels)))
    cmd = [
        ffmpeg_bin,
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "jack",
        "-ac",
        str(ch),
        "-i",
        client_name,
        "-f",
        "f32le",
        "-acodec",
        "pcm_f32le",
        "-ac",
        str(ch),
        "pipe:1",
    ]
    try:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            bufsize=0,
        )
        if proc.stdout is not None:
            os.set_blocking(proc.stdout.fileno(), False)
        return proc
    except OSError:
        return None


def effective_quality_summary(srv: ServerConfig, cfg: BroadcastConfig) -> str:

    """Restituisce il riepilogo dettagliato della qualità per il codec attivo."""
    c = cfg.codec.lower()
    if c in ("aac", "aac+"):
        mode = cfg.aac_rate_mode.upper()

        if cfg.aac_rate_mode == "vbr":
            return f"AAC {cfg.aac_profile} {mode} q={cfg.aac_vbr_q} ({cfg.aac_stereo_mode})"
        return f"AAC {cfg.aac_profile} {mode} {cfg.aac_bitrate_kbps} kbps ({cfg.aac_stereo_mode})"

    if c == "mp3":
        mode = cfg.mp3_mode.upper()
        if cfg.mp3_mode == "vbr":
            return f"MP3 {mode} q={cfg.mp3_vbr_q} {cfg.mp3_stereo_mode} ({cfg.mp3_enc_quality})"
        return f"MP3 {mode} {cfg.mp3_bitrate_kbps} kbps {cfg.mp3_stereo_mode} ({cfg.mp3_enc_quality})"
    if c == "vorbis":
        mode = cfg.vorbis_mode.upper()
        if cfg.vorbis_mode == "vbr":
            return f"Vorbis {mode} q={cfg.vorbis_q:.1f} ({cfg.vorbis_channels}ch)"
        return f"Vorbis {mode} {cfg.vorbis_bitrate_kbps} kbps ({cfg.vorbis_channels}ch)"
    if c == "opus":
        return (
            f"Opus {cfg.opus_mode.upper()} {cfg.opus_bitrate_kbps} kbps "
            f"frame={cfg.opus_frame_ms}ms comp={cfg.opus_complexity} ({cfg.opus_channels}ch)"
        )
    if c == "flac":
        return f"FLAC lvl={cfg.flac_level} {cfg.flac_rate}Hz ({cfg.flac_channels}ch)"
    if c == "wav":
        return f"WAV {cfg.wav_sample_fmt} {cfg.wav_rate}Hz ({cfg.wav_channels}ch)"
    return f"{cfg.bitrate_kbps} kbps"


def build_ffmpeg_encoder(srv: ServerConfig, cfg: BroadcastConfig, input_fmt: str = "s16le") -> Optional[subprocess.Popen]:
    """Avvia ffmpeg applicando pipeline DSP (soxr/dither) e opzioni specifiche del codec."""
    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        return None

    codec = cfg.codec.lower()
    in_rate = cfg.sample_rate
    in_ch = cfg.channels
    out_rate, out_ch, _ = effective_output_params(cfg)
    raw_in_fmt = "f32le" if input_fmt == "f32le" else "s16le"

    # Costruzione catena filtri DSP (equivalente stream.properties / SPA di Aggro)
    af_filters: List[str] = []
    needs_resample = (in_rate != out_rate) or (not cfg.resample_disable)
    is_lossless = codec in ("flac", "wav")
    has_dither = (cfg.dither_method != "none") and is_lossless

    if needs_resample or has_dither:
        aresample_opts = [f"out_sample_rate={out_rate}", "resampler=soxr"]
        if needs_resample:
            prec = max(16, min(28, int(cfg.resample_precision)))
            aresample_opts.append(f"precision={prec}")
            if cfg.resample_phase == "minimum":
                aresample_opts.append("phase_shift=0")
            elif cfg.resample_phase == "intermediate":
                aresample_opts.append("phase_shift=25")
            else:
                aresample_opts.append("phase_shift=50")
            if 0.50 <= float(cfg.resample_cutoff) <= 0.99:
                aresample_opts.append(f"cutoff={float(cfg.resample_cutoff):.2f}")
        if has_dither:
            target_fmt = "s32" if (codec == "wav" and cfg.wav_sample_fmt in ("pcm_s24le", "pcm_f32le")) else "s16"
            aresample_opts.append(f"out_sample_fmt={target_fmt}")
            aresample_opts.append(f"dither_method={cfg.dither_method}")
        af_filters.append("aresample=" + ":".join(aresample_opts))

    cmd = [
        ffmpeg_bin,
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        raw_in_fmt,
        "-ar",
        str(in_rate),
        "-ac",
        str(in_ch),
        "-i",
        "pipe:0",
    ]

    if af_filters:
        cmd += ["-af", ",".join(af_filters)]
    cmd += [
        "-ar",
        str(out_rate),
        "-ac",
        str(out_ch),
    ]

    if codec == "aac":
        has_fdk = False
        try:
            enc_out = subprocess.check_output(
                [ffmpeg_bin, "-hide_banner", "-encoders"],
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=2.0,
            )
            has_fdk = "libfdk_aac" in enc_out
        except (OSError, subprocess.SubprocessError):
            has_fdk = False

        if has_fdk:
            cmd += ["-c:a", "libfdk_aac"]
            if cfg.aac_profile == "he_aac_v2":
                cmd += ["-profile:a", "aac_he_v2"]
            elif cfg.aac_profile == "he_aac":
                cmd += ["-profile:a", "aac_he"]
            else:
                cmd += ["-profile:a", "aac_low"]
            if cfg.aac_rate_mode == "vbr":
                cmd += ["-vbr", str(cfg.aac_vbr_q)]
            else:
                cmd += ["-b:a", f"{cfg.aac_bitrate_kbps}k"]
        else:
            cmd += ["-c:a", "aac", "-profile:a", "aac_low"]
            if cfg.aac_stereo_mode == "stereo":
                cmd += ["-aac_ms", "0"]
            elif cfg.aac_stereo_mode == "joint_stereo":
                cmd += ["-aac_ms", "1"]
            if cfg.aac_rate_mode == "vbr":
                q_map = {1: "0.4", 2: "0.8", 3: "1.2", 4: "1.6", 5: "2.0"}
                cmd += ["-q:a", q_map.get(int(cfg.aac_vbr_q), "1.2")]
            else:
                cmd += ["-b:a", f"{cfg.aac_bitrate_kbps}k"]

        cmd += ["-f", "adts"]

    elif codec == "mp3":
        cmd += ["-c:a", "libmp3lame"]
        if out_ch >= 2:
            js_flag = "1" if cfg.mp3_stereo_mode == "joint_stereo" else "0"
            cmd += ["-joint_stereo", js_flag]
        if cfg.mp3_enc_quality == "high":
            cmd += ["-compression_level", "0"]
        elif cfg.mp3_enc_quality == "fast":
            cmd += ["-compression_level", "9"]
        else:
            cmd += ["-compression_level", "4"]

        if cfg.mp3_mode == "vbr":
            cmd += ["-q:a", str(cfg.mp3_vbr_q)]
        elif cfg.mp3_mode == "abr":
            cmd += ["-abr", "1", "-b:a", f"{cfg.mp3_bitrate_kbps}k"]
        else:
            cmd += ["-b:a", f"{cfg.mp3_bitrate_kbps}k"]
        cmd += ["-f", "mp3"]

    elif codec == "vorbis":
        cmd += ["-c:a", "libvorbis"]
        if cfg.vorbis_mode == "vbr":
            cmd += ["-q:a", str(cfg.vorbis_q)]
        else:
            cmd += ["-b:a", f"{cfg.vorbis_bitrate_kbps}k"]
        cmd += ["-f", "ogg"]

    elif codec == "opus":
        cmd += [
            "-c:a",
            "libopus",
            "-b:a",
            f"{cfg.opus_bitrate_kbps}k",
            "-frame_duration",
            str(cfg.opus_frame_ms),
            "-compression_level",
            str(cfg.opus_complexity),
        ]
        if cfg.opus_mode == "cbr":
            cmd += ["-vbr", "off"]
        elif cfg.opus_mode == "constrained_vbr":
            cmd += ["-vbr", "constrained"]
        else:
            cmd += ["-vbr", "on"]
        cmd += ["-f", "ogg"]

    elif codec == "flac":
        cmd += ["-c:a", "flac", "-compression_level", str(cfg.flac_level), "-f", "flac"]

    elif codec == "wav":
        cmd += ["-c:a", cfg.wav_sample_fmt, "-f", "wav"]

    else:
        cmd += ["-c:a", "aac", "-b:a", f"{cfg.bitrate_kbps}k", "-f", "adts"]

    cmd.append("pipe:1")

    try:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            bufsize=0,
        )
        if proc.stdout is not None:
            os.set_blocking(proc.stdout.fileno(), False)
        return proc
    except OSError:
        return None


class BroadcastSender:
    """
    Gestisce connessione Icecast/Shoutcast, backoff di riconnessione,
    buffer di invio limitato e aggiornamento titoli (ICY) in modo thread-safe.
    """

    def __init__(self, srv: ServerConfig, cfg: BroadcastConfig, max_buffer_bytes: int = 262144):
        self.srv = srv
        self.cfg = cfg
        self.sock: Optional[socket.socket] = None
        self.last_title: str = ""
        self._lock = threading.Lock()
        self._queue: Deque[bytes] = deque()
        self._buffered_bytes: int = 0
        self._max_buffer_bytes: int = max(32768, max_buffer_bytes)
        self._backoff_sec: float = 1.0
        self._next_retry_at: float = 0.0
        self._ever_connected: bool = False
        self.needs_encoder_restart: bool = False

    def is_encoder_restart_pending(self) -> bool:
        with self._lock:
            return self.needs_encoder_restart

    def consume_encoder_restart(self) -> bool:
        with self._lock:
            flag = self.needs_encoder_restart
            self.needs_encoder_restart = False
            self._queue.clear()
            self._buffered_bytes = 0
            return flag

    def _requires_stream_header(self) -> bool:
        return self.cfg.codec.lower() in ("opus", "vorbis", "flac", "wav")

    def _bitrate_for_header(self) -> int:
        _, _, eff_br = effective_output_params(self.cfg)
        if eff_br > 0:
            return eff_br
        proto = self.srv.proto.lower()
        return self.srv.quality.icecast_bitrate_kbps if proto == "icecast" else self.srv.quality.shoutcast_bitrate_kbps

    def _open_socket(self) -> Optional[socket.socket]:
        s = socket.create_connection((self.srv.host, self.srv.port), timeout=4.0)
        s.settimeout(4.0)
        try:
            s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        except OSError:
            pass
        return s

    def is_connected(self) -> bool:
        with self._lock:
            return self.sock is not None

    def ensure_connected(self, force: bool = False) -> bool:
        """Connette o riconnette rispettando il backoff progressivo."""
        with self._lock:
            if self.sock is not None:
                return True
            now = time.monotonic()
            if not force and now < self._next_retry_at:
                return False

            ok = self._connect_locked()
            if ok:
                self._backoff_sec = 1.0
                self._next_retry_at = 0.0
                return True

            self._next_retry_at = now + self._backoff_sec
            self._backoff_sec = min(8.0, self._backoff_sec * 1.5)
            return False

    def connect(self) -> bool:
        with self._lock:
            return self._connect_locked()

    def _connect_locked(self) -> bool:
        self._close_locked()
        try:
            s = self._open_socket()
            if s is None:
                return False

            ctype = CONTENT_TYPES.get(self.cfg.codec.lower(), "audio/mpeg")
            out_rate, out_ch, _ = effective_output_params(self.cfg)
            br = self._bitrate_for_header()
            pub_flag = "1" if self.srv.public else "0"

            if self.srv.proto.lower() == "icecast":
                auth = base64.b64encode(f"{self.srv.user}:{self.srv.password}".encode("utf-8")).decode("ascii")
                req = (
                    f"SOURCE {self.srv.mount} HTTP/1.0\r\n"
                    f"Authorization: Basic {auth}\r\n"
                    f"Content-Type: {ctype}\r\n"
                    f"User-Agent: Sonobeam/1.1 (NetBSD 11.1)\r\n"
                    f"ice-name: {self.srv.name}\r\n"
                    f"ice-genre: {self.srv.genre}\r\n"
                    f"ice-url: {self.srv.url}\r\n"
                    f"ice-public: {pub_flag}\r\n"
                    f"ice-bitrate: {br}\r\n"
                    f"ice-audio-info: bitrate={br};samplerate={out_rate};channels={out_ch}\r\n"
                    f"icy-metadata: 1\r\n"
                    f"icy-name: {self.srv.name}\r\n"
                    f"\r\n"
                )

            else:
                req = (
                    f"{self.srv.password}\r\n"
                    f"icy-name:{self.srv.name}\r\n"
                    f"icy-genre:{self.srv.genre}\r\n"
                    f"icy-url:{self.srv.url}\r\n"
                    f"icy-pub:{pub_flag}\r\n"
                    f"icy-br:{br}\r\n"
                    f"content-type:{ctype}\r\n"
                    f"\r\n"
                )

            s.sendall(req.encode("latin-1", errors="replace"))
            resp = s.recv(1024).decode("latin-1", errors="ignore")
            if self.srv.proto.lower() == "icecast":
                if "200 OK" not in resp:
                    s.close()
                    return False
            else:
                if "OK" not in resp and "200" not in resp:
                    s.close()
                    return False

            if self._requires_stream_header():
                if self.srv.proto.lower() == "shoutcast":

                    s.close()
                    return False
                self._queue.clear()
                self._buffered_bytes = 0
                if self._ever_connected:
                    self.needs_encoder_restart = True

            self._ever_connected = True
            self.sock = s
            self.last_title = ""
            if self.cfg.song_title:
                self._update_title_locked(self.cfg.song_title, force=True)
            return True
        except OSError:
            self._close_locked()
            return False

    def _enqueue_locked(self, data: bytes):
        if not data or len(data) > self._max_buffer_bytes:
            return
        while self._queue and (self._buffered_bytes + len(data) > self._max_buffer_bytes):
            dropped = self._queue.popleft()
            self._buffered_bytes -= len(dropped)
        self._queue.append(data)
        self._buffered_bytes += len(data)

    def _flush_queue_locked(self) -> bool:
        while self._queue and self.sock is not None:
            pkt = self._queue[0]
            try:
                self.sock.sendall(pkt)
                self._queue.popleft()
                self._buffered_bytes -= len(pkt)
            except OSError:
                self._close_locked()
                if self._requires_stream_header():
                    self._queue.clear()
                    self._buffered_bytes = 0
                    self.needs_encoder_restart = True
                return False
        return self.sock is not None

    def send_buffered(self, data: bytes) -> Tuple[bool, int]:
        """
        Accoda e tenta di inviare i dati mantenendo un buffer limitato in caso di calo di rete.
        Restituisce (connesso_ora, byte_in_coda).
        """
        with self._lock:
            if self.needs_encoder_restart and self._requires_stream_header():
                return self.sock is not None, self._buffered_bytes

            was_disconnected = self.sock is None
            if was_disconnected:
                now = time.monotonic()
                if now >= self._next_retry_at:
                    if self._connect_locked():
                        self._backoff_sec = 1.0
                        self._next_retry_at = 0.0
                    else:
                        self._next_retry_at = now + self._backoff_sec
                        self._backoff_sec = min(8.0, self._backoff_sec * 1.5)

            if self.sock is not None:
                if was_disconnected and self._requires_stream_header():
                    self.needs_encoder_restart = True
                    return True, 0
                self._enqueue_locked(data)
            elif not self._requires_stream_header():
                self._enqueue_locked(data)

            connected_now = self._flush_queue_locked() if self.sock is not None else False
            return connected_now, self._buffered_bytes

    def update_song_title(self, title: str, force: bool = False) -> bool:
        """Invia il titolo del brano in background senza bloccare il flusso audio."""
        with self._lock:
            return self._update_title_locked(title, force=force)

    def _update_title_locked(self, title: str, force: bool = False) -> bool:
        clean_title = title.replace("\r", "").replace("\n", "").strip()
        if not clean_title:
            return False
        self.cfg.song_title = clean_title
        if not force and clean_title == self.last_title:
            return True
        if getattr(self, "_meta_busy", False):
            return False

        self._meta_busy = True
        proto = self.srv.proto.lower()
        host = self.srv.host
        port = self.srv.port
        mount = self.srv.mount
        user = self.srv.user
        password = self.srv.password

        def _send_meta_worker():
            q_song = urllib.parse.quote(clean_title)
            ok = False
            try:
                with socket.create_connection((host, port), timeout=2.5) as ms:
                    ms.settimeout(2.5)
                    if proto == "icecast":
                        q_mount = urllib.parse.quote(mount)
                        auth = base64.b64encode(f"{user}:{password}".encode("utf-8")).decode("ascii")
                        req = (
                            f"GET /admin/metadata?mount={q_mount}&mode=updinfo&song={q_song} HTTP/1.0\r\n"
                            f"Authorization: Basic {auth}\r\n"
                            f"User-Agent: Sonobeam/1.1 (NetBSD 11.1)\r\n"
                            f"\r\n"
                        )
                    else:
                        q_pass = urllib.parse.quote(password)
                        req = (
                            f"GET /admin.cgi?pass={q_pass}&sid=1&mode=updinfo&song={q_song} HTTP/1.0\r\n"
                            f"User-Agent: Mozilla/5.0 (Sonobeam/1.1; NetBSD 11.1)\r\n"
                            f"\r\n"
                        )
                    ms.sendall(req.encode("latin-1", errors="replace"))
                    resp_meta = ms.recv(1024).decode("latin-1", errors="ignore")
                    if proto != "icecast" and "200" not in resp_meta:
                        with socket.create_connection((host, port), timeout=2.5) as ms_v1:
                            ms_v1.settimeout(2.5)
                            req_v1 = (
                                f"GET /admin.cgi?pass={q_pass}&mode=updinfo&song={q_song} HTTP/1.0\r\n"
                                f"User-Agent: Mozilla/5.0 (Sonobeam/1.1; NetBSD 11.1)\r\n"
                                f"\r\n"
                            )
                            ms_v1.sendall(req_v1.encode("latin-1", errors="replace"))
                            _ = ms_v1.recv(1024)
                ok = True
            except OSError:
                ok = False
            finally:
                with self._lock:
                    if ok:
                        self.last_title = clean_title
                    self._meta_busy = False

        threading.Thread(target=_send_meta_worker, daemon=True).start()
        return True

    def send(self, data: bytes) -> bool:
        ok, _ = self.send_buffered(data)
        return ok

    def close(self):
        sock_ref = self.sock
        if sock_ref is not None:
            try:
                sock_ref.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock_ref.close()
            except OSError:
                pass
        with self._lock:
            self.sock = None
            self._queue.clear()
            self._buffered_bytes = 0

    def _close_locked(self):
        if self.sock:
            try:
                self.sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None


def adapt_codec_to_tier(cfg: BroadcastConfig, tier: str) -> None:
    """
    Adatta automaticamente i parametri del codec attivo alla fascia del preset TX.
    - Sotto 128 kbps (tx_96): privilegia Opus / Vorbis; MP3 usa joint_stereo.
    - 128-192 kbps (tx_128 / tx_192): privilegia Opus; MP3 usa joint_stereo.
    - 320 kbps (tx_320): massima fedeltà; MP3 commuta su stereo puro (L/R).
    """
    t = (tier or "custom").lower()
    if t == "custom":
        return

    c = cfg.codec.lower()
    base_rate = int(cfg.sample_rate)

    if t == "tx_96":
        if c == "opus":
            cfg.opus_mode = "vbr"
            cfg.opus_bitrate_kbps = 96
            cfg.opus_frame_ms = "20"
            cfg.opus_complexity = 10
        elif c == "vorbis":
            cfg.vorbis_mode = "abr"
            cfg.vorbis_bitrate_kbps = 96
            cfg.vorbis_q = 2.0
        elif c in ("aac", "aac+"):
            cfg.aac_profile = "aac_lc"
            cfg.aac_rate_mode = "cbr"
            cfg.aac_bitrate_kbps = 96
            cfg.bitrate_kbps = 96
            cfg.aac_stereo_mode = "stereo"
        elif c == "mp3":
            cfg.mp3_mode = "cbr"
            cfg.mp3_bitrate_kbps = 96
            cfg.mp3_stereo_mode = "joint_stereo"
            cfg.mp3_enc_quality = "standard"
        elif c == "flac":
            cfg.flac_rate = base_rate
        elif c == "wav":
            cfg.wav_rate = base_rate

    elif t == "tx_128":
        if c == "opus":
            cfg.opus_mode = "vbr"
            cfg.opus_bitrate_kbps = 128
            cfg.opus_frame_ms = "20"
            cfg.opus_complexity = 10
        elif c == "vorbis":
            cfg.vorbis_mode = "vbr"
            cfg.vorbis_bitrate_kbps = 128
            cfg.vorbis_q = 4.0
        elif c in ("aac", "aac+"):
            cfg.aac_profile = "aac_lc"
            cfg.aac_rate_mode = "cbr"
            cfg.aac_bitrate_kbps = 128
            cfg.bitrate_kbps = 128
            cfg.aac_stereo_mode = "stereo"
        elif c == "mp3":
            cfg.mp3_mode = "cbr"
            cfg.mp3_bitrate_kbps = 128
            cfg.mp3_stereo_mode = "joint_stereo"
            cfg.mp3_enc_quality = "standard"
        elif c == "flac":
            cfg.flac_rate = base_rate
        elif c == "wav":
            cfg.wav_rate = base_rate

    elif t == "tx_192":
        if c == "opus":
            cfg.opus_mode = "vbr"
            cfg.opus_bitrate_kbps = 192
            cfg.opus_frame_ms = "20"
            cfg.opus_complexity = 10
        elif c == "vorbis":
            cfg.vorbis_mode = "vbr"
            cfg.vorbis_bitrate_kbps = 192
            cfg.vorbis_q = 6.0
        elif c in ("aac", "aac+"):
            cfg.aac_profile = "aac_lc"
            cfg.aac_rate_mode = "cbr"
            cfg.aac_bitrate_kbps = 192
            cfg.bitrate_kbps = 192
            cfg.aac_stereo_mode = "stereo"
        elif c == "mp3":
            cfg.mp3_mode = "cbr"
            cfg.mp3_bitrate_kbps = 192
            cfg.mp3_stereo_mode = "joint_stereo"
            cfg.mp3_enc_quality = "high"
        elif c == "flac":
            cfg.flac_rate = base_rate
        elif c == "wav":
            cfg.wav_rate = base_rate

    elif t == "tx_320":
        if c == "opus":
            cfg.opus_mode = "vbr"
            cfg.opus_bitrate_kbps = 256
            cfg.opus_frame_ms = "20"
            cfg.opus_complexity = 10
        elif c == "vorbis":
            cfg.vorbis_mode = "vbr"
            cfg.vorbis_bitrate_kbps = 320
            cfg.vorbis_q = 9.0
        elif c in ("aac", "aac+"):
            cfg.aac_profile = "aac_lc"
            cfg.aac_rate_mode = "cbr"
            cfg.aac_bitrate_kbps = 320
            cfg.bitrate_kbps = 320
            cfg.aac_stereo_mode = "stereo"
        elif c == "mp3":
            cfg.mp3_mode = "cbr"
            cfg.mp3_bitrate_kbps = 320
            cfg.mp3_stereo_mode = "stereo"
            cfg.mp3_enc_quality = "high"
        elif c == "flac":
            cfg.flac_rate = base_rate
        elif c == "wav":
            cfg.wav_rate = base_rate

    _, _, eff_br = effective_output_params(cfg)
    cfg.bitrate_kbps = eff_br

def serialize_full_config(srv: ServerConfig, cfg: BroadcastConfig) -> str:
    payload = {
        "version": "2.0-aggro-netbsd",
        "server": asdict(srv),
        "broadcast": asdict(cfg),
    }
    return json.dumps(payload, indent=2, ensure_ascii=False) + "\n"


def save_full_config(srv: ServerConfig, cfg: BroadcastConfig, path: str = CONFIG_PATH) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fp:
        fp.write(serialize_full_config(srv, cfg))


def load_full_config(path: str = CONFIG_PATH) -> Optional[Tuple[ServerConfig, BroadcastConfig]]:
    if not os.path.exists(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as fp:
            raw = json.load(fp)
        srv_raw = raw.get("server", {})
        qual_raw = srv_raw.pop("quality", {}) if isinstance(srv_raw, dict) else {}
        q_cfg = ProtocolQualityConfig(**{k: v for k, v in qual_raw.items() if k in ProtocolQualityConfig.__dataclass_fields__})
        srv = ServerConfig(
            **{k: v for k, v in srv_raw.items() if k in ServerConfig.__dataclass_fields__ and k != "quality"},
            quality=q_cfg,
        )
        brd_raw = raw.get("broadcast", {})
        cfg = BroadcastConfig(**{k: v for k, v in brd_raw.items() if k in BroadcastConfig.__dataclass_fields__})
        return srv, cfg
    except (OSError, ValueError, TypeError):
        return None


def initialize_config_env() -> None:
    os.makedirs(BASE_CONFIG_DIR, exist_ok=True)
    os.makedirs(PRESETS_DIR, exist_ok=True)
    default_srv = ServerConfig(mount="/live.opus")
    default_cfg = BroadcastConfig()
    if not os.path.exists(BACKUP_PATH):
        save_full_config(default_srv, default_cfg, BACKUP_PATH)
    if not os.path.exists(INIT_MARKER_PATH):
        if not os.path.exists(CONFIG_PATH):
            save_full_config(default_srv, default_cfg, CONFIG_PATH)
        if not os.path.exists(PAD_ACTIVE_PATH) and not os.path.exists(PAD_DISABLED_PATH):
            with open(PAD_DISABLED_PATH, "w", encoding="utf-8") as fp:
                fp.write(generate_pad_loopback_content())
        with open(INIT_MARKER_PATH, "w", encoding="utf-8") as fp:
            fp.write("initialized\n")


def restore_config_from_backup() -> Tuple[ServerConfig, BroadcastConfig, bool]:
    loaded = load_full_config(BACKUP_PATH)
    if loaded is not None:
        srv, cfg = loaded
        save_full_config(srv, cfg, CONFIG_PATH)
        return srv, cfg, True
    srv = ServerConfig(mount="/live.opus")
    cfg = BroadcastConfig()
    save_full_config(srv, cfg, CONFIG_PATH)
    return srv, cfg, False


def set_pad_loopback_state(active: bool, pad_dev: str = "/dev/pad0", sample_rate: int = 48000, channels: int = 2) -> str:
    os.makedirs(BASE_CONFIG_DIR, exist_ok=True)
    content = generate_pad_loopback_content(pad_dev=pad_dev, sample_rate=sample_rate, channels=channels)
    if active:
        remove_if_exists(PAD_DISABLED_PATH)
        with open(PAD_ACTIVE_PATH, "w", encoding="utf-8") as fp:
            fp.write(content)
        return PAD_ACTIVE_PATH
    remove_if_exists(PAD_ACTIVE_PATH)
    with open(PAD_DISABLED_PATH, "w", encoding="utf-8") as fp:
        fp.write(content)
    return PAD_DISABLED_PATH


def poll_strawberry_dbus(last_track: str) -> Optional[str]:
    try:
        out = subprocess.check_output(
            [
                "dbus-send",
                "--session",
                "--print-reply",
                "--dest=org.mpris.MediaPlayer2.strawberry",
                "/org/mpris/MediaPlayer2",
                "org.freedesktop.DBus.Properties.Get",
                "string:org.mpris.MediaPlayer2.Player",
                "string:Metadata",
            ],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=1.5,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    title_m = re.search(r'string "xesam:title"\s+variant\s+string "((?:\\.|[^"\\])*)"', out)
    artist_m = re.search(r'string "xesam:artist"\s+variant\s+array\s*\[\s*string "((?:\\.|[^"\\])*)"', out)
    title = title_m.group(1).replace('\\"', '"').replace('\\\\', '\\').strip() if title_m else ""
    artist = artist_m.group(1).replace('\\"', '"').replace('\\\\', '\\').strip() if artist_m else ""
    track = f"{artist} - {title}" if (artist and title) else (title or artist)
    return track if (track and track != last_track) else None


def main():
    signal.signal(signal.SIGINT, handle_sig)
    signal.signal(signal.SIGTERM, handle_sig)
    initialize_config_env()
    loaded = load_full_config(CONFIG_PATH)
    base_srv, base_cfg = loaded if loaded is not None else (ServerConfig(), BroadcastConfig())
    parser = argparse.ArgumentParser(description="Sonobeam.py - Broadcast encoder per NetBSD 11.1")
    parser.add_argument("--config", default=CONFIG_PATH, help="Percorso file configurazione JSON")
    parser.add_argument("--proto", default=None, choices=["icecast", "shoutcast"])
    parser.add_argument("--host", default=None)
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--mount", default=None)
    parser.add_argument("--user", default=None)
    parser.add_argument("--pass", dest="password", default=None)
    parser.add_argument("--name", default=None)
    parser.add_argument("--genre", default=None)
    parser.add_argument("--url", default=None)
    parser.add_argument("--backend", default=None, choices=["netbsd", "jack"])
    parser.add_argument("--jack-client", default=None)
    parser.add_argument("--dev", default=None)
    parser.add_argument("--rate", type=int, default=None)
    parser.add_argument("--channels", type=int, default=None)
    parser.add_argument(
        "--codec",
        default=None,
        choices=["opus", "vorbis", "aac", "mp3", "flac", "wav"],
    )
    parser.add_argument("--bitrate", type=int, default=None)
    parser.add_argument("--blk-ms", type=int, default=None)
    parser.add_argument("--gain-in", type=float, default=None)
    parser.add_argument("--gain-out", type=float, default=None)
    parser.add_argument("--record", default=None)
    parser.add_argument("--title", default=None)
    args = parser.parse_args()

    if args.config and args.config != CONFIG_PATH:
        custom_loaded = load_full_config(args.config)
        if custom_loaded is not None:
            base_srv, base_cfg = custom_loaded

    srv = base_srv
    cfg = base_cfg

    if args.proto is not None:
        srv.proto = args.proto
    if args.host is not None:
        srv.host = args.host
    if args.port is not None:
        srv.port = args.port
    if args.mount is not None:
        srv.mount = args.mount
    if args.user is not None:
        srv.user = args.user
    if args.password is not None:
        srv.password = args.password
    if args.name is not None:
        srv.name = args.name.replace("\r", "").replace("\n", "").strip() or srv.name
    if args.genre is not None:
        srv.genre = args.genre.replace("\r", "").replace("\n", "").strip() or srv.genre
    if args.url is not None:
        srv.url = args.url.strip() or srv.url

    if args.backend is not None:
        cfg.capture_backend = args.backend
    if args.jack_client is not None:
        cfg.jack_client_name = args.jack_client.strip() or cfg.jack_client_name
    if args.dev is not None:
        cfg.audio_dev = args.dev
    if args.rate is not None:
        cfg.sample_rate = args.rate
    if args.channels is not None:
        ch_arg = max(1, min(2, int(args.channels)))
        cfg.channels = ch_arg
        cfg.opus_channels = ch_arg
        cfg.vorbis_channels = ch_arg
        cfg.flac_channels = ch_arg
        cfg.wav_channels = ch_arg
        if ch_arg == 1:
            cfg.aac_stereo_mode = "mono"
            cfg.mp3_stereo_mode = "mono"
        else:
            if cfg.aac_stereo_mode == "mono":
                cfg.aac_stereo_mode = "stereo"
            if cfg.mp3_stereo_mode == "mono":
                cfg.mp3_stereo_mode = "joint_stereo"
    if args.codec is not None:
        cfg.codec = args.codec

    if args.bitrate is not None:
        cfg.bitrate_kbps = args.bitrate
        cfg.opus_bitrate_kbps = args.bitrate
        cfg.vorbis_bitrate_kbps = args.bitrate
        cfg.aac_bitrate_kbps = args.bitrate
        cfg.mp3_bitrate_kbps = args.bitrate
    _, _, sync_br = effective_output_params(cfg)
    cfg.bitrate_kbps = sync_br
    srv.quality.icecast_bitrate_kbps = sync_br
    srv.quality.shoutcast_bitrate_kbps = sync_br
    if args.blk_ms is not None:
        cfg.kernel_blk_ms = args.blk_ms
    if args.gain_in is not None:
        cfg.input_gain_db = args.gain_in
    if args.gain_out is not None:
        cfg.output_gain_db = args.gain_out
    if args.codec is not None:
        ext_map = {"opus": ".opus", "vorbis": ".ogg", "aac": ".aac", "mp3": ".mp3", "flac": ".flac", "wav": ".wav"}
        ext = ext_map.get(cfg.codec.lower(), ".opus")
        if args.mount is None and srv.mount.startswith("/live."):
            srv.mount = f"/live{ext}"
        if args.record is None:
            stem, _ = os.path.splitext(cfg.record_path)
            if stem:
                cfg.record_path = f"{stem}{ext}"

    if args.record is not None:
        cfg.record_local = bool(args.record.strip())
        if args.record.strip():
            cfg.record_path = args.record.strip()
    if args.title is not None:
        cfg.song_title = args.title

    def _open_rec_segment(base_path: str, part_idx: int):
        if not cfg.record_local or not base_path:
            return None
        target = base_path if part_idx == 0 else f"{os.path.splitext(base_path)[0]}_part{part_idx}{os.path.splitext(base_path)[1]}"
        try:
            return open(target, "wb")
        except OSError as exc:
            sys.stderr.write(f"[AVVISO] Impossibile aprire registrazione {target}: {exc}\n")
            return None

    sender = BroadcastSender(srv, cfg)
    connected = sender.ensure_connected(force=True)

    use_jack = (cfg.capture_backend.lower() == "jack")
    raw_fmt = "f32le" if use_jack else "s16le"
    bytes_per_sample = 4 if use_jack else 2

    rec_part = 0
    rec_fp = _open_rec_segment(cfg.record_path, rec_part)
    enc_proc = build_ffmpeg_encoder(srv, cfg, input_fmt=raw_fmt)

    audio_fd = None
    jack_cap_proc = None
    jack_fd = None
    if use_jack:
        jack_cap_proc = build_jack_capture(cfg)
        if jack_cap_proc is not None and jack_cap_proc.stdout is not None:
            jack_fd = jack_cap_proc.stdout.fileno()
            time.sleep(0.15)
            sync_jack_routing(cfg)
        else:
            sys.stderr.write(
                "[AVVISO] Server JACK non raggiungibile o ffmpeg senza supporto jack: attivo tono 440 Hz (32-bit float).\n"
            )
            sys.stderr.flush()
    else:
        configure_netbsd_audio(cfg.audio_dev, cfg.sample_rate, cfg.channels, blk_ms=cfg.kernel_blk_ms)
        try:
            audio_fd = os.open(cfg.audio_dev, os.O_RDONLY | os.O_NONBLOCK)
        except OSError:
            audio_fd = None
            sys.stderr.write(
                f"[AVVISO] Impossibile aprire {cfg.audio_dev}: attivo tono di test 440 Hz.\n"
            )
            sys.stderr.flush()

    frames_per_block = 1024
    block_bytes = frames_per_block * cfg.channels * bytes_per_sample
    fps = max(1, cfg.sample_rate // frames_per_block)
    vu = VuMeterState()
    phase = 0.0
    pcm_buffer = bytearray()
    q_bytes = 0
    block_duration = frames_per_block / max(1, cfg.sample_rate)
    next_tone_tick = time.monotonic()
    last_dbus_poll = 0.0
    last_jack_route = time.monotonic()

    try:
        while RUNNING:
            now = time.monotonic()
            if cfg.auto_dbus and (now - last_dbus_poll >= 1.5):
                last_dbus_poll = now
                dbus_song = poll_strawberry_dbus(cfg.song_title)
                if dbus_song and sender.is_connected():
                    sender.update_song_title(dbus_song)

            if use_jack and (now - last_jack_route >= 2.0):
                last_jack_route = now
                if jack_cap_proc is None or jack_cap_proc.poll() is not None:
                    jack_cap_proc = build_jack_capture(cfg)
                    jack_fd = jack_cap_proc.stdout.fileno() if (jack_cap_proc and jack_cap_proc.stdout) else None
                if jack_fd is not None:
                    sync_jack_routing(cfg)

            if sender.consume_encoder_restart() and enc_proc is not None:
                try:
                    if enc_proc.stdin:
                        enc_proc.stdin.close()
                    enc_proc.terminate()
                    enc_proc.wait(timeout=1.5)
                except subprocess.TimeoutExpired:
                    enc_proc.kill()
                except OSError:
                    pass

                enc_proc = None
                if rec_fp is not None:
                    try:
                        rec_fp.close()
                    except OSError:
                        pass
                    rec_part += 1
                    rec_fp = _open_rec_segment(cfg.record_path, rec_part)

            if enc_proc is None or enc_proc.poll() is not None:
                enc_proc = build_ffmpeg_encoder(srv, cfg, input_fmt=raw_fmt)

            active_fd = jack_fd if use_jack else audio_fd
            if active_fd is not None:
                try:
                    chunk = os.read(active_fd, block_bytes)
                    if chunk:
                        pcm_buffer.extend(chunk)
                    elif use_jack:
                        jack_fd = None
                except BlockingIOError:
                    pass
                except OSError:
                    if use_jack:
                        jack_fd = None
                    else:
                        try:
                            os.close(audio_fd)
                        except OSError:
                            pass
                        audio_fd = None
                    next_tone_tick = time.monotonic()

            if len(pcm_buffer) >= block_bytes:
                pcm = bytes(pcm_buffer[:block_bytes])
                del pcm_buffer[:block_bytes]
            elif active_fd is None:
                buf = []
                for _ in range(frames_per_block):
                    s_val = 0.063 * math.sin(phase)
                    val = s_val if use_jack else int(round(s_val * 32767.0))
                    phase += 2.0 * math.pi * 440.0 / cfg.sample_rate
                    if phase >= 2.0 * math.pi:
                        phase -= 2.0 * math.pi
                    for _ in range(cfg.channels):
                        buf.append(val)
                pack_code = "f" if use_jack else "h"
                pcm = struct.pack(f"<{len(buf)}{pack_code}", *buf)
                next_tone_tick += block_duration
                sleep_for = next_tone_tick - time.monotonic()
                if sleep_for > 0:
                    time.sleep(sleep_for)
            else:
                time.sleep(0.005)
                continue

            if use_jack:
                pcm = apply_gain_f32(pcm, cfg.input_gain_db)
                pcm = apply_gain_f32(pcm, cfg.output_gain_db)
                update_vu_meter_f32(vu, pcm, cfg.channels, fps)
            else:
                pcm = apply_gain_pcm16(pcm, cfg.input_gain_db)
                pcm = apply_gain_pcm16(pcm, cfg.output_gain_db)
                update_vu_meter(vu, pcm, cfg.channels, fps)

            if enc_proc and enc_proc.stdin and enc_proc.stdout:
                try:
                    _, wlist, _ = select.select([], [enc_proc.stdin], [], 0.05)
                    if wlist:
                        enc_proc.stdin.write(pcm)
                        enc_proc.stdin.flush()
                    while True:
                        if sender.is_encoder_restart_pending():
                            break
                        rlist, _, _ = select.select([enc_proc.stdout], [], [], 0.0)
                        if not rlist:
                            break
                        try:
                            encoded = os.read(enc_proc.stdout.fileno(), 16384)
                        except BlockingIOError:
                            break
                        if not encoded:
                            break
                        if sender.is_encoder_restart_pending():
                            break
                        if rec_fp:
                            rec_fp.write(encoded)
                        connected, q_bytes = sender.send_buffered(encoded)

                except OSError:

                    try:
                        enc_proc.terminate()
                    except OSError:
                        pass
                    enc_proc = None

            sys.stdout.write("\033[H\033[J")
            sys.stdout.write("=== SonoBeam PYTHON (NetBSD 11.1) ===\n")
            sys.stdout.write(
                f"Server : {srv.proto.upper()} {srv.name} — {srv.host}:{srv.port}{srv.mount} "
                f"({'CONNECTED' if connected else 'RECONNECTING'}) | Buf: {q_bytes // 1024} KB\n"
            )
            sys.stdout.write(f"Detail : {effective_quality_summary(srv, cfg)}\n")
            sys.stdout.write(f"Gain   : IN {cfg.input_gain_db:+.1f} dB | OUT {cfg.output_gain_db:+.1f} dB\n")
            sys.stdout.write(f"Title  : {cfg.song_title}\n\n")
            sys.stdout.write(render_vu_bar("L", vu.rms_db[0], vu.peak_hold_db[0]) + "\n")
            if cfg.channels >= 2:
                sys.stdout.write(render_vu_bar("R", vu.rms_db[1], vu.peak_hold_db[1]) + "\n")
            sys.stdout.write("\nPremi Ctrl+C per fermare.\n")
            sys.stdout.flush()
    finally:
        if jack_cap_proc is not None:
            try:
                jack_cap_proc.terminate()
                jack_cap_proc.wait(timeout=1.5)
            except subprocess.TimeoutExpired:
                jack_cap_proc.kill()
            except OSError:
                pass
        if audio_fd is not None:
            try:
                os.close(audio_fd)
            except OSError:
                pass

        if enc_proc:
            try:
                if enc_proc.stdin:
                    enc_proc.stdin.close()
                enc_proc.terminate()
                enc_proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                enc_proc.kill()
            except OSError:
                pass

        if rec_fp:
            try:
                rec_fp.close()
            except OSError:
                pass
        sender.close()


if __name__ == "__main__":
    main()

