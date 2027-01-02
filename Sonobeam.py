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
import os
import re
import select
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import threading
import time
from typing import Any, Deque, Dict, List, Optional, Tuple
import urllib.parse

from sonobeam_common import (
    BACKUP_PATH,
    BASE_CONFIG_DIR,
    CONFIG_LOCK_PATH,
    CONFIG_PATH,
    INIT_MARKER_PATH,
    JACK_PID_PATH,
    PAD_ACTIVE_PATH,
    PAD_DISABLED_PATH,
    PRESETS_DIR,
    VOICE_CONFIG_PATH,
    VOICE_LOCK_PATH,
    SonoBeamEventBus,
    atomic_write_text,
    attach_players_to_hub_only,
    config_file_lock,
    disconnect_players_from_hardware,
    ensure_secure_config_dir,
    find_ffmpeg_bin,
    get_jack_sample_rate,
    is_jack_running,
    is_voice_lock_alive,
    jack_port_sort_key,
    read_jack_graph,
    remove_if_exists,
    resolve_hardware_playback_ports,
    resolve_music_source_ports,
    resolve_raw_player_ports,
)

from sonobeam_jack import ensure_persistent_jack_hub, stop_persistent_jack_hub

from sonobeam_hal import HAL

RUNNING = True


def get_active_voice_bus_name() -> str:
    """Legge il nome configurato per il bus voce da voice_mixer.conf (default SonoBeam_VoiceBus)."""
    if os.path.exists(VOICE_CONFIG_PATH):
        try:
            with open(VOICE_CONFIG_PATH, "r", encoding="utf-8") as fp:
                data = json.load(fp)
            name = str(data.get("jack_bus_name", "")).strip()
            if name:
                return name
        except (OSError, ValueError, TypeError):
            pass
    return "SonoBeam_VoiceBus"


def handle_sig(signum, frame):
    global RUNNING
    RUNNING = False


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
    name: str = "SonoBeam Live Radio"
    description: str = "SonoBeam Broadcast Stream"
    genre: str = "Live"
    url: str = "https://github.com"
    proto: str = "icecast"  # "icecast" | "shoutcast"
    host: str = "127.0.0.1"
    port: int = 8000
    mount: str = "/live.opus"
    user: str = "source"
    password: str = "hackme"
    public: bool = False
    use_ssl: bool = False
    ssl_verify: bool = True
    quality: ProtocolQualityConfig = field(default_factory=ProtocolQualityConfig)


def _build_ssl_context(verify: bool = True) -> ssl.SSLContext:
    """Crea un contesto TLS moderno compatibile con Icecast2/Shoutcast HTTPS."""
    ctx = ssl.create_default_context()
    if not verify:
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    return ctx

@dataclass
class BroadcastConfig:
    audio_dev: str = field(default_factory=lambda: HAL.default_device)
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
    # DSP, Resampler libsoxr & Dither
    resample_disable: bool = True     # True = bit-perfect bypass se rate coincide
    resample_precision: int = 20      # 16 (veloce) .. 28 (VHQ master)
    resample_phase: str = "linear"    # "linear" | "minimum" (zero pre-ringing) | "intermediate"
    resample_cutoff: float = 0.0      # 0.00 = automatico, oppure 0.80 .. 0.99
    dither_method: str = "none"       # "none" | "rectangular" | "triangular" | "shibata" | "lipshitz"
    # Kernel Audio & Loopback
    kernel_blk_ms: int = 20           # Dimensione blocco buffer kernel in ms
    pad_device: str = field(default_factory=lambda: HAL.default_loopback)
    # Backend Cattura & JACK Audio Server (32-bit float + Ascolto Locale)
    capture_backend: str = field(default_factory=lambda: "jack" if HAL.uses_system_jack_daemon() else "netbsd")
    clock_source: str = "audio"       # "audio" (Scheda Audio hardware) | "system" (Timer di Sistema)
    jack_client_name: str = "SonoBeam_Capture"
    jack_driver: str = field(default_factory=lambda: HAL.jack_drivers[0])
    jack_device: str = field(default_factory=lambda: HAL.default_device)
    jack_period: int = 1024
    jack_nperiods: int = 2
    jack_realtime: bool = True
    jack_auto_connect_source: bool = True
    selected_player: str = "Strawberry"
    jack_source_pattern: str = "strawberry|gst-launch|jackaudiosink"
    jack_local_monitor: bool = False
    jack_monitor_post_master: bool = False
    jack_monitor_target: str = "system:playback"
    active_tx_tier: str = "custom"    # "custom" | "tx_96" | "tx_128" | "tx_192" | "tx_320"

    # Limiter Dinamico Selettivo (Hub C 0.0 ms)
    lim_enable: bool = True
    lim_route_music: bool = False
    lim_route_jingle: bool = False
    lim_route_voice: bool = True
    lim_drive_db: float = 0.0
    lim_threshold_db: float = -1.5
    lim_ceiling_db: float = -1.0
    lim_lookahead_ms: float = 2.0
    lim_hold_ms: float = 18.0
    lim_release_ms: float = 65.0
    lim_soft_clip: bool = True

    auto_dbus: bool = True
    record_local: bool = False
    record_path: str = "broadcast_live.opus"
    song_title: str = "Artista - Titolo Brano"
    eco_low_cpu: bool = True

@dataclass
class VuMeterState:
    rms_db: List[float] = field(default_factory=lambda: [-96.0, -96.0])
    peak_db: List[float] = field(default_factory=lambda: [-96.0, -96.0])
    peak_hold_db: List[float] = field(default_factory=lambda: [-96.0, -96.0])
    hold_until: List[float] = field(default_factory=lambda: [0.0, 0.0])
    momentary_lufs: float = -70.0
    integrated_lufs: float = -70.0

CONTENT_TYPES: Dict[str, str] = {
    "aac": "audio/aacp",
    "mp3": "audio/mpeg",
    "vorbis": "audio/ogg",
    "opus": "audio/ogg",
    "flac": "audio/flac",
    "wav": "audio/x-wav",
}

PLAYER_PROFILES: Dict[str, Tuple[str, str]] = {
    "Strawberry": (r"^(?:strawberry|jackaudiosink)(?:[-_.\s\d].*)?:", "org.mpris.MediaPlayer2.strawberry"),
    "VLC": (r"^vlc(?:[-_.\s\d].*)?:", "org.mpris.MediaPlayer2.vlc"),
    "Audacious": (r"^audacious(?:[-_.\s\d].*)?:", "org.mpris.MediaPlayer2.audacious"),
    "Rhythmbox": (r"^(?:rhythmbox|jackaudiosink)(?:[-_.\s\d].*)?:", "org.mpris.MediaPlayer2.rhythmbox"),
    "Clementine": (r"^(?:clementine|jackaudiosink)(?:[-_.\s\d].*)?:", "org.mpris.MediaPlayer2.clementine"),
    "Elisa": (r"^(?:elisa|jackaudiosink)(?:[-_.\s\d].*)?:", "org.mpris.MediaPlayer2.elisa"),
    "DeaDBeeF": (r"^deadbeef(?:[-_.\s\d].*)?:", "org.mpris.MediaPlayer2.deadbeef"),
    "Spotify": (r"^spotify(?:[-_.\s\d].*)?:", "org.mpris.MediaPlayer2.spotify"),
    "mpv": (r"^mpv(?:[-_.\s\d].*)?:", "org.mpris.MediaPlayer2.mpv"),
    "Browser (Firefox/Chrome)": (r"^(?:firefox|chromium|chrome|brave|librewolf|vivaldi)(?:[-_.\s\d].*)?:", ""),
    "Auto (Tutti)": (
        r"^(?:strawberry|vlc|audacious|rhythmbox|clementine|elisa|deadbeef|spotify|mpv|firefox|chromium|chrome|brave|librewolf|vivaldi|jackaudiosink)(?:[-_.\s\d].*)?:",
        "",
    ),
}

def effective_output_params(cfg: BroadcastConfig) -> Tuple[int, int, int]:
    """Restituisce (out_rate, out_channels, effective_bitrate_kbps) effettivi dello stream codificato."""
    codec = cfg.codec.lower()
    base_rate = int(cfg.sample_rate)
    if cfg.capture_backend.lower() == "jack":
        jack_sr = get_jack_sample_rate()
        if jack_sr is not None:
            base_rate = jack_sr
    out_rate = base_rate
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
        if cfg.aac_stereo_mode == "mono" or int(cfg.channels) == 1:
            out_ch = 1
            if cfg.aac_profile == "he_aac_v2":
                cfg.aac_profile = "aac_lc"
        elif cfg.aac_profile == "he_aac_v2" or cfg.aac_stereo_mode in ("stereo", "joint_stereo"):
            out_ch = 2
        if cfg.aac_rate_mode == "vbr" and detect_ffmpeg_encoders().get("fdk_aac", False):
            vbr_map = {1: 48, 2: 64, 3: 96, 4: 128, 5: 192}
            base_stereo_br = vbr_map.get(int(cfg.aac_vbr_q), 96)
            bitrate = max(24, base_stereo_br // 2) if out_ch == 1 else base_stereo_br
        else:
            bitrate = int(cfg.aac_bitrate_kbps)

    elif codec == "mp3":
        if out_rate > 48000:
            out_rate = 48000
        out_ch = 1 if cfg.mp3_stereo_mode == "mono" else max(2, int(cfg.channels))
        bitrate = int(cfg.mp3_bitrate_kbps)

    elif codec == "flac":
        out_rate = int(cfg.flac_rate)
        out_ch = int(cfg.flac_channels)
        flac_bits = 24 if cfg.capture_backend.lower() == "jack" else 16
        bitrate = max(1, (out_rate * out_ch * flac_bits) // 2000)

    elif codec == "wav":
        out_rate = int(cfg.wav_rate)
        out_ch = int(cfg.wav_channels)
        bits = 32 if cfg.wav_sample_fmt == "pcm_f32le" else (24 if cfg.wav_sample_fmt == "pcm_s24le" else 16)
        bitrate = max(1, (out_rate * out_ch * bits) // 1000)

    return out_rate, out_ch, bitrate

_EBUR128_LINE_RE = re.compile(
    r"M:\s*([+-]?\d+(?:\.\d+)?|-inf).*?"
    r"I:\s*([+-]?\d+(?:\.\d+)?|-inf)\s*LUFS.*?"
    r"F?TPK:\s*([+-]?\d+(?:\.\d+)?|-inf)(?:\s+([+-]?\d+(?:\.\d+)?|-inf))?",
    re.IGNORECASE,
)

def parse_ebur128_stderr_line(vu: VuMeterState, line: str) -> bool:
    """
    Aggiorna VuMeterState leggendo il misuratore nativo ebur128=peak=true di ffmpeg
    su stderr senza mai toccare i campioni del flusso audio.
    """
    m = _EBUR128_LINE_RE.search(line)
    if not m:
        return False

    def _to_db(tok: str, floor: float) -> float:
        if tok.lower() == "-inf":
            return floor
        try:
            return max(floor, min(6.0, float(tok)))
        except ValueError:
            return floor

    m_lufs = _to_db(m.group(1), -70.0)
    i_lufs = _to_db(m.group(2), -70.0)
    pk_l = _to_db(m.group(3), -96.0)
    pk_r = _to_db(m.group(4), -96.0) if m.group(4) else pk_l

    now = time.monotonic()
    vu.momentary_lufs = m_lufs
    vu.integrated_lufs = i_lufs
    vu.rms_db[0] = m_lufs
    vu.rms_db[1] = m_lufs
    vu.peak_db[0] = pk_l
    vu.peak_db[1] = pk_r

    for ch, pk in enumerate((pk_l, pk_r)):
        if pk >= vu.peak_hold_db[ch] or now >= vu.hold_until[ch]:
            vu.peak_hold_db[ch] = pk
            vu.hold_until[ch] = now + 2.0
        else:
            vu.peak_hold_db[ch] = max(pk, vu.peak_hold_db[ch] - 0.35)
    return True


_FFMPEG_ERR_RE = re.compile(
    r"(?:Error|Invalid|No such file|Permission denied|Conversion failed|"
    r"Unable to|could not|failed|Unknown encoder|Decoder .* not found)",
    re.IGNORECASE,
)


def extract_ffmpeg_error_line(line: str) -> Optional[str]:
    """Restituisce la stringa pulita solo se la riga di stderr rappresenta un vero errore."""
    clean = line.strip()
    if not clean:
        return None
    if clean.startswith(("[Parsed_ebur128", "size=", "frame=", "Output #", "Input #", "Stream #")):
        return None
    if _FFMPEG_ERR_RE.search(clean):
        return clean[:90]
    return None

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

    return f"  {label} [{''.join(bar)}] M {rms_db:5.1f} LUFS | TPK {peak_hold_db:5.1f} dBTP"

def configure_netbsd_audio(audio_dev: str, sample_rate: int, channels: int, blk_ms: int = 20) -> bool:
    """Delega all'HAL la configurazione del dispositivo audio di sistema."""
    return HAL.prepare_capture_device(audio_dev, sample_rate, channels, blk_ms=blk_ms)


def read_netbsd_audio_status(audio_dev: str = "") -> str:
    """Delega all'HAL la lettura diagnostica del sottosistema audio."""
    target = audio_dev or HAL.default_device
    return HAL.read_device_status(target)

_ENCODERS_CACHE: Dict[str, Dict[str, bool]] = {}


def detect_ffmpeg_encoders() -> Dict[str, bool]:
    """Verifica quali encoder audio della gerarchia sono disponibili in ffmpeg (con cache)."""
    available = {
        "opus": False,
        "vorbis": False,
        "aac": False,
        "fdk_aac": False,
        "mp3": False,
        "flac": False,
        "wav": False,
    }
    ffmpeg_bin = find_ffmpeg_bin()
    if not ffmpeg_bin:
        return available

    cached = _ENCODERS_CACHE.get(ffmpeg_bin)
    if cached is not None:
        return dict(cached)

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
        available["fdk_aac"] = "libfdk_aac" in out
        available["aac"] = (" aac " in out) or available["fdk_aac"]
        available["mp3"] = "libmp3lame" in out
        available["flac"] = " flac " in out
        available["wav"] = "pcm_s16le" in out
        _ENCODERS_CACHE[ffmpeg_bin] = dict(available)
    except (OSError, subprocess.SubprocessError):
        pass
    return available

def read_jack_status() -> str:

    """Restituisce l'elenco porte e connessioni attive del server JACK / PipeWire."""
    native_status = HAL.jack_backend_status()
    if native_status is not None:
        return native_status
    lsp_bin = shutil.which("jack_lsp")
    if not lsp_bin:
        return "jack_lsp / pw-link non trovati nel sistema."
    try:
        res = subprocess.run(
            HAL.wrap_jack_cmd([lsp_bin, "-c"]),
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
    realtime: bool = True,
) -> Tuple[Optional[subprocess.Popen], str]:
    """Avvia jackd in background o rileva il bridge PipeWire/JACK di sistema."""
    if is_jack_running():
        return None, "Server JACK / PipeWire attivo."
    if HAL.uses_system_jack_daemon():
        return None, "PipeWire-JACK attivo su Kubuntu: non serve avviare jackd."
    jackd_bin = shutil.which("jackd")

    if not jackd_bin:
        return None, "Eseguibile jackd non trovato nel sistema."

    drv = (driver or HAL.jack_drivers[0]).strip().lower()
    rate = max(8000, min(192000, int(sample_rate)))
    per = max(64, min(8192, int(period)))
    nper = max(2, min(8, int(nperiods)))
    dev = (device or HAL.default_device).strip()
    cmd = HAL.build_jackd_args(jackd_bin, drv, rate, per, nper, dev, realtime)

    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        try:
            os.makedirs(BASE_CONFIG_DIR, exist_ok=True)
            with open(JACK_PID_PATH, "w", encoding="utf-8") as fp:
                fp.write(f"{proc.pid}\n")
        except OSError:
            pass

        for _ in range(12):
            time.sleep(0.15)
            if is_jack_running():
                rt_tag = "RT" if realtime else "no-RT"
                return proc, f"Server JACK avviato ({drv} [{rt_tag}] @ {rate} Hz, period {per})."
            if proc.poll() is not None:
                remove_if_exists(JACK_PID_PATH)
                hint = " Prova a disattivare 'Real-Time (-R)'." if realtime else " Verifica device o permessi."
                return None, f"jackd terminato subito (codice {proc.returncode}).{hint}"
        return proc, f"jackd avviato (PID {proc.pid}), in attesa di sincronizzazione..."
    except OSError as exc:
        return None, f"Errore avvio jackd: {exc}"

def stop_jack_server(proc: Optional[subprocess.Popen] = None) -> str:
    """Arresta il patchbay SonoBeam_Hub e il processo jackd avviato da SonoBeam."""
    stop_persistent_jack_hub()
    if proc is not None and proc.poll() is None:
        try:
            proc.terminate()
            proc.wait(timeout=2.0)
            remove_if_exists(JACK_PID_PATH)
            return "Server JACK fermato."
        except subprocess.TimeoutExpired:
            proc.kill()
            remove_if_exists(JACK_PID_PATH)
            return "Server JACK terminato forzatamente."
        except OSError:
            pass

    if os.path.lexists(JACK_PID_PATH):
        try:
            with open(JACK_PID_PATH, "r", encoding="utf-8") as fp:
                pid = int(fp.read().strip())
            if pid > 0:
                os.kill(pid, signal.SIGTERM)
                for _ in range(15):
                    time.sleep(0.1)
                    try:
                        os.kill(pid, 0)
                    except ProcessLookupError:
                        remove_if_exists(JACK_PID_PATH)
                        return "Server JACK fermato."
                os.kill(pid, signal.SIGKILL)
                remove_if_exists(JACK_PID_PATH)
                return "Server JACK terminato forzatamente."
        except (ProcessLookupError, ValueError, OSError):
            remove_if_exists(JACK_PID_PATH)

    if is_jack_running():
        return "Server JACK esterno attivo (non avviato da SonoBeam)."
    return "Nessun server JACK attivo da fermare."

_LAST_JACK_GRAPH_SNAPSHOT: str = ""
_LAST_JACK_COUNTS: Tuple[int, int] = (0, 0)


def sync_jack_routing(cfg: BroadcastConfig, force: bool = False) -> Tuple[int, int]:
    """
    Collega automaticamente le porte di uscita del client sorgente prioritario:
    1) Assicura il patchbay persistente SonoBeam_Hub e collega ad esso i player (es. Strawberry)
    2) Collega il nodo fisso SonoBeam_Hub:mix_out a Capture / Monitor
    """
    global _LAST_JACK_GRAPH_SNAPSHOT, _LAST_JACK_COUNTS

    ensure_persistent_jack_hub("SonoBeam_Hub")
    graph = read_jack_graph()

    if graph is None:
        _LAST_JACK_GRAPH_SNAPSHOT = ""
        return 0, 0

    raw_stdout, output_ports, input_ports, existing_links = graph

    bus_base = get_active_voice_bus_name()
    clk_src = (getattr(cfg, "clock_source", "audio") or "audio").strip().lower()
    state_sig = (
        f"{raw_stdout}|{cfg.jack_client_name}|{cfg.jack_source_pattern}|"
        f"{cfg.jack_auto_connect_source}|{cfg.jack_local_monitor}|{cfg.jack_monitor_target}|{bus_base}|{clk_src}"
    )
    if not force and state_sig == _LAST_JACK_GRAPH_SNAPSHOT:
        return _LAST_JACK_COUNTS

    own_prefix = f"{(cfg.jack_client_name or 'SonoBeam_Capture').strip()}:"
    bus_in_prefix = f"{bus_base}_In:"
    bus_out_prefix = f"{bus_base}_Out:"
    excluded = (own_prefix, bus_in_prefix, bus_out_prefix, f"{bus_base}_Mon:", "SonoBeam_EQ_", "SonoBeam_Hub:", "SonoBeam_Virtual_Out", "system:")

    mon_prefix = (cfg.jack_monitor_target or "system:playback").strip()
    mon_inputs = resolve_hardware_playback_ports(input_ports, mon_prefix)

    # Collega il player esterno a SonoBeam_Hub:music_in_1/2 e scollega sempre il cavo diretto Player -> Scheda Audio (Linux & BSD)
    raw_players, all_matched_players = resolve_raw_player_ports(output_ports, cfg.jack_source_pattern, excluded)
    disconnect_players_from_hardware(all_matched_players, mon_inputs, existing_links)

    hub_music_in = sorted([p for p in input_ports if p.startswith("SonoBeam_Hub:music_in_")], key=jack_port_sort_key)
    if hub_music_in:
        allowed_raw = set(raw_players)
        for out_p in output_ports:
            if out_p not in allowed_raw:
                for dst in hub_music_in:
                    if (out_p, dst) in existing_links:
                        HAL.disconnect_jack_ports(out_p, dst)
        if raw_players:
            by_client: Dict[str, List[str]] = {}
            for p in raw_players:
                c_key = p.split(":", 1)[0]
                by_client.setdefault(c_key, []).append(p)
            for c_ports in by_client.values():
                c_sorted = sorted(c_ports, key=jack_port_sort_key)
                for idx, dst in enumerate(hub_music_in):
                    src = c_sorted[idx % len(c_sorted)]
                    if (src, dst) not in existing_links:
                        HAL.connect_jack_ports(src, dst)

    cap_inputs = sorted([p for p in input_ports if p.startswith(own_prefix)], key=jack_port_sort_key)
    matched_sources, _ = resolve_music_source_ports(output_ports, cfg.jack_source_pattern, excluded)
    hub_mon_outs = sorted(
        [p for p in output_ports if p.startswith("SonoBeam_Hub:monitor_out_")],
        key=jack_port_sort_key,
    )
    mon_sources = hub_mon_outs if hub_mon_outs else matched_sources

    cap_links = 0
    mon_links = 0

    if cfg.jack_auto_connect_source and matched_sources and cap_inputs:
        allowed_src_set = set(matched_sources)
        for out_p in output_ports:
            if out_p not in allowed_src_set:
                for dst in cap_inputs:
                    if (out_p, dst) in existing_links:
                        HAL.disconnect_jack_ports(out_p, dst)
        for idx, dst in enumerate(cap_inputs):
            src = matched_sources[idx % len(matched_sources)]
            if (src, dst) in existing_links:
                cap_links += 1
                continue
            if HAL.connect_jack_ports(src, dst):
                cap_links += 1

    allow_hw_monitor = bool(cfg.jack_local_monitor) and (clk_src != "system")
    if mon_inputs:
        allowed_mon_set = set(mon_sources) if (allow_hw_monitor and mon_sources) else set()
        for out_p in output_ports:
            if out_p not in allowed_mon_set:
                for dst in mon_inputs:
                    if (out_p, dst) in existing_links:
                        HAL.disconnect_jack_ports(out_p, dst)
        if allow_hw_monitor and mon_sources:
            for idx, dst in enumerate(mon_inputs):
                src = mon_sources[idx % len(mon_sources)]
                if (src, dst) in existing_links:
                    mon_links += 1
                    continue
                if HAL.connect_jack_ports(src, dst):
                    mon_links += 1

    _LAST_JACK_GRAPH_SNAPSHOT = state_sig
    _LAST_JACK_COUNTS = (cap_links, mon_links)
    return cap_links, mon_links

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


def build_ffmpeg_pipeline(srv: ServerConfig, cfg: BroadcastConfig) -> Tuple[Optional[subprocess.Popen], str]:
    """
    Avvia un singolo processo ffmpeg che cattura direttamente dalla sorgente in C:
    - Modalità JACK: ingresso nativo -f jack (32-bit float)
    - Modalità NetBSD: ingresso diretto -f s16le dal device (/dev/audio o /dev/pad0),
      con fallback automatico su sorgente sintetica lavfi sine=440Hz se il device non è apribile.
    Mappa direttamente 0:a all'encoder (in bypass bit-transparent) mentre alimenta ebur128=peak=true su stderr.
    Restituisce (processo_ffmpeg, etichetta_sorgente).
    """
    ffmpeg_bin = find_ffmpeg_bin()
    if not ffmpeg_bin:
        return None, " [FFMPEG ASSENTE]"

    codec = cfg.codec.lower()
    use_jack = (cfg.capture_backend.lower() == "jack")
    in_rate = int(cfg.sample_rate)
    if use_jack:
        jack_sr = get_jack_sample_rate()
        if jack_sr is not None:
            in_rate = jack_sr
    in_ch = max(1, min(2, int(cfg.channels)))
    out_rate, out_ch, _ = effective_output_params(cfg)

    cmd: List[str] = [
        ffmpeg_bin,
        "-hide_banner",
        "-nostats",
        "-loglevel",
        "info",
        "-fflags",
        "+nobuffer+flush_packets",
        "-flags",
        "low_delay",
    ]

    src_tag = ""
    use_native_jack_feeder = False
    if use_jack:
        if is_jack_running():
            from sonobeam_jack import is_native_libjack_available
            if not is_native_libjack_available():
                return None, " [MOTORE C ASSENTE — installa gcc/clang]"
            cmd += [
                "-thread_queue_size",
                "1024",
                "-f",
                "f32le",
                "-ar",
                str(in_rate),
                "-ac",
                str(in_ch),
                "-i",
                "pipe:0",
            ]
            use_native_jack_feeder = True
            src_tag = " [JACK 32-bit]"
        else:
            cl_layout = "mono" if in_ch == 1 else "stereo"
            cmd += ["-f", "lavfi", "-re", "-i", f"sine=frequency=440:sample_rate={in_rate}:channel_layout={cl_layout}"]
            src_tag = " [TEST 440Hz f32]"

    else:
        HAL.prepare_capture_device(cfg.audio_dev, in_rate, in_ch, blk_ms=cfg.kernel_blk_ms)
        can_open_dev = HAL.is_device_available(cfg.audio_dev)

        if can_open_dev:
            cmd += HAL.build_ffmpeg_input_args(cfg.audio_dev, in_rate, in_ch)
        else:
            cl_layout = "mono" if in_ch == 1 else "stereo"
            cmd += ["-f", "lavfi", "-re", "-i", f"sine=frequency=440:sample_rate={in_rate}:channel_layout={cl_layout}"]
            src_tag = " [TEST 440Hz]"

    # Costruzione ramo di uscita bit-transparent + misuratore EBU R128 parallelo
    rate_differs = (in_rate != out_rate)
    needs_soxr = rate_differs or (not cfg.resample_disable)
    is_lossless = codec in ("flac", "wav")
    is_float_out = (codec == "wav" and cfg.wav_sample_fmt == "pcm_f32le")
    is_s24_out = (codec == "wav" and cfg.wav_sample_fmt == "pcm_s24le") or (codec == "flac" and use_jack)
    is_integer_lossless = is_lossless and not is_float_out
    reduces_bit_depth = use_jack and is_integer_lossless
    dither_target_ok = use_jack or (not is_s24_out)
    has_dither = (cfg.dither_method != "none") and is_integer_lossless and dither_target_ok and (rate_differs or reduces_bit_depth)
    needs_fmt_convert = use_jack and is_integer_lossless

    out_chain: List[str] = []
    if needs_soxr or has_dither or needs_fmt_convert:
        aresample_opts: List[str] = []
        if needs_soxr:
            aresample_opts.extend([f"out_sample_rate={out_rate}", "resampler=soxr"])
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
        if has_dither or needs_fmt_convert:
            if is_s24_out:
                aresample_opts.extend(["out_sample_fmt=s32", "out_sample_bits=24"])
            else:
                aresample_opts.append("out_sample_fmt=s16")
            if has_dither:
                aresample_opts.append(f"dither_method={cfg.dither_method}")
        out_chain.append("aresample=" + ":".join(aresample_opts))

    if cfg.eco_low_cpu:
        if out_chain:
            cmd += [
                "-filter_complex",
                f"[0:a]{','.join(out_chain)}[enc]",
                "-map",
                "[enc]",
                "-ar",
                str(out_rate),
                "-ac",
                str(out_ch),
            ]
        else:
            cmd += ["-map", "0:a", "-ar", str(out_rate), "-ac", str(out_ch)]
    elif out_chain:
        filter_complex = (
            f"[0:a]{','.join(out_chain)}[enc];"
            f"[0:a]ebur128=peak=true:metadata=0,anullsink"
        )
        cmd += [
            "-filter_complex",
            filter_complex,
            "-map",
            "[enc]",
            "-ar",
            str(out_rate),
            "-ac",
            str(out_ch),
        ]
    else:
        cmd += [
            "-filter_complex",
            "[0:a]asplit=2[enc][eb];[eb]ebur128=peak=true:metadata=0,anullsink",
            "-map",
            "[enc]",
            "-ar",
            str(out_rate),
            "-ac",
            str(out_ch),
        ]

    if codec == "aac":
        has_fdk = detect_ffmpeg_encoders().get("fdk_aac", False)

        if has_fdk:

            cmd += ["-c:a", "libfdk_aac"]
            if cfg.aac_profile == "he_aac_v2" and out_ch >= 2:
                cmd += ["-profile:a", "aac_he_v2"]
            elif cfg.aac_profile == "he_aac":
                cmd += ["-profile:a", "aac_he"]
            else:
                cmd += ["-profile:a", "aac_low"]
            if cfg.aac_stereo_mode == "stereo":
                cmd += ["-aac_ms", "0"]
            elif cfg.aac_stereo_mode == "joint_stereo":
                cmd += ["-aac_ms", "1"]
            if cfg.aac_rate_mode == "vbr":
                cmd += ["-vbr", str(cfg.aac_vbr_q)]
            else:
                cmd += ["-b:a", f"{cfg.aac_bitrate_kbps}k"]
        else:
            cmd += ["-c:a", "aac", "-profile:a", "aac_low"]
            if cfg.aac_stereo_mode == "stereo":
                cmd += ["-aac_is", "0", "-aac_pns", "0"]
            # L'encoder AAC nativo di ffmpeg usa -b:a per garantire stabilità e rispetto della banda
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
        cmd += ["-c:a", "flac", "-compression_level", str(cfg.flac_level)]
        if is_s24_out:
            cmd += ["-bits_per_raw_sample", "24"]
        cmd += ["-f", "flac"]

    elif codec == "wav":
        cmd += ["-c:a", cfg.wav_sample_fmt, "-f", "wav"]

    else:
        cmd += ["-c:a", "aac", "-b:a", f"{cfg.bitrate_kbps}k", "-f", "adts"]

    if codec in ("opus", "vorbis"):
        cmd += ["-page_duration", "20000"]
    cmd += ["-flush_packets", "1", "pipe:1"]

    try:

        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE if use_native_jack_feeder else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
        )
        if use_native_jack_feeder:
            from sonobeam_jack import JackCaptureFeeder, query_native_jack_graph
            client_name = (cfg.jack_client_name or "SonoBeam_Capture").strip() or "SonoBeam_Capture"
            try:
                feeder = JackCaptureFeeder(client_name, in_ch, proc.stdin)
                setattr(proc, "_jack_feeder", feeder)
                target_port = f"{client_name}:input_1"
                for _ in range(25):
                    snap = query_native_jack_graph(force=True)
                    if snap is not None and target_port in snap[2]:
                        break
                    time.sleep(0.02)
                sync_jack_routing(cfg, force=True)
            except Exception:
                proc.terminate()
                return None, src_tag
        if proc.stdout is not None:
            os.set_blocking(proc.stdout.fileno(), False)
        if proc.stderr is not None:
            os.set_blocking(proc.stderr.fileno(), False)
        return proc, src_tag

    except OSError:
        return None, src_tag


def build_silence_keepalive_pipeline(cfg: BroadcastConfig) -> Optional[subprocess.Popen]:
    """Avvia un encoder leggero di silenzio digitale puro per mantenere vivo il LED giallo."""
    ffmpeg_bin = find_ffmpeg_bin()
    if not ffmpeg_bin:
        return None

    codec = cfg.codec.lower()
    out_rate, out_ch, _ = effective_output_params(cfg)
    cl_layout = "mono" if out_ch == 1 else "stereo"

    cmd: List[str] = [
        ffmpeg_bin,
        "-hide_banner",
        "-nostats",
        "-loglevel",
        "error",
        "-re",
        "-f",
        "lavfi",
        "-i",
        f"anullsrc=r={out_rate}:cl={cl_layout}",
        "-ar",
        str(out_rate),
        "-ac",
        str(out_ch),
    ]

    if codec == "aac":
        has_fdk = detect_ffmpeg_encoders().get("fdk_aac", False)
        if has_fdk:
            cmd += ["-c:a", "libfdk_aac", "-profile:a", "aac_low", "-b:a", f"{cfg.aac_bitrate_kbps}k"]
        else:
            cmd += ["-c:a", "aac", "-profile:a", "aac_low", "-b:a", f"{cfg.aac_bitrate_kbps}k"]
        cmd += ["-f", "adts"]
    elif codec == "mp3":
        cmd += ["-c:a", "libmp3lame", "-b:a", f"{cfg.mp3_bitrate_kbps}k", "-f", "mp3"]
    elif codec == "vorbis":
        cmd += ["-c:a", "libvorbis"]
        if cfg.vorbis_mode == "vbr":
            cmd += ["-q:a", str(cfg.vorbis_q)]
        else:
            cmd += ["-b:a", f"{cfg.vorbis_bitrate_kbps}k"]
        cmd += ["-f", "ogg", "-page_duration", "200000"]
    elif codec == "opus":
        cmd += ["-c:a", "libopus", "-b:a", f"{cfg.opus_bitrate_kbps}k", "-f", "ogg", "-page_duration", "200000"]
    elif codec == "flac":
        cmd += ["-c:a", "flac", "-compression_level", "0", "-f", "flac"]
    elif codec == "wav":
        cmd += ["-c:a", cfg.wav_sample_fmt, "-f", "wav"]
    else:
        cmd += ["-c:a", "libmp3lame", "-b:a", "96k", "-f", "mp3"]

    cmd += ["-flush_packets", "1", "pipe:1"]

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


def stop_encoder_process(proc: Optional[subprocess.Popen], timeout: float = 1.5) -> None:

    """Chiude prima l'eventuale JackCaptureFeeder nativo e poi arresta il processo ffmpeg."""
    if proc is None:
        return
    feeder = getattr(proc, "_jack_feeder", None)
    if feeder is not None:
        try:
            feeder.close()
        except Exception:
            pass
        setattr(proc, "_jack_feeder", None)
    if proc.poll() is None:
        try:
            proc.terminate()
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
        except OSError:
            pass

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
        self._closed: bool = False
        self._connecting_sock: Optional[socket.socket] = None
        self.needs_encoder_restart: bool = False
        self.last_conn_error: str = ""

    def is_encoder_restart_pending(self) -> bool:
        with self._lock:
            return self.needs_encoder_restart

    def consume_encoder_restart(self) -> bool:
        with self._lock:
            flag = self.needs_encoder_restart
            self.needs_encoder_restart = False
            if flag:
                self._ever_connected = False
                self._queue.clear()
                self._buffered_bytes = 0
            return flag

    def requires_stream_header(self) -> bool:
        return self.cfg.codec.lower() in ("opus", "vorbis", "flac", "wav")

    def _requires_stream_header(self) -> bool:
        return self.requires_stream_header()

    def _bitrate_for_header(self) -> int:
        _, _, eff_br = effective_output_params(self.cfg)
        if eff_br > 0:
            return eff_br
        proto = self.srv.proto.lower()
        return self.srv.quality.icecast_bitrate_kbps if proto == "icecast" else self.srv.quality.shoutcast_bitrate_kbps

    def _open_socket(self) -> Optional[socket.socket]:
        if self._closed:
            return None
        infos = socket.getaddrinfo(self.srv.host, self.srv.port, socket.AF_UNSPEC, socket.SOCK_STREAM)
        last_err: Optional[OSError] = None
        for af, socktype, proto, _canonname, sa in infos:
            if self._closed:
                return None
            s: Optional[socket.socket] = None
            try:
                s = socket.socket(af, socktype, proto)
                s.setblocking(False)
                self._connecting_sock = s
                err = s.connect_ex(sa)
                if err != 0:
                    deadline = time.monotonic() + 2.0
                    while not self._closed:
                        rem = deadline - time.monotonic()
                        if rem <= 0:
                            raise TimeoutError("Timeout connessione server")
                        _, wlist, _ = select.select([], [s], [], min(0.15, rem))
                        if wlist:
                            so_err = s.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
                            if so_err != 0:
                                raise OSError(so_err, os.strerror(so_err))
                            break
                if self._closed:
                    s.close()
                    return None
                s.setblocking(True)
                s.settimeout(3.0)
                try:
                    s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    s.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
                except OSError:
                    pass
                if bool(getattr(self.srv, "use_ssl", False)):
                    ctx = _build_ssl_context(verify=bool(getattr(self.srv, "ssl_verify", True)))
                    s = ctx.wrap_socket(s, server_hostname=self.srv.host)
                return s
            except (OSError, ssl.SSLError) as exc:
                last_err = exc
                if s is not None:
                    try:
                        s.close()
                    except OSError:
                        pass
            finally:
                self._connecting_sock = None
        if last_err is not None:
            raise last_err
        return None

    def is_connected(self) -> bool:
        with self._lock:
            if self.sock is None or self._closed:
                return False
            try:
                rlist, _, _ = select.select([self.sock], [], [], 0.0)
                if rlist:
                    peek = self.sock.recv(64, socket.MSG_PEEK)
                    if not peek:
                        self.last_conn_error = "Connessione chiusa dal server"
                        self._close_locked()
                        if self._requires_stream_header():
                            self._queue.clear()
                            self._buffered_bytes = 0
                            self.needs_encoder_restart = True
                        return False
            except (BlockingIOError, InterruptedError):
                pass
            except (OSError, ssl.SSLError) as exc:
                self.last_conn_error = str(exc)[:70] or "Connessione persa"
                self._close_locked()
                if self._requires_stream_header():
                    self._queue.clear()
                    self._buffered_bytes = 0
                    self.needs_encoder_restart = True
                return False
            return True

    def ensure_connected(self, force: bool = False) -> bool:
        """Connette o riconnette rispettando il backoff progressivo."""
        with self._lock:
            if self._closed:
                return False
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
        self.last_conn_error = ""
        if self.srv.proto.lower() == "shoutcast" and self.cfg.codec.lower() != "mp3":
            self.last_conn_error = f"Shoutcast supporta solo MP3 su connessione ICY (usa Icecast per {self.cfg.codec.upper()})"
            return False

        try:
            s = self._open_socket()
            if s is None:
                return False

            ctype = CONTENT_TYPES.get(self.cfg.codec.lower(), "audio/mpeg")
            out_rate, out_ch, _ = effective_output_params(self.cfg)
            br = self._bitrate_for_header()
            pub_flag = "1" if self.srv.public else "0"

            if self.srv.proto.lower() == "icecast":
                mount_path = self.srv.mount.strip() or "/live.opus"
                if not mount_path.startswith("/"):
                    mount_path = "/" + mount_path
                self.srv.mount = mount_path
                auth = base64.b64encode(f"{self.srv.user}:{self.srv.password}".encode("utf-8")).decode("ascii")
                req = (
                    f"SOURCE {mount_path} HTTP/1.0\r\n"
                    f"Authorization: Basic {auth}\r\n"
                    f"Content-Type: {ctype}\r\n"
                    f"User-Agent: Sonobeam/1.0.0 (NetBSD 11.1)\r\n"
                    f"ice-name: {self.srv.name}\r\n"
                    f"ice-description: {self.srv.description}\r\n"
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
            first_line = resp.splitlines()[0].strip() if resp.strip() else "Nessuna risposta"
            if self.srv.proto.lower() == "icecast":
                if "200 OK" not in resp:
                    self.last_conn_error = f"Server ha rifiutato: {first_line[:60]}"
                    s.close()
                    return False
            else:
                if "OK" not in resp and "200" not in resp:
                    self.last_conn_error = f"Shoutcast ha rifiutato: {first_line[:60]}"
                    s.close()
                    return False

            if self._requires_stream_header():
                self._queue.clear()
                self._buffered_bytes = 0

            s.settimeout(0.5)
            self._ever_connected = True
            self.sock = s
            self.last_title = ""
            if self.cfg.song_title:
                self._update_title_locked(self.cfg.song_title, force=True)
            return True
        except (OSError, ssl.SSLError) as exc:
            if not self.last_conn_error:
                self.last_conn_error = str(exc)[:70] or "Connessione fallita"
            self._close_locked()
            return False

    def _keepalive_payload(self) -> bytes:
        c = self.cfg.codec.lower()
        if c == "mp3":
            # Frame MPEG1 Layer3 128kbps 44.1kHz silenzioso valido (417 byte)
            return b"\xff\xfb\x90\x00" + (b"\x00" * 413)
        if c == "aac":
            # Header ADTS AAC-LC 48kHz stereo minimo
            return b"\xff\xf1\x4c\x80\x00\xff\xfc"
        return b""

    def send_keepalive(self) -> bool:
        """Verifica che il socket sia vivo e invia frame silenziosi di mantenimento in standby."""
        with self._lock:
            if self.sock is None or self._closed:
                return False
            try:
                rlist, _, _ = select.select([self.sock], [], [], 0.0)
                if rlist:
                    peek = self.sock.recv(64)
                    if not peek:
                        self.last_conn_error = "Connessione chiusa dal server"
                        self._close_locked()
                        return False
                ka = self._keepalive_payload()
                if ka:
                    self.sock.sendall(ka)
                elif self._requires_stream_header():
                    # Per Ogg/FLAC/WAV manteniamo il controllo socket e riapriamo pulito all'avvio stream
                    pass
                return True
            except (OSError, ssl.SSLError) as exc:
                self.last_conn_error = str(exc)[:70] or "Timeout/caduta connessione"
                self._close_locked()
                return False

    def prepare_for_stream_start(self) -> bool:
        """Prepara la connessione già aperta per l'invio dell'encoder."""
        need_settle_delay = False
        with self._lock:
            if self._closed:
                return False
            if self.sock is not None and self._requires_stream_header():
                # Chiude il socket di attesa così il nuovo encoder invia l'header Ogg/FLAC/WAV dal byte 0
                self._close_locked()
                self._ever_connected = False
                self._queue.clear()
                self._buffered_bytes = 0
                need_settle_delay = True
            if self.sock is not None:
                return True
        if need_settle_delay:
            time.sleep(0.20)
        with self._lock:
            if self._closed:
                return False
            if self.sock is not None:
                return True
            return self._connect_locked()

    def _enqueue_locked(self, data: bytes) -> bool:
        if not data:
            return True
        if self._buffered_bytes + len(data) > self._max_buffer_bytes:
            if self._requires_stream_header():
                self._close_locked()
                self._queue.clear()
                self._buffered_bytes = 0
                self.needs_encoder_restart = True
                return False
            while self._queue and (self._buffered_bytes + len(data) > self._max_buffer_bytes):
                dropped = self._queue.popleft()
                self._buffered_bytes -= len(dropped)
            if len(data) > self._max_buffer_bytes:
                return True
        self._queue.append(data)
        self._buffered_bytes += len(data)
        return True

    def _flush_queue_locked(self) -> bool:
        while self._queue and self.sock is not None:
            try:
                _, wlist, _ = select.select([], [self.sock], [], 0.0)
            except (OSError, ValueError):
                self._close_locked()
                if self._requires_stream_header():
                    self._queue.clear()
                    self._buffered_bytes = 0
                    self.needs_encoder_restart = True
                return False

            if not wlist:
                return True

            pkt = self._queue[0]
            try:
                sent = self.sock.send(pkt)
                if sent <= 0:
                    raise OSError("Connessione chiusa dal peer")
                if sent < len(pkt):
                    self._queue[0] = pkt[sent:]
                else:
                    self._queue.popleft()
                self._buffered_bytes -= sent
            except OSError:
                self._close_locked()
                if self._requires_stream_header():
                    self._queue.clear()
                    self._buffered_bytes = 0
                    self.needs_encoder_restart = True
                return False
        return self.sock is not None

    def flush(self) -> Tuple[bool, int]:
        """Drena attivamente la coda pendente verso il socket di rete."""
        with self._lock:
            if self.sock is None:
                return False, self._buffered_bytes
            ok = self._flush_queue_locked()
            return ok, self._buffered_bytes

    def send_buffered(self, data: bytes) -> Tuple[bool, int]:
        """
        Accoda e tenta di inviare i dati mantenendo un buffer limitato in caso di calo di rete.
        Per i codec con header (Ogg/FLAC/WAV), attende il riavvio pulito dell'encoder
        prima di aprire la nuova connessione al server per non inviare stream tronchi o andare in timeout.
        """
        with self._lock:
            if self._requires_stream_header():
                if self.needs_encoder_restart:
                    return False, 0
                if self.sock is None and self._ever_connected:
                    self.needs_encoder_restart = True
                    return False, 0

            if self.sock is None:
                now = time.monotonic()
                if now >= self._next_retry_at:
                    if self._connect_locked():
                        self._backoff_sec = 1.0
                        self._next_retry_at = 0.0
                    else:
                        self._next_retry_at = now + self._backoff_sec
                        self._backoff_sec = min(8.0, self._backoff_sec * 1.5)

            if self.sock is not None or not self._requires_stream_header():
                if not self._enqueue_locked(data):
                    return False, 0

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
        if not force and clean_title == self.last_title and not getattr(self, "_queued_title", ""):
            return True
        if getattr(self, "_meta_busy", False):
            self._queued_title = clean_title
            return True

        self._meta_busy = True
        self._queued_title = ""
        proto = self.srv.proto.lower()
        host = self.srv.host
        port = self.srv.port
        mount = self.srv.mount
        user = self.srv.user
        password = self.srv.password
        use_ssl = bool(getattr(self.srv, "use_ssl", False))
        ssl_verify = bool(getattr(self.srv, "ssl_verify", True))

        def _open_meta_conn():
            raw_s = socket.create_connection((host, port), timeout=3.0)
            raw_s.settimeout(3.0)
            if use_ssl:
                ctx = _build_ssl_context(verify=ssl_verify)
                return ctx.wrap_socket(raw_s, server_hostname=host)
            return raw_s

        def _send_meta_worker():
            next_title = clean_title
            while next_title:
                q_song = urllib.parse.quote(next_title, encoding="latin-1", errors="replace")
                ok = False

                try:
                    with _open_meta_conn() as ms:
                        if proto == "icecast":
                            q_mount = urllib.parse.quote(mount)
                            auth = base64.b64encode(f"{user}:{password}".encode("utf-8")).decode("ascii")
                            req = (
                                f"GET /admin/metadata?mount={q_mount}&mode=updinfo&song={q_song} HTTP/1.0\r\n"
                                f"Host: {host}:{port}\r\n"
                                f"Authorization: Basic {auth}\r\n"
                                f"User-Agent: Sonobeam/1.0.0 (NetBSD 11.1)\r\n"
                                f"\r\n"
                            )
                        else:
                            q_pass = urllib.parse.quote(password)
                            req = (
                                f"GET /admin.cgi?pass={q_pass}&sid=1&mode=updinfo&song={q_song} HTTP/1.0\r\n"
                                f"Host: {host}:{port}\r\n"
                                f"User-Agent: Mozilla/5.0 (Sonobeam/1.0.0; NetBSD 11.1)\r\n"
                                f"\r\n"
                            )
                        ms.sendall(req.encode("latin-1", errors="replace"))
                        resp_meta = ms.recv(1024).decode("latin-1", errors="ignore")
                        if "200" in resp_meta:
                            ok = True
                        elif proto != "icecast":
                            with _open_meta_conn() as ms_v1:
                                req_v1 = (
                                    f"GET /admin.cgi?pass={q_pass}&mode=updinfo&song={q_song} HTTP/1.0\r\n"
                                    f"Host: {host}:{port}\r\n"
                                    f"User-Agent: Mozilla/5.0 (Sonobeam/1.0.0; NetBSD 11.1)\r\n"
                                    f"\r\n"
                                )
                                ms_v1.sendall(req_v1.encode("latin-1", errors="replace"))
                                resp_v1 = ms_v1.recv(1024).decode("latin-1", errors="ignore")
                                ok = "200" in resp_v1
                except (OSError, ssl.SSLError):
                    ok = False

                with self._lock:
                    if ok:
                        self.last_title = next_title
                    queued = getattr(self, "_queued_title", "")
                    self._queued_title = ""
                    if queued and queued != self.last_title:
                        next_title = queued
                    else:
                        next_title = ""
                        self._meta_busy = False

        threading.Thread(target=_send_meta_worker, daemon=True).start()
        return True

    def send(self, data: bytes) -> bool:
        ok, _ = self.send_buffered(data)
        return ok

    def close(self):
        self._closed = True
        conn_ref = self._connecting_sock
        if conn_ref is not None:
            try:
                conn_ref.close()
            except OSError:
                pass
        with self._lock:
            sock_ref = self.sock
            self.sock = None
            self._queue.clear()
            self._buffered_bytes = 0
        if sock_ref is not None:
            try:
                sock_ref.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock_ref.close()
            except OSError:
                pass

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

    if cfg.lim_enable:
        cfg.lim_ceiling_db = -1.5 if t == "tx_96" else -1.0

    _, _, eff_br = effective_output_params(cfg)
    cfg.bitrate_kbps = eff_br

def serialize_full_config(srv: ServerConfig, cfg: BroadcastConfig) -> str:
    payload = {
        "version": "2.0-sonobeam-hub",
        "server": asdict(srv),
        "broadcast": asdict(cfg),
    }

    return json.dumps(payload, indent=2, ensure_ascii=False) + "\n"


def save_full_config(srv: ServerConfig, cfg: BroadcastConfig, path: str = CONFIG_PATH) -> None:
    with config_file_lock():
        atomic_write_text(path, serialize_full_config(srv, cfg), mode=0o600)

def load_full_config(path: str = CONFIG_PATH) -> Optional[Tuple[ServerConfig, BroadcastConfig]]:
    if not os.path.exists(path):
        return None
    try:
        with config_file_lock():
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
        cfg.jack_monitor_post_master = False
        if HAL.uses_system_jack_daemon():
            cfg.capture_backend = "jack"
        return srv, cfg

    except (OSError, ValueError, TypeError):
        return None


def initialize_config_env() -> None:
    ensure_secure_config_dir()
    os.makedirs(PRESETS_DIR, mode=0o700, exist_ok=True)
    default_srv = ServerConfig(mount="/live.opus")
    default_cfg = BroadcastConfig()
    if not os.path.exists(BACKUP_PATH):
        save_full_config(default_srv, default_cfg, BACKUP_PATH)
    if not os.path.exists(INIT_MARKER_PATH):
        if not os.path.exists(CONFIG_PATH):
            save_full_config(default_srv, default_cfg, CONFIG_PATH)
        if not os.path.exists(PAD_ACTIVE_PATH) and not os.path.exists(PAD_DISABLED_PATH):
            atomic_write_text(PAD_DISABLED_PATH, generate_pad_loopback_content(), mode=0o600)
        atomic_write_text(INIT_MARKER_PATH, "initialized\n", mode=0o600)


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
    ensure_secure_config_dir()
    content = generate_pad_loopback_content(pad_dev=pad_dev, sample_rate=sample_rate, channels=channels)
    if active:
        remove_if_exists(PAD_DISABLED_PATH)
        atomic_write_text(PAD_ACTIVE_PATH, content, mode=0o600)
        return PAD_ACTIVE_PATH
    remove_if_exists(PAD_ACTIVE_PATH)
    atomic_write_text(PAD_DISABLED_PATH, content, mode=0o600)
    return PAD_DISABLED_PATH

def fetch_server_listeners(srv: ServerConfig, timeout: float = 1.5) -> Optional[Tuple[int, Optional[int]]]:
    """
    Interroga il server Icecast o Shoutcast e restituisce (ascoltatori_attuali, picco_ascoltatori)
    oppure None se non raggiungibile o statistiche disabilitate.
    """
    import urllib.request
    import xml.etree.ElementTree as ET

    host = (srv.host or "").strip()
    if not host:
        return None
    port = int(srv.port or 8000)
    proto = (srv.proto or "icecast").strip().lower()
    use_ssl = bool(getattr(srv, "use_ssl", False))
    ssl_verify = bool(getattr(srv, "ssl_verify", True))
    scheme = "https" if use_ssl else "http"
    base_url = f"{scheme}://{host}:{port}"
    ssl_ctx = _build_ssl_context(verify=ssl_verify) if use_ssl else None

    def _open_url(req_obj):
        if ssl_ctx is not None:
            return urllib.request.urlopen(req_obj, timeout=timeout, context=ssl_ctx)
        return urllib.request.urlopen(req_obj, timeout=timeout)

    if proto == "icecast":
        target_mount = srv.mount.strip() or "/live.opus"
        if not target_mount.startswith("/"):
            target_mount = "/" + target_mount
        try:
            req = urllib.request.Request(
                f"{base_url}/status-json.xsl",
                headers={"User-Agent": "Sonobeam/1.2.0"},
            )
            with _open_url(req) as resp:
                raw_json = json.loads(resp.read(65536).decode("utf-8", errors="ignore"))

            icestats = raw_json.get("icestats", {})
            sources = icestats.get("source", [])
            if isinstance(sources, dict):
                sources = [sources]
            if isinstance(sources, list):
                for src in sources:
                    if not isinstance(src, dict):
                        continue
                    listenurl = str(src.get("listenurl", ""))
                    mount_field = str(src.get("mount", ""))
                    if mount_field == target_mount or listenurl.endswith(target_mount):
                        cur_l = int(src.get("listeners", 0))
                        peak_raw = src.get("listener_peak")
                        peak_l = int(peak_raw) if peak_raw is not None else None
                        return cur_l, peak_l
        except Exception:
            pass

        # Fallback su /admin/stats.xml autenticato se le statistiche JSON pubbliche sono disattivate
        try:
            auth = base64.b64encode(f"{srv.user}:{srv.password}".encode("utf-8")).decode("ascii")
            req_xml = urllib.request.Request(
                f"{base_url}/admin/stats.xml",
                headers={
                    "Authorization": f"Basic {auth}",
                    "User-Agent": "Sonobeam/1.2.0",
                },
            )
            with _open_url(req_xml) as resp_xml:
                root = ET.fromstring(resp_xml.read(65536))

            for src_el in root.findall("source"):
                if src_el.attrib.get("mount") == target_mount:
                    cur_txt = src_el.findtext("listeners")
                    peak_txt = src_el.findtext("listener_peak")
                    if cur_txt is not None:
                        cur_l = int(cur_txt.strip())
                        peak_l = int(peak_txt.strip()) if peak_txt is not None else None
                        return cur_l, peak_l
        except Exception:
            pass
        return None

    # Shoutcast v2 (/stats?json=1&sid=1) con fallback Shoutcast v1 (/7.html)
    try:
        req_sc = urllib.request.Request(
            f"{base_url}/stats?json=1&sid=1",
            headers={"User-Agent": "Mozilla/5.0 (Sonobeam/1.2.0)"},
        )
        with _open_url(req_sc) as resp_sc:
            sc_json = json.loads(resp_sc.read(32768).decode("utf-8", errors="ignore"))
        if isinstance(sc_json, dict) and "currentlisteners" in sc_json:
            cur_l = int(sc_json.get("currentlisteners", 0))
            peak_raw = sc_json.get("peaklisteners")
            peak_l = int(peak_raw) if peak_raw is not None else None
            return cur_l, peak_l
    except Exception:
        pass

    try:
        req_7 = urllib.request.Request(
            f"{base_url}/7.html",
            headers={"User-Agent": "Mozilla/5.0 (Sonobeam/1.2.0)"},
        )
        with _open_url(req_7) as resp_7:
            html_txt = resp_7.read(4096).decode("latin-1", errors="ignore")

        m_body = re.search(r"<body[^>]*>(.*?)</body>", html_txt, re.IGNORECASE | re.DOTALL)
        csv_part = (m_body.group(1) if m_body else html_txt).strip()
        parts = csv_part.split(",")
        if parts and parts[0].strip().isdigit():
            cur_l = int(parts[0].strip())
            peak_l = int(parts[2].strip()) if len(parts) > 2 and parts[2].strip().isdigit() else None
            return cur_l, peak_l
    except Exception:
        pass
    return None


def poll_strawberry_dbus(last_track: str, selected_player: str = "Strawberry") -> Optional[str]:
    _, target_bus = PLAYER_PROFILES.get(selected_player, ("", ""))
    pctl_bin = shutil.which("playerctl")
    if pctl_bin:
        p_args = [pctl_bin]
        if target_bus:
            short_name = target_bus.replace("org.mpris.MediaPlayer2.", "")
            p_args += [f"--player={short_name}"]
        else:
            p_args += ["--player=strawberry,%any"]
        try:
            status = subprocess.check_output(
                p_args + ["status"],
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=1.0,
            ).strip()
            if status == "Playing":
                raw_meta = subprocess.check_output(
                    p_args + ["metadata", "--format", "{{artist}}\t{{title}}"],
                    stderr=subprocess.DEVNULL,
                    text=True,
                    timeout=1.0,
                ).strip()
                parts = raw_meta.split("\t", 1)
                artist = parts[0].strip() if len(parts) > 0 else ""
                title = parts[1].strip() if len(parts) > 1 else ""
                track = f"{artist} - {title}" if (artist and title) else (title or artist)
                if track:
                    return track if track != last_track else None
        except (OSError, subprocess.SubprocessError):
            pass

    try:
        services_out = subprocess.check_output(
            [
                "dbus-send",
                "--session",
                "--dest=org.freedesktop.DBus",
                "--type=method_call",
                "--print-reply",
                "/org/freedesktop/DBus",
                "org.freedesktop.DBus.ListNames",
            ],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=1.5,
        )
    except (OSError, subprocess.SubprocessError):
        return None

    all_mpris = re.findall(r'"(org\.mpris\.MediaPlayer2\.[^"]+)"', services_out)
    if target_bus:
        mpris_players = [
            s for s in all_mpris
            if s == target_bus or s.startswith(f"{target_bus}.")
        ]
    else:
        mpris_players = all_mpris

    if not mpris_players:
        return None
    mpris_players.sort(key=lambda s: 0 if "strawberry" in s else 1)

    for dest in mpris_players:
        try:
            out = subprocess.check_output(
                [
                    "dbus-send",
                    "--session",
                    "--print-reply",
                    f"--dest={dest}",
                    "/org/mpris/MediaPlayer2",
                    "org.freedesktop.DBus.Properties.Get",
                    "string:org.mpris.MediaPlayer2.Player",
                    "string:Metadata",
                ],
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=1.0,
            )
            title_m = re.search(r'string "xesam:title"\s+variant\s+string "((?:\\.|[^"\\])*)"', out, re.DOTALL)
            artist_m = re.search(r'string "xesam:artist"\s+variant\s+array\s*\[\s*string "((?:\\.|[^"\\])*)"', out, re.DOTALL)
            title = " ".join(title_m.group(1).replace('\\"', '"').replace('\\\\', '\\').split()) if title_m else ""
            artist = " ".join(artist_m.group(1).replace('\\"', '"').replace('\\\\', '\\').split()) if artist_m else ""
            track = f"{artist} - {title}" if (artist and title) else (title or artist)
            if track:
                return track if track != last_track else None
        except (OSError, subprocess.SubprocessError):
            continue

    return None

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
    parser.add_argument("--description", default=None)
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
    parser.add_argument("--record", default=None)
    parser.add_argument("--title", default=None)
    parser.add_argument("--ssl", action="store_true", help="Abilita connessione cifrata SSL/TLS (HTTPS)")
    parser.add_argument("--ssl-no-verify", action="store_true", help="Accetta certificati SSL/TLS self-signed")
    parser.add_argument("--eco", action="store_true", help="Modalità Low-CPU (disattiva EBU R128 — default)")
    parser.add_argument("--ebur128", action="store_true", help="Attiva misuratore EBU R128 (solo fase di testing)")

    args = parser.parse_args()

    if args.config and args.config != CONFIG_PATH:
        custom_loaded = load_full_config(args.config)
        if custom_loaded is not None:
            base_srv, base_cfg = custom_loaded

    srv = base_srv
    cfg = base_cfg

    if args.ssl:
        srv.use_ssl = True
    if args.ssl_no_verify:
        srv.ssl_verify = False
    if args.proto is not None:
        srv.proto = args.proto
    if args.host is not None:
        srv.host = args.host
    if args.port is not None:
        srv.port = args.port
    if args.mount is not None:
        m_clean = args.mount.strip() or "/live.opus"
        srv.mount = m_clean if m_clean.startswith("/") else f"/{m_clean}"
    if args.user is not None:
        srv.user = args.user
    if args.password is not None:
        srv.password = args.password
    if args.name is not None:
        srv.name = args.name.replace("\r", "").replace("\n", "").strip() or srv.name
    if args.description is not None:
        srv.description = args.description.replace("\r", "").replace("\n", "").strip() or srv.description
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
        rate_arg = max(8000, min(192000, int(args.rate)))
        cfg.sample_rate = rate_arg
        cfg.flac_rate = rate_arg
        cfg.wav_rate = rate_arg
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
        if args.bitrate is None and cfg.active_tx_tier != "custom":
            adapt_codec_to_tier(cfg, cfg.active_tx_tier)

    if args.bitrate is not None:
        cfg.active_tx_tier = "custom"
        cfg.bitrate_kbps = args.bitrate
        cfg.opus_bitrate_kbps = args.bitrate
        cfg.vorbis_bitrate_kbps = args.bitrate
        cfg.aac_bitrate_kbps = args.bitrate
        cfg.mp3_bitrate_kbps = args.bitrate
        if cfg.vorbis_mode == "vbr":
            cfg.vorbis_mode = "abr"
        if cfg.aac_rate_mode == "vbr":
            cfg.aac_rate_mode = "cbr"
        if cfg.mp3_mode == "vbr":
            cfg.mp3_mode = "cbr"

    _, _, sync_br = effective_output_params(cfg)
    cfg.bitrate_kbps = sync_br
    srv.quality.icecast_bitrate_kbps = sync_br
    srv.quality.shoutcast_bitrate_kbps = sync_br
    if args.blk_ms is not None:
        cfg.kernel_blk_ms = args.blk_ms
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
    manual_cli_title = args.title is not None
    if manual_cli_title:
        cfg.song_title = args.title
    if args.eco:
        cfg.eco_low_cpu = True
    if args.ebur128:
        cfg.eco_low_cpu = False

    def _open_rec_segment(base_path: str, part_idx: int):

        if not cfg.record_local or not base_path:
            return None
        stem, ext = os.path.splitext(base_path)
        target = base_path if (part_idx == 0 and not os.path.exists(base_path)) else f"{stem}_{time.strftime('%Y%m%d_%H%M%S')}_part{part_idx}{ext}"

        try:
            return open(target, "wb")
        except OSError as exc:
            sys.stderr.write(f"[AVVISO] Impossibile aprire registrazione {target}: {exc}\n")
            return None

    if srv.proto.lower() == "shoutcast" and cfg.codec.lower() != "mp3":
        sys.stderr.write(
            f"[ERRORE FATALE] Shoutcast supporta solo MP3 su connessione ICY standard "
            f"(usa --proto icecast per {cfg.codec.upper()} oppure --codec mp3).\n"
        )
        sys.exit(1)

    clk_src = (getattr(cfg, "clock_source", "audio") or "audio").strip().lower()
    cli_jack_proc: Optional[subprocess.Popen] = None
    if clk_src == "system" and not HAL.uses_system_jack_daemon():
        cfg.capture_backend = "jack"
        cfg.jack_driver = "dummy"
        if not is_jack_running():
            cli_jack_proc, _ = start_jack_server(
                driver="dummy",
                sample_rate=int(cfg.sample_rate),
                period=int(cfg.jack_period),
                nperiods=int(cfg.jack_nperiods),
                device=HAL.default_device,
                realtime=bool(cfg.jack_realtime),
            )
            ensure_persistent_jack_hub("SonoBeam_Hub")

    HAL.apply_clock_source(clk_src, int(cfg.sample_rate))
    if clk_src == "system" and is_jack_running():
        time.sleep(0.25)
        sync_jack_routing(cfg, force=True)

    sender = BroadcastSender(srv, cfg)

    connected = sender.ensure_connected(force=True)

    use_jack = (cfg.capture_backend.lower() == "jack")
    rec_part = 0
    rec_fp = _open_rec_segment(cfg.record_path, rec_part)
    enc_proc, src_tag = build_ffmpeg_pipeline(srv, cfg)
    if use_jack and enc_proc is not None:
        time.sleep(0.15)
        sync_jack_routing(cfg)

    vu = VuMeterState()
    q_bytes = 0
    stderr_buf = ""
    last_ffmpeg_err = ""
    enc_backoff_sec = 0.25
    next_enc_retry = 0.0
    enc_produced_data = False
    last_dbus_poll = 0.0
    last_dbus_track = ""
    pending_dbus_track: Optional[str] = None
    dbus_lock = threading.Lock()
    dbus_busy = False
    dbus_result: Optional[str] = None
    last_listeners_poll = 0.0
    listeners_lock = threading.Lock()
    listeners_busy = False
    listeners_disp = "N/D"
    last_jack_route = time.monotonic()
    last_fallback_probe = time.monotonic()
    last_ui_draw = 0.0
    voice_was_active = is_voice_lock_alive()
    event_bus = SonoBeamEventBus("cli")

    def _rotate_rec_segment():
        nonlocal rec_fp, rec_part
        if rec_fp is not None:
            try:
                rec_fp.close()
            except OSError:
                pass
            rec_fp = None
            rec_part += 1

    try:
        while RUNNING:
            now = time.monotonic()
            if enc_proc is not None and "[TEST 440Hz" in src_tag and (now - last_fallback_probe >= 2.0):
                last_fallback_probe = now
                source_ready = False
                if use_jack:
                    source_ready = is_jack_running()
                else:
                    source_ready = HAL.is_device_available(cfg.audio_dev)

                if source_ready:
                    stop_encoder_process(enc_proc)
                    enc_proc = None
                    stderr_buf = ""
                    next_enc_retry = 0.0
                    _rotate_rec_segment()

            if cfg.auto_dbus and (now - last_dbus_poll >= 1.5):
                with dbus_lock:
                    can_start_dbus = not dbus_busy
                    if can_start_dbus:
                        dbus_busy = True
                        last_dbus_poll = now
                        prev_track_snap = last_dbus_track

                if can_start_dbus:
                    def _cli_dbus_worker(prev_tr: str, sel_pl: str = cfg.selected_player):
                        nonlocal dbus_busy, dbus_result
                        song_found = poll_strawberry_dbus(prev_tr, sel_pl)
                        with dbus_lock:
                            if song_found:
                                dbus_result = song_found
                            dbus_busy = False

                    threading.Thread(target=_cli_dbus_worker, args=(prev_track_snap,), daemon=True).start()

            with dbus_lock:
                dbus_song = dbus_result
                dbus_result = None

            if dbus_song:
                if manual_cli_title and not last_dbus_track:
                    last_dbus_track = dbus_song
                else:
                    manual_cli_title = False
                    last_dbus_track = dbus_song
                    pending_dbus_track = dbus_song

            if pending_dbus_track and sender.is_connected():
                if sender.update_song_title(pending_dbus_track):
                    pending_dbus_track = None

            if use_jack and "[TEST 440Hz" not in src_tag:
                ev_list = event_bus.drain_events()
                if ev_list:
                    voice_alive = is_voice_lock_alive()
                    if voice_was_active and not voice_alive:
                        reloaded = load_full_config(args.config)
                        if reloaded is not None:
                            cfg.jack_local_monitor = bool(reloaded[1].jack_local_monitor)
                    voice_was_active = voice_alive
                    sync_jack_routing(cfg, force=True)
                else:
                    from sonobeam_jack import get_native_jack_graph_epoch
                    cur_ep = get_native_jack_graph_epoch()
                    if (
                        cur_ep > 0
                        and cur_ep != getattr(main, "_last_cli_jack_epoch", -1)
                        and (now - getattr(main, "_last_cli_jack_route_at", 0.0) >= 0.40)
                    ):
                        main._last_cli_jack_epoch = cur_ep
                        main._last_cli_jack_route_at = now
                        sync_jack_routing(cfg, force=True)

            if sender.consume_encoder_restart():
                if enc_proc is not None:
                    stop_encoder_process(enc_proc)
                    enc_proc = None
                stderr_buf = ""
                next_enc_retry = 0.0
                _rotate_rec_segment()

            if enc_proc is not None and enc_proc.poll() is not None:
                if enc_proc.stderr is not None:
                    try:
                        rem_err = os.read(enc_proc.stderr.fileno(), 16384)
                        if rem_err:
                            stderr_buf += rem_err.decode("utf-8", errors="ignore")
                            for ln in re.split(r"[\r\n]+", stderr_buf):
                                if not parse_ebur128_stderr_line(vu, ln):
                                    err_msg = extract_ffmpeg_error_line(ln)
                                    if err_msg:
                                        last_ffmpeg_err = err_msg
                            stderr_buf = ""
                    except (BlockingIOError, OSError):
                        pass
                if not enc_produced_data:
                    next_enc_retry = now + enc_backoff_sec
                    enc_backoff_sec = min(4.0, enc_backoff_sec * 1.5)
                else:
                    _rotate_rec_segment()
                enc_proc = None

            if enc_proc is None and now >= next_enc_retry:
                if sender.requires_stream_header() and not sender.is_connected():
                    if not sender.ensure_connected():
                        time.sleep(0.05)
                        continue
                enc_proc, src_tag = build_ffmpeg_pipeline(srv, cfg)
                stderr_buf = ""
                enc_produced_data = False
                if enc_proc is None:
                    last_ffmpeg_err = "Binario ffmpeg6/ffmpeg non trovato nel sistema"
                    next_enc_retry = now + enc_backoff_sec
                    enc_backoff_sec = min(4.0, enc_backoff_sec * 1.5)
                elif use_jack:
                    time.sleep(0.15)
                    sync_jack_routing(cfg)

            watch_fds = []
            if enc_proc is not None:
                if enc_proc.stdout is not None:
                    watch_fds.append(enc_proc.stdout)
                if enc_proc.stderr is not None:
                    watch_fds.append(enc_proc.stderr)

            if watch_fds:
                rlist, _, _ = select.select(watch_fds, [], [], 0.05)
                if enc_proc is not None and enc_proc.stderr in rlist:
                    try:
                        err_raw = os.read(enc_proc.stderr.fileno(), 8192)
                        if err_raw:
                            stderr_buf += err_raw.decode("utf-8", errors="ignore")
                            lines = re.split(r"[\r\n]+", stderr_buf)
                            stderr_buf = lines[-1]
                            for ln in lines[:-1]:
                                if not parse_ebur128_stderr_line(vu, ln):
                                    err_msg = extract_ffmpeg_error_line(ln)
                                    if err_msg:
                                        last_ffmpeg_err = err_msg

                    except (BlockingIOError, OSError):
                        pass

                if enc_proc is not None and enc_proc.stdout in rlist:
                    for _ in range(8):
                        if sender.is_encoder_restart_pending():
                            break

                        try:
                            encoded = os.read(enc_proc.stdout.fileno(), 16384)
                        except BlockingIOError:
                            break
                        except OSError:
                            encoded = b""
                        if not encoded:
                            if enc_proc.poll() is not None:
                                if not enc_produced_data:
                                    next_enc_retry = time.monotonic() + enc_backoff_sec
                                    enc_backoff_sec = min(4.0, enc_backoff_sec * 1.5)
                                enc_proc = None
                            break
                        enc_produced_data = True
                        enc_backoff_sec = 0.25
                        last_ffmpeg_err = ""
                        if sender.is_encoder_restart_pending():
                            break
                        connected, q_bytes = sender.send_buffered(encoded)
                        if sender.is_encoder_restart_pending():
                            break
                        if cfg.record_local and rec_fp is None:
                            rec_fp = _open_rec_segment(cfg.record_path, rec_part)
                        if rec_fp:
                            rec_fp.write(encoded)

                if q_bytes > 0 and not sender.is_encoder_restart_pending():
                    connected, q_bytes = sender.flush()
            else:
                if q_bytes > 0 and not sender.is_encoder_restart_pending():
                    connected, q_bytes = sender.flush()
                time.sleep(0.05)

            if connected and (now - last_listeners_poll >= 4.0):
                with listeners_lock:
                    can_poll_lst = not listeners_busy
                    if can_poll_lst:
                        listeners_busy = True
                        last_listeners_poll = now
                if can_poll_lst:
                    def _cli_listeners_worker():
                        nonlocal listeners_busy, listeners_disp
                        res_str = "N/D"
                        try:
                            stats = fetch_server_listeners(srv)
                            if stats is not None:
                                cur_l, peak_l = stats
                                res_str = f"{cur_l} (Peak: {peak_l})" if peak_l is not None else f"{cur_l}"
                        finally:
                            with listeners_lock:
                                listeners_disp = res_str
                                listeners_busy = False

                    threading.Thread(target=_cli_listeners_worker, daemon=True).start()

            if now - last_ui_draw >= 0.15:
                last_ui_draw = now
                with listeners_lock:
                    cur_lst_txt = listeners_disp if connected else "Offline"
                sys.stdout.write("\033[H\033[J")
                sys.stdout.write("=== SonoBeam PYTHON (NetBSD 11.1 — Zero-PCM Bit-Transparent) ===\n")
                sys.stdout.write(
                    f"Server : {srv.proto.upper()} {srv.name} — {srv.host}:{srv.port}{srv.mount} "
                    f"({'CONNECTED' if connected and not last_ffmpeg_err else 'RECONNECTING'}) | Buf: {q_bytes // 1024} KB | Listeners: {cur_lst_txt}\n"
                )
                if last_ffmpeg_err:
                    detail_line = f"ERRORE ENCODER: {last_ffmpeg_err}"
                elif sender.last_conn_error:
                    detail_line = f"ERRORE SERVER: {sender.last_conn_error}"
                else:
                    detail_line = f"{effective_quality_summary(srv, cfg)}{src_tag}"

                sys.stdout.write(f"Detail : {detail_line}\n")
                sys.stdout.write(f"Loudn. : M {vu.momentary_lufs:6.1f} LUFS | I {vu.integrated_lufs:6.1f} LUFS (EBU R128)\n")
                sys.stdout.write(f"Title  : {cfg.song_title}\n\n")
                sys.stdout.write(render_vu_bar("L", vu.rms_db[0], vu.peak_hold_db[0]) + "\n")
                if cfg.channels >= 2:
                    sys.stdout.write(render_vu_bar("R", vu.rms_db[1], vu.peak_hold_db[1]) + "\n")
                sys.stdout.write("\nPremi Ctrl+C per fermare.\n")
                sys.stdout.flush()
    finally:
        event_bus.close()
        if enc_proc:
            stop_encoder_process(enc_proc)
            enc_proc = None

        if rec_fp:
            try:
                rec_fp.close()
            except OSError:
                pass
        sender.close()
        from sonobeam_jack import close_native_jack_probe
        stop_persistent_jack_hub()
        close_native_jack_probe()
        if cli_jack_proc is not None and not is_voice_lock_alive():
            stop_jack_server(cli_jack_proc)
        try:
            HAL.apply_clock_source("audio", int(cfg.sample_rate))
        except Exception:
            pass

if __name__ == "__main__":

    main()

