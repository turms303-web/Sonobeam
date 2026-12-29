#!/usr/bin/env python3
"""
SonoBeam_voice.py - Pannello Autonomo Regia Vocale & Auto-Ducking (NetBSD 11.1)
Gestisce fino a 2 microfoni USB indipendenti con compensazione anti-drift (aresample=async=1)
e sidechain ducking sulla musica, inserendosi in serie via JACK prima di SonoBeam_Capture.
"""

from contextlib import contextmanager
from dataclasses import asdict, dataclass
import fcntl
import json
import os
import re
import select
import shutil
import signal
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import messagebox, ttk
from typing import List, Optional, Tuple

BASE_CONFIG_DIR = os.path.expanduser("~/.config/sonobeam")
VOICE_CONFIG_PATH = os.path.join(BASE_CONFIG_DIR, "voice_mixer.conf")
MAIN_CONFIG_PATH = os.path.join(BASE_CONFIG_DIR, "sonobeam.conf")
VOICE_LOCK_PATH = os.path.join(BASE_CONFIG_DIR, ".voice-bus-active")
CONFIG_LOCK_PATH = os.path.join(BASE_CONFIG_DIR, ".config.lock")

@contextmanager
def _config_file_lock():
    """Lock inter-processo condiviso con Sonobeam.py per accesso sicuro ai file .conf."""
    os.makedirs(BASE_CONFIG_DIR, exist_ok=True)
    fd = os.open(CONFIG_LOCK_PATH, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

@dataclass
class VoiceMixerConfig:
    sample_rate: int = 48000
    jack_bus_name: str = "SonoBeam_VoiceBus"
    music_source_pattern: str = "strawberry|gst-launch|jackaudiosink"
    capture_target_prefix: str = "SonoBeam_Capture"
    local_monitor: bool = True
    monitor_target_prefix: str = "system:playback"

    # Microfono 1 (Conduttore)
    mic1_enable: bool = True
    mic1_mute: bool = False
    mic1_device: str = "/dev/audio1"
    mic1_channels: int = 1
    mic1_gain_db: float = 0.0

    # Microfono 2 (Ospite)
    mic2_enable: bool = False
    mic2_mute: bool = False
    mic2_device: str = "/dev/audio2"
    mic2_channels: int = 1
    mic2_gain_db: float = 0.0

    # Parametri Auto-Ducking (Sidechain)
    duck_enable: bool = True
    duck_threshold_db: float = -28.0
    duck_reduction_db: float = -12.0
    duck_attack_ms: float = 20.0
    duck_release_ms: float = 450.0


def _atomic_write_json(path: str, payload: dict) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp_path = f"{path}.tmp.{os.getpid()}.{threading.get_ident()}"
    try:
        with open(tmp_path, "w", encoding="utf-8") as fp:
            fp.write(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
            fp.flush()
            os.fsync(fp.fileno())
        os.replace(tmp_path, path)
    finally:
        if os.path.lexists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


def save_voice_config(cfg: VoiceMixerConfig, path: str = VOICE_CONFIG_PATH) -> None:
    with _config_file_lock():
        _atomic_write_json(path, asdict(cfg))
        if os.path.exists(MAIN_CONFIG_PATH):
            try:
                with open(MAIN_CONFIG_PATH, "r", encoding="utf-8") as fp:
                    main_raw = json.load(fp)
                brd = main_raw.get("broadcast")
                if isinstance(brd, dict) and bool(brd.get("jack_local_monitor")) != bool(cfg.local_monitor):
                    brd["jack_local_monitor"] = bool(cfg.local_monitor)
                    _atomic_write_json(MAIN_CONFIG_PATH, main_raw)

            except (OSError, ValueError, TypeError):
                pass

def _sync_from_main_sonobeam_conf(cfg: VoiceMixerConfig, preserve_runtime_monitor: bool = False) -> VoiceMixerConfig:
    """Allinea sample rate, monitor locale, client target e pattern sorgente da sonobeam.conf."""
    if not os.path.exists(MAIN_CONFIG_PATH):
        return cfg
    try:
        with _config_file_lock():
            with open(MAIN_CONFIG_PATH, "r", encoding="utf-8") as fp:
                main_raw = json.load(fp)
        brd = main_raw.get("broadcast", {})
        if isinstance(brd, dict):
            if "sample_rate" in brd:
                cfg.sample_rate = max(8000, min(192000, int(brd["sample_rate"])))
            if not preserve_runtime_monitor and "jack_local_monitor" in brd:
                cfg.local_monitor = bool(brd["jack_local_monitor"])
            if brd.get("jack_client_name"):
                cfg.capture_target_prefix = str(brd["jack_client_name"]).strip()
            if brd.get("jack_monitor_target"):
                cfg.monitor_target_prefix = str(brd["jack_monitor_target"]).strip()
            if brd.get("jack_source_pattern"):
                cleaned = re.sub(r"\bSonoBeam_VoiceBus(?:_Out|_In)?\|?", "", str(brd["jack_source_pattern"])).strip("|")
                if cleaned:
                    cfg.music_source_pattern = cleaned
    except (OSError, ValueError, TypeError):
        pass
    return cfg

def load_voice_config(path: str = VOICE_CONFIG_PATH) -> VoiceMixerConfig:
    cfg = VoiceMixerConfig()
    if os.path.exists(path):
        try:
            with _config_file_lock():
                with open(path, "r", encoding="utf-8") as fp:
                    raw = json.load(fp)
            valid = {k: v for k, v in raw.items() if k in VoiceMixerConfig.__dataclass_fields__}
            cfg = VoiceMixerConfig(**valid)
        except (OSError, ValueError, TypeError):
            cfg = VoiceMixerConfig()
    return _sync_from_main_sonobeam_conf(cfg)

def find_ffmpeg_bin() -> Optional[str]:
    for candidate in ("ffmpeg6", "ffmpeg", "ffmpeg4"):
        path = shutil.which(candidate)
        if path:
            return path
    return None


def is_jack_running() -> bool:
    lsp_bin = shutil.which("jack_lsp")
    if not lsp_bin:
        return False
    try:
        res = subprocess.run([lsp_bin], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=1.5, check=False)
        return res.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def get_jack_sample_rate() -> Optional[int]:
    sr_bin = shutil.which("jack_samplerate")
    if not sr_bin:
        return None
    try:
        res = subprocess.run([sr_bin], capture_output=True, text=True, timeout=1.5, check=False)
        if res.returncode == 0:
            val = int(res.stdout.strip())
            if 8000 <= val <= 192000:
                return val
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return None

def _device_supports_capture(dev_path: str) -> bool:
    audioctl_bin = shutil.which("audioctl")
    if not audioctl_bin:
        return os.path.exists(dev_path)
    try:
        res = subprocess.run(
            [audioctl_bin, "-d", dev_path, "props"],
            capture_output=True,
            text=True,
            timeout=1.5,
            check=False,
        )
        return res.returncode == 0 and ("capture" in res.stdout.lower())
    except (OSError, subprocess.SubprocessError):
        return False


def detect_usb_audio_devices() -> List[Tuple[str, str]]:
    """Individua i dispositivi audio USB con capacità di registrazione su NetBSD (escludendo HDMI/play-only)."""
    found: List[Tuple[str, str]] = []
    acfg_bin = shutil.which("audiocfg")
    if acfg_bin:
        try:
            res = subprocess.run([acfg_bin, "list"], capture_output=True, text=True, timeout=2.0, check=False)
            for line in res.stdout.splitlines():
                m = re.match(r"^\s*(\d+):\s*\[.\]\s*(.+)$", line)
                if m:
                    idx = int(m.group(1))
                    desc = m.group(2).strip()
                    low = desc.lower()
                    if "play only" in low or "hdmi" in low or "displayport" in low:
                        continue
                    dev_path = f"/dev/audio{idx}"
                    if (idx >= 1 or "usb" in low) and ("rec" in low or _device_supports_capture(dev_path)):
                        found.append((dev_path, desc))
        except (OSError, subprocess.SubprocessError):
            pass
    if not found:
        for idx in (1, 2, 3, 4):
            dev = f"/dev/audio{idx}"
            if os.path.exists(dev) and _device_supports_capture(dev):
                found.append((dev, f"Dispositivo Audio USB #{idx}"))
    return found

def _port_sort_key(port_name: str) -> Tuple[int, str]:
    low = port_name.lower()
    m = re.search(r"(\d+)$", low)
    if m:
        return (int(m.group(1)), low)
    if low.endswith(("_fl", ":fl", "_l", ":l", "left")):
        return (1, low)
    if low.endswith(("_fr", ":fr", "_r", ":r", "right")):
        return (2, low)
    return (99, low)


_LAST_VOICE_JACK_SNAPSHOT: str = ""
_LAST_VOICE_JACK_COUNTS: Tuple[int, int] = (0, 0)


def _select_primary_music_client(matched_ports: List[str]) -> List[str]:
    """Seleziona le porte del client musicale prioritario (es. strawberry prima di gst-launch)."""
    if not matched_ports:
        return []
    clients: List[str] = []
    for p in matched_ports:
        c = p.split(":", 1)[0] + ":"
        if c not in clients:
            clients.append(c)
    chosen = next((c for c in clients if "strawberry" in c.lower()), clients[0])
    return sorted([p for p in matched_ports if p.startswith(chosen)], key=_port_sort_key)


def route_voice_bus_in_series(
    cfg: VoiceMixerConfig,
    active: bool,
    force: bool = False,
    restore_monitor_override: Optional[bool] = None,
) -> Tuple[int, int]:

    """
    Se active=True: inserisce SonoBeam_VoiceBus in serie tra Strawberry e SonoBeam_Capture,
    scollegando l'eventuale collegamento diretto Strawberry -> SonoBeam_Capture.
    Se active=False: scollega il bus voce e ripristina Strawberry -> SonoBeam_Capture.
    """
    global _LAST_VOICE_JACK_SNAPSHOT, _LAST_VOICE_JACK_COUNTS

    lsp_bin = shutil.which("jack_lsp")
    conn_bin = shutil.which("jack_connect")
    disc_bin = shutil.which("jack_disconnect")
    if not lsp_bin or not conn_bin or not disc_bin:
        return 0, 0

    try:
        res = subprocess.run([lsp_bin, "-c", "-p"], capture_output=True, text=True, timeout=1.5, check=False)
        if res.returncode != 0:
            _LAST_VOICE_JACK_SNAPSHOT = ""
            return 0, 0
    except (OSError, subprocess.SubprocessError):
        return 0, 0

    state_sig = f"{res.stdout}|{active}|{cfg.jack_bus_name}|{cfg.music_source_pattern}|{cfg.capture_target_prefix}|{cfg.local_monitor}|{cfg.monitor_target_prefix}"
    if active and not force and state_sig == _LAST_VOICE_JACK_SNAPSHOT:
        return _LAST_VOICE_JACK_COUNTS

    out_ports: List[str] = []
    in_ports: List[str] = []
    links: set[Tuple[str, str]] = set()
    cur: Optional[str] = None

    for line in res.stdout.splitlines():
        if not line.startswith((" ", "\t")):
            cur = line.strip()
        elif cur:
            st = line.strip()
            if st.startswith("properties:"):
                props = st.split(":", 1)[1]
                if "output" in props:
                    out_ports.append(cur)
                if "input" in props:
                    in_ports.append(cur)
            elif ":" in st:
                links.add((cur, st))
                links.add((st, cur))

    bus_base = cfg.jack_bus_name.strip() or "SonoBeam_VoiceBus"
    bus_prefix = f"{bus_base}:"
    bus_in_prefix = f"{bus_base}_In:"
    bus_out_prefix = f"{bus_base}_Out:"
    cap_prefix = f"{cfg.capture_target_prefix.strip()}:"
    mon_prefix = f"{cfg.monitor_target_prefix.strip()}:"

    pat_raw = (cfg.music_source_pattern or "strawberry|gst-launch|jackaudiosink").strip()
    try:
        src_rx = re.compile(pat_raw, re.IGNORECASE)
    except re.error:
        src_rx = re.compile(re.escape(pat_raw), re.IGNORECASE)

    candidate_music = [
        p for p in out_ports
        if not p.startswith((bus_prefix, bus_in_prefix, bus_out_prefix, cap_prefix, "SonoBeam_EQ_"))
    ]
    eq_music_outs = sorted(
        [p for p in out_ports if p.startswith("SonoBeam_EQ_Music_Out:")],
        key=_port_sort_key,
    )
    if eq_music_outs:
        matched_music = eq_music_outs
        music_sources = eq_music_outs
    else:
        matched_music = [p for p in candidate_music if src_rx.search(p)]
        if not matched_music and "system:capture" not in pat_raw.lower():
            matched_music = [p for p in candidate_music if not p.startswith("system:")]
        music_sources = _select_primary_music_client(matched_music)

    bus_inputs = sorted([p for p in in_ports if p.startswith(bus_in_prefix)], key=_port_sort_key)
    bus_outputs = sorted([p for p in out_ports if p.startswith(bus_out_prefix)], key=_port_sort_key)
    cap_inputs = sorted([p for p in in_ports if p.startswith(cap_prefix)], key=_port_sort_key)
    mon_inputs = sorted([p for p in in_ports if p.startswith(mon_prefix)], key=_port_sort_key)

    in_links = 0
    out_links = 0

    if active:
        if not bus_inputs or not bus_outputs:
            _LAST_VOICE_JACK_SNAPSHOT = ""
            return 0, 0

        # 1. Scollega qualsiasi cavo diretto Musica -> SonoBeam_Capture e Musica -> monitor per evitare doppio audio
        all_direct_sources = sorted(set(matched_music + music_sources), key=_port_sort_key)
        for m_src in all_direct_sources:
            for dst_port in cap_inputs + mon_inputs:
                if (m_src, dst_port) in links:
                    subprocess.run([disc_bin, m_src, dst_port], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=1.0, check=False)

        # Assicura che nessun'altra porta diversa da SonoBeam_VoiceBus_Out resti collegata a SonoBeam_Capture
        for out_p in out_ports:
            if out_p.startswith(bus_out_prefix):
                continue
            for dst_port in cap_inputs:
                if (out_p, dst_port) in links:
                    subprocess.run([disc_bin, out_p, dst_port], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=1.0, check=False)

        # 2. Collega Musica -> SonoBeam_VoiceBus_In
        if music_sources and bus_inputs:
            for idx, dst in enumerate(bus_inputs):
                src = music_sources[idx % len(music_sources)]
                if (src, dst) not in links:
                    r = subprocess.run([conn_bin, src, dst], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=1.0, check=False)
                    if r.returncode == 0:
                        in_links += 1
                else:
                    in_links += 1

        # 3. Collega SonoBeam_VoiceBus_Out -> SonoBeam_Capture (canale singolo se Capture è Mono per evitare +6 dB clipping)
        if bus_outputs and cap_inputs:
            if len(cap_inputs) == 1 and len(bus_outputs) >= 2:
                dst = cap_inputs[0]
                primary_src = bus_outputs[0]
                for extra_src in bus_outputs[1:]:
                    if (extra_src, dst) in links:
                        subprocess.run([disc_bin, extra_src, dst], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=1.0, check=False)
                if (primary_src, dst) not in links:
                    r = subprocess.run([conn_bin, primary_src, dst], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=1.0, check=False)
                    if r.returncode == 0:
                        out_links += 1
                else:
                    out_links += 1
            else:
                for idx, dst in enumerate(cap_inputs):
                    src = bus_outputs[idx % len(bus_outputs)]
                    if (src, dst) not in links:
                        r = subprocess.run([conn_bin, src, dst], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=1.0, check=False)
                        if r.returncode == 0:
                            out_links += 1
                    else:
                        out_links += 1

        # 4. Invia il mix finale SonoBeam_VoiceBus_Out -> system:playback (o scollega se Monitor disattivo)
        if bus_outputs and mon_inputs:
            if cfg.local_monitor:
                for idx, dst in enumerate(mon_inputs):
                    src = bus_outputs[idx % len(bus_outputs)]
                    if (src, dst) not in links:
                        subprocess.run([conn_bin, src, dst], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=1.0, check=False)
            else:
                for src in bus_outputs:
                    for dst in mon_inputs:
                        if (src, dst) in links:
                            subprocess.run([disc_bin, src, dst], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=1.0, check=False)

        # 5. Collega gli eventuali EQ microfonici (SonoBeam_EQ_Mic1_Out / Mic2_Out) ai rispettivi ingressi del bus voce
        for mic_tag in ("Mic1", "Mic2"):
            eq_m_out = sorted([p for p in out_ports if p.startswith(f"SonoBeam_EQ_{mic_tag}_Out:")], key=_port_sort_key)
            vmix_m_in = sorted([p for p in in_ports if p.startswith(f"{bus_base}_{mic_tag}_In:")], key=_port_sort_key)
            if eq_m_out and vmix_m_in:
                for idx, dst in enumerate(vmix_m_in):
                    src = eq_m_out[idx % len(eq_m_out)]
                    if (src, dst) not in links:
                        subprocess.run([conn_bin, src, dst], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=1.0, check=False)

        _LAST_VOICE_JACK_SNAPSHOT = state_sig
        _LAST_VOICE_JACK_COUNTS = (in_links, out_links)
    else:
        _LAST_VOICE_JACK_SNAPSHOT = ""
        _LAST_VOICE_JACK_COUNTS = (0, 0)
        restore_monitor = bool(cfg.local_monitor)

        if os.path.exists(MAIN_CONFIG_PATH):
            try:
                with _config_file_lock():
                    with open(MAIN_CONFIG_PATH, "r", encoding="utf-8") as fp:
                        main_raw = json.load(fp)
                    brd = main_raw.get("broadcast")
                    if isinstance(brd, dict):
                        if "jack_local_monitor" in brd:
                            restore_monitor = bool(brd["jack_local_monitor"])
                        elif restore_monitor_override is not None:
                            restore_monitor = bool(restore_monitor_override)
                        if bool(brd.get("jack_local_monitor")) != restore_monitor:
                            brd["jack_local_monitor"] = restore_monitor
                            _atomic_write_json(MAIN_CONFIG_PATH, main_raw)
            except (OSError, ValueError, TypeError):
                if restore_monitor_override is not None:
                    restore_monitor = bool(restore_monitor_override)

        # Ripristina collegamento diretto Musica -> SonoBeam_Capture
        if music_sources and cap_inputs:
            for idx, dst in enumerate(cap_inputs):
                src = music_sources[idx % len(music_sources)]
                if (src, dst) not in links:
                    subprocess.run([conn_bin, src, dst], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=1.0, check=False)

        # Ripristina o scollega Musica -> system:playback in base allo stato reale di Monitor
        if music_sources and mon_inputs:
            if restore_monitor:
                for idx, dst in enumerate(mon_inputs):
                    src = music_sources[idx % len(music_sources)]
                    if (src, dst) not in links:
                        subprocess.run([conn_bin, src, dst], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=1.0, check=False)
            else:
                for src in music_sources:
                    for dst in mon_inputs:
                        if (src, dst) in links:
                            subprocess.run([disc_bin, src, dst], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=1.0, check=False)

    return in_links, out_links

def _configure_mic_dev(dev_path: str, rate: int, channels: int) -> None:
    audioctl_bin = shutil.which("audioctl")
    if not audioctl_bin:
        return
    cmd = [
        audioctl_bin,
        "-d",
        dev_path,
        "-w",
        f"record.rate={int(rate)}",
        f"record.channels={int(channels)}",
        "record.precision=16",
        "record.encoding=slinear_le",
        "record.blk_ms=20",
    ]
    try:
        res = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=1.5, check=False)
        if res.returncode != 0:
            subprocess.run(cmd[:-1], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=1.5, check=False)
    except (OSError, subprocess.SubprocessError):
        pass


def _detect_active_eq_mics() -> set[int]:
    """Rileva se SonoBeam_EQ_Mic1 o SonoBeam_EQ_Mic2 sono attivi (via lock PID o porte JACK)."""
    found: set[int] = set()
    for mic_idx in (1, 2):
        flag_p = os.path.join(BASE_CONFIG_DIR, f".eq-mic{mic_idx}-active")
        if os.path.lexists(flag_p):
            try:
                with open(flag_p, "r", encoding="utf-8") as fp:
                    pid = int(fp.read().strip())
                if pid > 0:
                    os.kill(pid, 0)
                    found.add(mic_idx)
                    continue
            except PermissionError:
                found.add(mic_idx)
                continue
            except (OSError, ValueError):
                try:
                    os.remove(flag_p)
                except OSError:
                    pass

    lsp_bin = shutil.which("jack_lsp")
    if lsp_bin:
        try:
            res = subprocess.run([lsp_bin], capture_output=True, text=True, timeout=1.0, check=False)
            if res.returncode == 0:
                if "SonoBeam_EQ_Mic1_Out:" in res.stdout:
                    found.add(1)
                if "SonoBeam_EQ_Mic2_Out:" in res.stdout:
                    found.add(2)
        except (OSError, subprocess.SubprocessError):
            pass
    return found

def build_voice_bus_pipeline(cfg: VoiceMixerConfig) -> Tuple[Optional[subprocess.Popen], str]:

    """
    Avvia il processo ffmpeg autonomo per il bus voce:
    - Input 0: JACK client (musica da Strawberry)
    - Input 1..2: Microfoni USB (/dev/audio1, /dev/audio2) con aresample=async=1
    - Output: JACK client (mix finale verso SonoBeam_Capture)
    """
    ffmpeg_bin = find_ffmpeg_bin()
    if not ffmpeg_bin:
        return None, "Binario ffmpeg6 / ffmpeg non trovato."
    if not is_jack_running():
        return None, "Server JACK non attivo: avvia prima JACK in SonoBeam."

    jack_sr = get_jack_sample_rate()
    rate = jack_sr if jack_sr is not None else max(8000, min(192000, int(cfg.sample_rate)))
    bus_base = (cfg.jack_bus_name or "SonoBeam_VoiceBus").strip() or "SonoBeam_VoiceBus"
    bus_in_name = f"{bus_base}_In"
    bus_out_name = f"{bus_base}_Out"

    cmd: List[str] = [
        ffmpeg_bin,
        "-hide_banner",
        "-nostats",
        "-loglevel",
        "info",
        "-f",
        "jack",
        "-ac",
        "2",
        "-i",
        bus_in_name,
    ]

    eq_mics_live = _detect_active_eq_mics()
    active_mics: List[Tuple[int, str, float, bool]] = []
    mic_defs = [
        (1, cfg.mic1_enable and not cfg.mic1_mute, (cfg.mic1_device or "/dev/audio1").strip(), int(cfg.mic1_channels), float(cfg.mic1_gain_db)),
        (2, cfg.mic2_enable and not cfg.mic2_mute, (cfg.mic2_device or "/dev/audio2").strip(), int(cfg.mic2_channels), float(cfg.mic2_gain_db)),
    ]

    for m_id, m_active, m_dev, m_ch, m_gain in mic_defs:
        if not m_active:
            continue
        if m_id in eq_mics_live:
            in_idx = 1 + len(active_mics)
            cmd += [
                "-f",
                "jack",
                "-ac",
                "2",
                "-i",
                f"{bus_base}_Mic{m_id}_In",
            ]
            active_mics.append((in_idx, f"Mic{m_id}(EQ)", m_gain, True))
            continue
        if not m_dev:
            continue
        safe_ch = max(1, min(2, m_ch))
        _configure_mic_dev(m_dev, rate, safe_ch)
        try:
            fd = os.open(m_dev, os.O_RDONLY | os.O_NONBLOCK)
            os.close(fd)
            in_idx = 1 + len(active_mics)
            cmd += [
                "-thread_queue_size",
                "512",
                "-f",
                "s16le",
                "-ar",
                str(rate),
                "-ac",
                str(safe_ch),
                "-i",
                m_dev,
            ]
            active_mics.append((in_idx, f"Mic{m_id}", m_gain, False))
        except OSError:
            pass

    fc: List[str] = []

    if active_mics:
        mic_nodes: List[str] = []

        for idx_in, _label, gain_db, is_jack_eq in active_mics:
            node = f"[v{idx_in}]"
            if is_jack_eq:
                filters = [
                    f"aformat=sample_fmts=fltp:sample_rates={rate}:channel_layouts=stereo",
                ]
            else:
                filters = [
                    "aresample=async=1:first_pts=0",
                    f"aformat=sample_fmts=fltp:sample_rates={rate}:channel_layouts=mono",
                    f"aformat=sample_fmts=fltp:sample_rates={rate}:channel_layouts=stereo",
                ]
            if abs(gain_db) >= 0.1:
                filters.append(f"volume={gain_db:.1f}dB")
            fc.append(f"[{idx_in}:a]{','.join(filters)}{node}")
            mic_nodes.append(node)

        if len(mic_nodes) == 1:

            fc.append(
                f"{mic_nodes[0]}astats=metadata=1:reset=15:measure_overall=1:measure_perchannel=0,"
                f"ametadata=mode=print:key=lavfi.astats.Overall.Peak_level[voice_bus]"
            )
        else:
            fc.append(
                f"{''.join(mic_nodes)}amix=inputs={len(mic_nodes)}:duration=longest:normalize=0,"
                f"astats=metadata=1:reset=15:measure_overall=1:measure_perchannel=0,"
                f"ametadata=mode=print:key=lavfi.astats.Overall.Peak_level[voice_bus]"

            )

        if cfg.duck_enable:
            th_db = max(-60.0, min(-5.0, float(cfg.duck_threshold_db)))
            th_lin = 10.0 ** (th_db / 20.0)
            red_db = max(1.0, min(30.0, abs(float(cfg.duck_reduction_db))))
            range_lin = max(0.03125, min(1.0, 10.0 ** (-red_db / 20.0)))
            att = max(2.0, min(250.0, float(cfg.duck_attack_ms)))
            rel = max(50.0, min(3000.0, float(cfg.duck_release_ms)))

            fc.append("[voice_bus]asplit=2[v_sc_raw][v_mix]")
            fc.append("[v_sc_raw]highpass=f=85:poles=2[v_sc]")
            fc.append("[v_mix]alimiter=limit=0.891:attack=5.0:release=50.0:level=false[v_lim]")
            fc.append(

                f"[0:a][v_sc]sidechaincompress=threshold={th_lin:.6f}:ratio=4.0:"
                f"range={range_lin:.6f}:attack={att:.1f}:release={rel:.1f}:makeup=1[music_duck]"
            )
            fc.append("[music_duck][v_lim]amix=inputs=2:duration=first:normalize=0[out_bus]")
        else:
            fc.append("[voice_bus]alimiter=limit=0.891:attack=5.0:release=50.0:level=false[v_lim]")
            fc.append("[0:a][v_lim]amix=inputs=2:duration=first:normalize=0[out_bus]")
    else:
        fc.append("[0:a]anull[out_bus]")

    target_ch = 2
    if os.path.exists(MAIN_CONFIG_PATH):
        try:
            with _config_file_lock():
                with open(MAIN_CONFIG_PATH, "r", encoding="utf-8") as fp:
                    main_raw = json.load(fp)
            brd = main_raw.get("broadcast", {})
            if isinstance(brd, dict) and int(brd.get("channels", 2)) == 1:
                target_ch = 1
        except (OSError, ValueError, TypeError):
            pass

    if target_ch == 1:
        fc.append("[out_bus]pan=mono|c0=0.5*c0+0.5*c1[out_final]")
        final_pad = "[out_final]"
    else:
        final_pad = "[out_bus]"

    cmd += [
        "-filter_complex",
        ";".join(fc),
        "-map",
        final_pad,
        "-f",
        "jack",
        bus_out_name,
    ]

    try:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
        m_desc = "+".join(m[1] for m in active_mics) if active_mics else "Bypass (nessun mic attivo)"
        return proc, f"Bus Voce attivo: {m_desc}" + (" [DUCKING ON]" if (active_mics and cfg.duck_enable) else "")
    except OSError as exc:
        return None, f"Errore avvio ffmpeg VoiceBus: {exc}"
def _safe_int(val, default: int, lo: int, hi: int) -> int:
    try:
        n = int(str(val).strip())
    except (ValueError, TypeError):
        n = default
    return max(lo, min(hi, n))


def _safe_float(val, default: float, lo: float, hi: float) -> float:
    try:
        n = float(str(val).replace(",", ".").strip())
    except (ValueError, TypeError):
        n = default
    return max(lo, min(hi, n))


class SonoBeamVoiceApp:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title("SonoBeam Voice — Regia Microfoni & Auto-Ducking (NetBSD 11.1)")
        self.root.geometry("760x490")
        self.root.resizable(False, False)

        style = ttk.Style()
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass

        self.cfg = load_voice_config()
        self.initial_main_monitor = bool(self.cfg.local_monitor)
        self.bus_active = False
        self.stop_event = threading.Event()
        self.worker_thread: Optional[threading.Thread] = None
        self.restart_requested = False
        self.state_lock = threading.Lock()
        self.active_proc: Optional[subprocess.Popen] = None
        self.voice_peak_db: float = -60.0
        self.status_msg = "Pronto (Bus Voce in Standby — percorso diretto Strawberry -> SonoBeam)"
        self.var_rate = tk.StringVar(value=str(self.cfg.sample_rate))
        self.var_bus_name = tk.StringVar(value=self.cfg.jack_bus_name)
        self.var_music_pat = tk.StringVar(value=self.cfg.music_source_pattern)
        self.var_cap_target = tk.StringVar(value=self.cfg.capture_target_prefix)
        self.var_local_mon = tk.BooleanVar(value=self.cfg.local_monitor)

        self.var_m1_en = tk.BooleanVar(value=self.cfg.mic1_enable)
        self.var_m1_mute = tk.BooleanVar(value=self.cfg.mic1_mute)
        self.var_m1_dev = tk.StringVar(value=self.cfg.mic1_device)
        self.var_m1_ch = tk.StringVar(value=str(self.cfg.mic1_channels))
        self.var_m1_gain = tk.StringVar(value=f"{self.cfg.mic1_gain_db:.1f}")

        self.var_m2_en = tk.BooleanVar(value=self.cfg.mic2_enable)
        self.var_m2_mute = tk.BooleanVar(value=self.cfg.mic2_mute)
        self.var_m2_dev = tk.StringVar(value=self.cfg.mic2_device)
        self.var_m2_ch = tk.StringVar(value=str(self.cfg.mic2_channels))
        self.var_m2_gain = tk.StringVar(value=f"{self.cfg.mic2_gain_db:.1f}")

        self.var_duck_en = tk.BooleanVar(value=self.cfg.duck_enable)
        self.var_duck_th = tk.StringVar(value=f"{self.cfg.duck_threshold_db:.1f}")
        self.var_duck_red = tk.StringVar(value=f"{self.cfg.duck_reduction_db:.1f}")
        self.var_duck_att = tk.StringVar(value=f"{self.cfg.duck_attack_ms:.0f}")
        self.var_duck_rel = tk.StringVar(value=f"{self.cfg.duck_release_ms:.0f}")

        self._build_ui()
        self._refresh_leds()
        self._poll_status()

    def _build_ui(self):
        hdr = ttk.Frame(self.root)
        hdr.pack(fill="x", padx=10, pady=(8, 4))

        tk.Label(
            hdr,
            text="SonoBeam Voice — Mixer 2 Microfoni & Auto-Ducking",
            font=("Arial", 11, "bold"),
        ).pack(side="left")

        self.btn_master = tk.Button(
            hdr,
            text="ATTIVA BUS VOCE",
            command=self.toggle_bus,
            bg="#007700",
            fg="#ffffff",
            font=("Arial", 9, "bold"),
            padx=14,
            pady=3,
        )
        self.btn_master.pack(side="right")

        f_rt = ttk.LabelFrame(self.root, text="Routing in Serie JACK & Clock Master")
        f_rt.pack(fill="x", padx=10, pady=4)

        r_rt1 = ttk.Frame(f_rt)
        r_rt1.pack(fill="x", padx=8, pady=4)
        ttk.Label(r_rt1, text="Rate:").pack(side="left")
        jack_sr_init = get_jack_sample_rate()
        if jack_sr_init is not None:
            self.var_rate.set(str(jack_sr_init))
        self.cb_rate = ttk.Combobox(
            r_rt1,
            textvariable=self.var_rate,
            values=["44100", "48000", "96000"],
            state="disabled" if jack_sr_init is not None else "readonly",
            width=6,
        )
        self.cb_rate.pack(side="left", padx=(3, 6))
        ttk.Label(r_rt1, text="Bus:").pack(side="left")
        ent_bus = ttk.Entry(r_rt1, textvariable=self.var_bus_name, width=15)
        ent_bus.pack(side="left", padx=(3, 6))
        ttk.Label(r_rt1, text="Musica:").pack(side="left")
        ent_mus = ttk.Entry(r_rt1, textvariable=self.var_music_pat, width=14)
        ent_mus.pack(side="left", padx=(3, 6))
        ttk.Label(r_rt1, text="Dest:").pack(side="left")
        ent_dst = ttk.Entry(r_rt1, textvariable=self.var_cap_target, width=14)
        ent_dst.pack(side="left", padx=(3, 6))
        for ent_rt in (ent_bus, ent_mus, ent_dst):
            ent_rt.bind("<Return>", lambda e: self._on_live_param_change())
            ent_rt.bind("<FocusOut>", lambda e: self._on_live_param_change())

        ttk.Checkbutton(
            r_rt1,
            text="Monitor",
            variable=self.var_local_mon,
            command=self._on_live_param_change,
        ).pack(side="left", padx=(0, 4))
        ttk.Button(r_rt1, text="Rileva USB", command=self._scan_usb_mics).pack(side="right")

        self.mics_row = ttk.Frame(self.root)
        self.mics_row.pack(fill="x", padx=10, pady=4)

        f_m1 = ttk.LabelFrame(self.mics_row, text="Microfono 1 — Conduttore (Anti-Drift Async)")
        f_m1.pack(side="left", fill="both", expand=True, padx=(0, 5))

        r_m1_top = ttk.Frame(f_m1)
        r_m1_top.pack(fill="x", padx=8, pady=4)
        self.cv_m1 = tk.Canvas(r_m1_top, width=14, height=14, highlightthickness=0)
        self.cv_m1.pack(side="left", padx=(0, 6))
        self.led_m1 = self.cv_m1.create_oval(2, 2, 12, 12, fill="#555555", outline="#333333")
        ttk.Checkbutton(r_m1_top, text="Abilita Mic 1", variable=self.var_m1_en, command=self._on_live_param_change).pack(side="left")
        self.btn_m1_mute = tk.Button(r_m1_top, text="ON AIR", width=9, font=("Arial", 8, "bold"), command=lambda: self._toggle_mute(1))
        self.btn_m1_mute.pack(side="right")

        r_m1_dev = ttk.Frame(f_m1)
        r_m1_dev.pack(fill="x", padx=8, pady=3)
        ttk.Label(r_m1_dev, text="Device USB:", width=11).pack(side="left")
        ent_m1_dev = ttk.Entry(r_m1_dev, textvariable=self.var_m1_dev, width=14)
        ent_m1_dev.pack(side="left", padx=(0, 8))
        ent_m1_dev.bind("<Return>", lambda e: self._on_live_param_change())
        ent_m1_dev.bind("<FocusOut>", lambda e: self._on_live_param_change())
        ttk.Label(r_m1_dev, text="Ch:").pack(side="left")
        cb_m1_ch = ttk.Combobox(r_m1_dev, textvariable=self.var_m1_ch, values=["1", "2"], state="readonly", width=3)
        cb_m1_ch.pack(side="left", padx=4)
        cb_m1_ch.bind("<<ComboboxSelected>>", lambda e: self._on_live_param_change())
        r_m1_gain = ttk.Frame(f_m1)
        r_m1_gain.pack(fill="x", padx=8, pady=(3, 6))
        ttk.Label(r_m1_gain, text="Gain Trim (dB):", width=14).pack(side="left")
        cb_m1_g = ttk.Combobox(
            r_m1_gain,
            textvariable=self.var_m1_gain,
            values=["-12.0", "-6.0", "-3.0", "0.0", "3.0", "6.0", "9.0", "12.0", "15.0", "18.0"],
            width=7,
        )
        cb_m1_g.pack(side="left", padx=4)
        cb_m1_g.bind("<<ComboboxSelected>>", lambda e: self._on_live_param_change())
        cb_m1_g.bind("<Return>", lambda e: self._on_live_param_change())
        ttk.Button(r_m1_gain, text="Applica Ora", command=self._on_live_param_change).pack(side="right")

        f_m2 = ttk.LabelFrame(self.mics_row, text="Microfono 2 — Ospite (Anti-Drift Async)")
        f_m2.pack(side="right", fill="both", expand=True, padx=(5, 0))

        r_m2_top = ttk.Frame(f_m2)
        r_m2_top.pack(fill="x", padx=8, pady=4)
        self.cv_m2 = tk.Canvas(r_m2_top, width=14, height=14, highlightthickness=0)
        self.cv_m2.pack(side="left", padx=(0, 6))
        self.led_m2 = self.cv_m2.create_oval(2, 2, 12, 12, fill="#555555", outline="#333333")
        ttk.Checkbutton(r_m2_top, text="Abilita Mic 2", variable=self.var_m2_en, command=self._on_live_param_change).pack(side="left")
        self.btn_m2_mute = tk.Button(r_m2_top, text="ON AIR", width=9, font=("Arial", 8, "bold"), command=lambda: self._toggle_mute(2))
        self.btn_m2_mute.pack(side="right")

        r_m2_dev = ttk.Frame(f_m2)
        r_m2_dev.pack(fill="x", padx=8, pady=3)
        ttk.Label(r_m2_dev, text="Device USB:", width=11).pack(side="left")
        ent_m2_dev = ttk.Entry(r_m2_dev, textvariable=self.var_m2_dev, width=14)
        ent_m2_dev.pack(side="left", padx=(0, 8))
        ent_m2_dev.bind("<Return>", lambda e: self._on_live_param_change())
        ent_m2_dev.bind("<FocusOut>", lambda e: self._on_live_param_change())
        ttk.Label(r_m2_dev, text="Ch:").pack(side="left")
        cb_m2_ch = ttk.Combobox(r_m2_dev, textvariable=self.var_m2_ch, values=["1", "2"], state="readonly", width=3)
        cb_m2_ch.pack(side="left", padx=4)
        cb_m2_ch.bind("<<ComboboxSelected>>", lambda e: self._on_live_param_change())
        r_m2_gain = ttk.Frame(f_m2)
        r_m2_gain.pack(fill="x", padx=8, pady=(3, 6))
        ttk.Label(r_m2_gain, text="Gain Trim (dB):", width=14).pack(side="left")
        cb_m2_g = ttk.Combobox(
            r_m2_gain,
            textvariable=self.var_m2_gain,
            values=["-12.0", "-6.0", "-3.0", "0.0", "3.0", "6.0", "9.0", "12.0", "15.0", "18.0"],
            width=7,
        )
        cb_m2_g.pack(side="left", padx=4)
        cb_m2_g.bind("<<ComboboxSelected>>", lambda e: self._on_live_param_change())
        cb_m2_g.bind("<Return>", lambda e: self._on_live_param_change())
        ttk.Button(r_m2_gain, text="Applica Ora", command=self._on_live_param_change).pack(side="right")

        f_dk = ttk.LabelFrame(self.root, text="Auto-Ducking Intelligente (Sidechain Compress sulla Base Musicale)")
        f_dk.pack(fill="x", padx=10, pady=4)

        r_dk1 = ttk.Frame(f_dk)
        r_dk1.pack(fill="x", padx=8, pady=4)
        self.cv_dk = tk.Canvas(r_dk1, width=14, height=14, highlightthickness=0)
        self.cv_dk.pack(side="left", padx=(0, 6))
        self.led_dk = self.cv_dk.create_oval(2, 2, 12, 12, fill="#555555", outline="#333333")
        ttk.Checkbutton(r_dk1, text="Abilita Auto-Ducking Voce -> Musica", variable=self.var_duck_en, command=self._on_live_param_change).pack(side="left")
        ttk.Button(r_dk1, text="Salva Configurazione Regia", command=self._save_ui_config).pack(side="right")

        r_dk2 = ttk.Frame(f_dk)
        r_dk2.pack(fill="x", padx=8, pady=(2, 6))
        ttk.Label(r_dk2, text="Soglia Voce (dB):").pack(side="left")
        cb_dk_th = ttk.Combobox(r_dk2, textvariable=self.var_duck_th, values=["-40.0", "-35.0", "-30.0", "-28.0", "-25.0", "-20.0", "-15.0"], width=6)
        cb_dk_th.pack(side="left", padx=(4, 12))
        ttk.Label(r_dk2, text="Attenuazione Musica (dB):").pack(side="left")
        cb_dk_red = ttk.Combobox(r_dk2, textvariable=self.var_duck_red, values=["-6.0", "-9.0", "-12.0", "-15.0", "-18.0", "-24.0"], width=6)
        cb_dk_red.pack(side="left", padx=(4, 12))
        ttk.Label(r_dk2, text="Attacco (ms):").pack(side="left")
        cb_dk_att = ttk.Combobox(r_dk2, textvariable=self.var_duck_att, values=["5", "10", "20", "35", "50"], width=5)
        cb_dk_att.pack(side="left", padx=(4, 12))
        ttk.Label(r_dk2, text="Rilascio (ms):").pack(side="left")
        cb_dk_rel = ttk.Combobox(r_dk2, textvariable=self.var_duck_rel, values=["200", "300", "450", "600", "900", "1200"], width=5)
        cb_dk_rel.pack(side="left", padx=4)
        for cb_dk in (cb_dk_th, cb_dk_red, cb_dk_att, cb_dk_rel):
            cb_dk.bind("<<ComboboxSelected>>", lambda e: self._on_live_param_change())
            cb_dk.bind("<Return>", lambda e: self._on_live_param_change())

        f_st = ttk.LabelFrame(self.root, text="Livello Bus Voce & Stato Connessioni JACK")
        f_st.pack(fill="both", expand=True, padx=10, pady=(4, 8))

        self.cv_voice_vu = tk.Canvas(
            f_st, width=720, height=18, bg="#14171c", highlightthickness=1, highlightbackground="#2c333d"
        )
        self.cv_voice_vu.pack(fill="x", padx=8, pady=(6, 2))

        self.lbl_status = tk.Label(

            f_st,
            text=self.status_msg,
            font=("Arial", 9, "bold"),
            fg="#333333",
            anchor="w",
            justify="left",
            wraplength=720,
        )
        self.lbl_status.pack(fill="both", expand=True, padx=8, pady=6)

    def _collect_cfg(self) -> VoiceMixerConfig:
        mon_prefix = (self.cfg.monitor_target_prefix or "system:playback").strip()

        jack_sr = get_jack_sample_rate()
        if jack_sr is not None and str(jack_sr) != self.var_rate.get():
            try:
                self.root.after(0, lambda sr=str(jack_sr): self.var_rate.set(sr))
            except RuntimeError:
                pass
        eff_rate = jack_sr if jack_sr is not None else _safe_int(self.var_rate.get(), 48000, 8000, 192000)
        cfg_now = VoiceMixerConfig(
            sample_rate=eff_rate,
            jack_bus_name=self.var_bus_name.get().strip() or "SonoBeam_VoiceBus",
            music_source_pattern=self.var_music_pat.get().strip() or "strawberry|gst-launch|jackaudiosink",
            capture_target_prefix=self.var_cap_target.get().strip() or "SonoBeam_Capture",
            local_monitor=bool(self.var_local_mon.get()),
            monitor_target_prefix=mon_prefix or "system:playback",
            mic1_enable=bool(self.var_m1_en.get()),
            mic1_mute=bool(self.var_m1_mute.get()),
            mic1_device=self.var_m1_dev.get().strip() or "/dev/audio1",
            mic1_channels=_safe_int(self.var_m1_ch.get(), 1, 1, 2),
            mic1_gain_db=_safe_float(self.var_m1_gain.get(), 0.0, -24.0, 24.0),
            mic2_enable=bool(self.var_m2_en.get()),
            mic2_mute=bool(self.var_m2_mute.get()),
            mic2_device=self.var_m2_dev.get().strip() or "/dev/audio2",
            mic2_channels=_safe_int(self.var_m2_ch.get(), 1, 1, 2),
            mic2_gain_db=_safe_float(self.var_m2_gain.get(), 0.0, -24.0, 24.0),
            duck_enable=bool(self.var_duck_en.get()),
            duck_threshold_db=_safe_float(self.var_duck_th.get(), -28.0, -60.0, -5.0),
            duck_reduction_db=_safe_float(self.var_duck_red.get(), -12.0, -30.0, -1.0),
            duck_attack_ms=_safe_float(self.var_duck_att.get(), 20.0, 2.0, 250.0),
            duck_release_ms=_safe_float(self.var_duck_rel.get(), 450.0, 50.0, 3000.0),
        )
        _sync_from_main_sonobeam_conf(cfg_now, preserve_runtime_monitor=True)
        if jack_sr is not None:
            cfg_now.sample_rate = jack_sr
        self.cfg = cfg_now
        return cfg_now

    def _save_ui_config(self):
        cfg = self._collect_cfg()
        try:
            save_voice_config(cfg)
            messagebox.showinfo("Configurazione Salvata", f"Impostazioni regia salvate in:\n{VOICE_CONFIG_PATH}")
        except OSError as exc:
            messagebox.showerror("Errore Salvataggio", f"Impossibile salvare:\n{exc}")

    def _scan_usb_mics(self):
        devs = detect_usb_audio_devices()
        if not devs:
            messagebox.showwarning(
                "Nessun Microfono USB Rilevato",
                "Nessun dispositivo secondario (/dev/audio1..) trovato su NetBSD.\n"
                "Collega il microfono USB e riprova.",
            )
            return
        self.var_m1_dev.set(devs[0][0])
        if len(devs) >= 2:
            self.var_m2_dev.set(devs[1][0])
        summary = "\n".join(f"• {d} — {desc}" for d, desc in devs)
        self._on_live_param_change()
        messagebox.showinfo("Microfoni USB Rilevati", f"Dispositivi individuati e assegnati:\n\n{summary}")

    def _toggle_mute(self, mic_num: int):

        if mic_num == 1:
            self.var_m1_mute.set(not self.var_m1_mute.get())
        else:
            self.var_m2_mute.set(not self.var_m2_mute.get())
        self._on_live_param_change()

    def _on_live_param_change(self):
        self._refresh_leds()
        cfg = self._collect_cfg()
        try:
            save_voice_config(cfg)
        except OSError:
            pass
        if self.bus_active:
            with self.state_lock:
                self.restart_requested = True

    def _refresh_leds(self):
        m1_on = self.var_m1_en.get() and not self.var_m1_mute.get()
        m2_on = self.var_m2_en.get() and not self.var_m2_mute.get()
        self.cv_m1.itemconfig(self.led_m1, fill="#00FF00" if m1_on else ("#FF8800" if self.var_m1_en.get() else "#555555"))
        self.cv_m2.itemconfig(self.led_m2, fill="#00FF00" if m2_on else ("#FF8800" if self.var_m2_en.get() else "#555555"))
        self.cv_dk.itemconfig(self.led_dk, fill="#00FF00" if self.var_duck_en.get() else "#555555")

        if self.var_m1_mute.get():
            self.btn_m1_mute.configure(text="MUTED", bg="#cc0000", fg="#ffffff")
        else:
            self.btn_m1_mute.configure(text="ON AIR", bg="#007700", fg="#ffffff")

        if self.var_m2_mute.get():
            self.btn_m2_mute.configure(text="MUTED", bg="#cc0000", fg="#ffffff")
        else:
            self.btn_m2_mute.configure(text="ON AIR", bg="#007700", fg="#ffffff")

    def toggle_bus(self):
        if not self.bus_active:
            if not is_jack_running():
                messagebox.showerror(
                    "Server JACK Non Attivo",
                    "Avvia prima il server JACK nella scheda 'JACK & Ascolto Locale' di SonoBeam.",
                )
                return
            if self.worker_thread and self.worker_thread.is_alive():
                self.worker_thread.join(timeout=2.0)
            self.stop_event = threading.Event()
            ev = self.stop_event
            self.bus_active = True
            self.btn_master.configure(text="DISATTIVA BUS VOCE", bg="#cc0000")
            self.worker_thread = threading.Thread(target=self._bus_loop, args=(ev,), daemon=True)
            self.worker_thread.start()
        else:
            self.stop_event.set()
            self.bus_active = False
            self.btn_master.configure(text="ATTIVA BUS VOCE", bg="#007700")

    def _bus_loop(self, stop_ev: threading.Event):
        proc: Optional[subprocess.Popen] = None
        last_route = 0.0
        stderr_buf = ""
        last_ffmpeg_err = ""
        backoff_sec = 0.25
        next_retry_at = 0.0
        proc_healthy = False
        err_rx = re.compile(
            r"(?:Error|Invalid|No such file|Permission denied|Conversion failed|"
            r"Unable to|could not|cannot connect|failed|Unknown encoder|Decoder .* not found|"
            r"No such filter|Device busy|Resource temporarily unavailable|Operation not permitted|"
            r"jack_client_open|server not running)",
            re.IGNORECASE,
        )

        os.makedirs(BASE_CONFIG_DIR, exist_ok=True)
        try:
            with open(VOICE_LOCK_PATH, "w", encoding="utf-8") as fp:
                fp.write(str(os.getpid()))
        except OSError:
            pass

        try:
            while not stop_ev.is_set():
                now = time.monotonic()

                with self.state_lock:
                    need_restart = self.restart_requested
                    self.restart_requested = False

                if need_restart and proc is not None:
                    try:
                        proc.terminate()
                        proc.wait(timeout=1.5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        try:
                            proc.wait(timeout=0.5)
                        except (subprocess.TimeoutExpired, OSError):
                            pass
                    except OSError:
                        pass
                    proc = None
                    stderr_buf = ""
                    last_ffmpeg_err = ""
                    backoff_sec = 0.25
                    next_retry_at = 0.0
                    proc_healthy = False

                    lsp_bin = shutil.which("jack_lsp")
                    bus_base = (self.var_bus_name.get().strip() or "SonoBeam_VoiceBus")
                    if lsp_bin:
                        for _ in range(15):
                            if stop_ev.is_set():
                                break
                            try:
                                chk = subprocess.run(
                                    [lsp_bin], capture_output=True, text=True, timeout=1.0, check=False
                                )
                                if chk.returncode != 0 or f"{bus_base}_" not in chk.stdout:
                                    break
                            except (OSError, subprocess.SubprocessError):
                                break
                            time.sleep(0.05)

                if proc is not None and proc.poll() is not None:
                    if not proc_healthy:
                        next_retry_at = now + backoff_sec
                        backoff_sec = min(4.0, backoff_sec * 1.5)
                    proc = None
                    stderr_buf = ""

                if proc is None and now >= next_retry_at:
                    cfg = self._collect_cfg()
                    proc, msg = build_voice_bus_pipeline(cfg)
                    stderr_buf = ""
                    proc_healthy = False
                    if proc is not None and proc.stderr is not None:
                        os.set_blocking(proc.stderr.fileno(), False)
                    with self.state_lock:
                        self.active_proc = proc
                        if last_ffmpeg_err:
                            self.status_msg = f"ERRORE BUS VOCE: {last_ffmpeg_err} (riprovo...)"
                        else:
                            self.status_msg = msg
                    if proc is None:
                        next_retry_at = now + backoff_sec
                        backoff_sec = min(4.0, backoff_sec * 1.5)
                        time.sleep(0.05)
                        continue
                    in_l, out_l = 0, 0
                    for _ in range(15):
                        if stop_ev.is_set() or proc.poll() is not None:
                            break
                        in_l, out_l = route_voice_bus_in_series(cfg, active=True)
                        if in_l > 0 or out_l > 0:
                            break
                        time.sleep(0.10)
                    last_route = time.monotonic()

                    if proc.poll() is None:
                        proc_healthy = True
                        backoff_sec = 0.25
                        last_ffmpeg_err = ""
                        with self.state_lock:
                            self.status_msg = f"{msg} | Porte JACK collegate: {in_l} IN, {out_l} OUT"

                if proc is not None and proc.stderr is not None:
                    try:
                        rlist, _, _ = select.select([proc.stderr], [], [], 0.05)

                        if proc.stderr in rlist:
                            chunks: List[bytes] = []
                            eof_hit = False
                            while True:
                                try:
                                    part = os.read(proc.stderr.fileno(), 16384)
                                    if not part:
                                        eof_hit = True
                                        break
                                    chunks.append(part)
                                except BlockingIOError:
                                    break
                                except OSError:
                                    eof_hit = True
                                    break

                            if chunks:
                                stderr_buf += b"".join(chunks).decode("utf-8", errors="ignore")
                                lines = re.split(r"[\r\n]+", stderr_buf)
                                stderr_buf = lines[-1]
                                complete_lines = lines[:-1]
                                for ln in complete_lines:
                                    clean_ln = ln.strip()
                                    if clean_ln and not clean_ln.startswith(("size=", "frame=", "Output #", "Input #", "Stream #")):
                                        if err_rx.search(clean_ln):
                                            last_ffmpeg_err = clean_ln[:95]
                                            with self.state_lock:
                                                self.status_msg = f"ERRORE BUS VOCE: {last_ffmpeg_err}"
                                complete_txt = "\n".join(complete_lines)
                                peaks = re.findall(
                                    r"lavfi\.astats\.Overall\.Peak_level=([+-]?\d+(?:\.\d+)?|-inf)",
                                    complete_txt,
                                )
                                if peaks:
                                    last_tok = peaks[-1].lower()
                                    pk_val = -60.0 if last_tok == "-inf" else max(-60.0, min(0.0, float(last_tok)))
                                    with self.state_lock:
                                        self.voice_peak_db = pk_val

                            if eof_hit and proc.poll() is not None:
                                if not proc_healthy:
                                    next_retry_at = time.monotonic() + backoff_sec
                                    backoff_sec = min(4.0, backoff_sec * 1.5)
                                proc = None
                                stderr_buf = ""
                    except (OSError, ValueError):
                        pass
                else:
                    time.sleep(0.05)

                now = time.monotonic()
                if now - last_route >= 0.4:
                    last_route = now
                    cur_eq_mics = _detect_active_eq_mics()
                    if cur_eq_mics != getattr(self, "_last_eq_mics_seen", set()):
                        self._last_eq_mics_seen = cur_eq_mics
                        with self.state_lock:
                            self.restart_requested = True
                    else:
                        cfg = self._collect_cfg()
                        route_voice_bus_in_series(cfg, active=True)

        finally:

            if proc is not None:
                try:
                    proc.terminate()
                    proc.wait(timeout=1.5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    try:
                        proc.wait(timeout=0.5)
                    except (subprocess.TimeoutExpired, OSError):
                        pass
                except OSError:
                    pass
            cfg_end = self._collect_cfg()
            route_voice_bus_in_series(
                cfg_end,
                active=False,
                force=True,
                restore_monitor_override=bool(self.initial_main_monitor),
            )

            try:
                if os.path.lexists(VOICE_LOCK_PATH):
                    os.remove(VOICE_LOCK_PATH)
            except OSError:
                pass

            with self.state_lock:

                self.active_proc = None
                self.voice_peak_db = -60.0
                self.status_msg = "Bus Voce disattivato — ripristinato percorso diretto Strawberry -> SonoBeam"

    def _poll_status(self):
        with self.state_lock:
            msg = self.status_msg
            pk = self.voice_peak_db
            if self.bus_active:
                self.voice_peak_db = max(-60.0, self.voice_peak_db - 1.5)

        if hasattr(self, "cv_voice_vu"):
            self.cv_voice_vu.delete("all")
            w = max(200, self.cv_voice_vu.winfo_width())
            norm = min(1.0, max(0.0, (pk + 60.0) / 60.0))
            fx = int(round(norm * w))
            g_end = int(w * 0.72)
            y_end = int(w * 0.90)
            if fx > 0:
                self.cv_voice_vu.create_rectangle(0, 2, min(fx, g_end), 16, fill="#2ea043", outline="")
                if fx > g_end:
                    self.cv_voice_vu.create_rectangle(g_end, 2, min(fx, y_end), 16, fill="#d29922", outline="")
                if fx > y_end:
                    self.cv_voice_vu.create_rectangle(y_end, 2, fx, 16, fill="#f85149", outline="")
            self.cv_voice_vu.create_text(
                8, 9, text=f"VOCE PEAK: {pk:5.1f} dBFS", anchor="w", fill="#f0f6fc", font=("TkFixedFont", 8, "bold")
            )

        self.lbl_status.configure(text=msg, fg="#007700" if self.bus_active else "#444444")
        self.root.after(60, self._poll_status)

    def on_close(self):
        was_running = bool(self.worker_thread and self.worker_thread.is_alive())
        self.stop_event.set()
        with self.state_lock:
            p = self.active_proc
        if p is not None and p.poll() is None:
            try:
                p.terminate()
                p.wait(timeout=1.5)
            except subprocess.TimeoutExpired:
                p.kill()
            except OSError:
                pass
        if was_running and self.worker_thread is not None:
            self.worker_thread.join(timeout=4.0)
        try:
            if os.path.lexists(VOICE_LOCK_PATH):
                os.remove(VOICE_LOCK_PATH)
        except OSError:
            pass
        self.root.destroy()

def main():
    root = tk.Tk()
    app = SonoBeamVoiceApp(root)
    root.protocol("WM_DELETE_WINDOW", app.on_close)

    def _on_term_signal(_signum, _frame):
        try:
            root.after(0, app.on_close)
        except RuntimeError:
            pass

    signal.signal(signal.SIGTERM, _on_term_signal)
    signal.signal(signal.SIGINT, _on_term_signal)

    if "--autostart" in sys.argv:
        root.after(150, lambda: app.toggle_bus() if not app.bus_active else None)
    root.mainloop()

if __name__ == "__main__":
    main()
