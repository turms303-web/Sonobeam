#!/usr/bin/env python3
"""
SonoBeam_voice.py - Pannello Autonomo Regia Vocale & Auto-Ducking (NetBSD 11.1)
Gestisce fino a 2 microfoni USB indipendenti con compensazione anti-drift (aresample=async=1)
e sidechain ducking sulla musica, inserendosi in serie via JACK prima di SonoBeam_Capture.
"""

from dataclasses import asdict, dataclass, field
import json
import math
import os
import re
import signal
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import messagebox, ttk
from typing import List, Optional, Tuple

from sonobeam_common import (
    BASE_CONFIG_DIR,
    CONFIG_PATH as MAIN_CONFIG_PATH,
    VOICE_CONFIG_PATH,
    VOICE_LOCK_PATH,
    SonoBeamEventBus,
    atomic_write_json,
    broadcast_sonobeam_event,
    config_file_lock,
    find_ffmpeg_bin,
    get_jack_sample_rate,
    is_jack_running,
    jack_port_sort_key,
    read_jack_graph,
    remove_if_exists,
)

from sonobeam_jack import ensure_persistent_jack_hub, get_hub_peaks_db, update_hub_voice_ctrl
from sonobeam_hal import HAL

@dataclass
class VoiceMixerConfig:
    sample_rate: int = 48000
    jack_bus_name: str = "SonoBeam_VoiceBus"
    music_source_pattern: str = "strawberry|vlc|audacious|rhythmbox|clementine|elisa|deadbeef|spotify|mpv|firefox|chromium|chrome|brave|gst-launch|jackaudiosink"
    capture_target_prefix: str = "SonoBeam_Capture"
    local_monitor: bool = True
    monitor_exclude_voice: bool = True
    monitor_post_master: bool = False
    monitor_target_prefix: str = "system:playback"

    # Controllo Generale Fuori Onda (sgancia tutti i microfoni dalla diretta, restano in locale/mix-minus)
    global_off_air: bool = False

    # Canale 1 (Conduttore — Default OFF, Mic Puro)
    mic1_enable: bool = False
    mic1_mute: bool = False
    mic1_off_air: bool = False
    mic1_is_minus: bool = False
    mic1_voip_app: str = "telegram"
    mic1_device: str = field(default_factory=lambda: HAL.default_mic1)
    mic1_channels: int = 1
    mic1_gain_db: float = 0.0

    # Canale 2 (Co-Conduttore / Ospite 1 — Default OFF, Mic Puro)
    mic2_enable: bool = False
    mic2_mute: bool = False
    mic2_off_air: bool = False
    mic2_is_minus: bool = False
    mic2_voip_app: str = "telegram"
    mic2_device: str = field(default_factory=lambda: HAL.default_mic2)
    mic2_channels: int = 1
    mic2_gain_db: float = 0.0

    # Canale 3 (Ospite 2 — Default OFF, Mix-Minus Telegram)
    mic3_enable: bool = False
    mic3_mute: bool = False
    mic3_off_air: bool = False
    mic3_is_minus: bool = True
    mic3_voip_app: str = "telegram"
    mic3_device: str = field(default_factory=lambda: HAL.default_mic3)
    mic3_channels: int = 1
    mic3_gain_db: float = 0.0

    # Canale 4 (Ospite 3 — Default OFF, Mix-Minus WhatsApp / Browser)
    mic4_enable: bool = False
    mic4_mute: bool = False
    mic4_off_air: bool = False
    mic4_is_minus: bool = True
    mic4_voip_app: str = "browser"
    mic4_device: str = field(default_factory=lambda: HAL.default_mic4)
    mic4_channels: int = 1
    mic4_gain_db: float = 0.0

    # Parametri Auto-Ducking (Sidechain)
    duck_enable: bool = True
    duck_threshold_db: float = -28.0
    duck_reduction_db: float = -12.0
    duck_attack_ms: float = 20.0
    duck_release_ms: float = 450.0
    eco_low_cpu: bool = True


def _get_mic_slot_attrs(cfg: VoiceMixerConfig, idx: int) -> Tuple[bool, bool, bool, bool, str, str, int, float]:
    """Restituisce (enable, mute, off_air, is_minus, voip_app, device, channels, gain_db) per slot 1..4."""
    return (
        bool(getattr(cfg, f"mic{idx}_enable", False)),
        bool(getattr(cfg, f"mic{idx}_mute", False)),
        bool(getattr(cfg, f"mic{idx}_off_air", False)),
        bool(getattr(cfg, f"mic{idx}_is_minus", False)),
        str(getattr(cfg, f"mic{idx}_voip_app", "telegram")),
        str(getattr(cfg, f"mic{idx}_device", "")),
        int(getattr(cfg, f"mic{idx}_channels", 1)),
        float(getattr(cfg, f"mic{idx}_gain_db", 0.0)),
    )


def push_voice_ctrl_to_hub(cfg: VoiceMixerConfig, bus_active: bool) -> bool:
    """Invia istantaneamente all'Hub C i 4 canali voce, fuori onda, mix-minus, ducking e monitor."""
    sr = float(get_jack_sample_rate() or cfg.sample_rate or 48000)
    actives: List[bool] = []
    off_airs: List[bool] = []
    minus_flags: List[bool] = []
    gains_lin: List[float] = []

    for m_idx in range(1, 5):
        en, mt, off_a, is_min, _, _, _, g_db = _get_mic_slot_attrs(cfg, m_idx)
        actives.append(bool(bus_active and en and not mt))
        off_airs.append(bool(off_a))
        minus_flags.append(bool(bus_active and en and not mt and is_min))
        gains_lin.append(10.0 ** (max(-24.0, min(24.0, g_db)) / 20.0))

    th_db = max(-60.0, min(-5.0, float(cfg.duck_threshold_db)))
    th_lin = 10.0 ** (th_db / 20.0)
    red_db = max(1.0, min(30.0, abs(float(cfg.duck_reduction_db))))
    rng_lin = max(0.03125, min(1.0, 10.0 ** (-red_db / 20.0)))

    att_sec = max(0.002, min(0.250, float(cfg.duck_attack_ms) / 1000.0))
    rel_sec = max(0.050, min(3.000, float(cfg.duck_release_ms) / 1000.0))
    att_coeff = 1.0 - math.exp(-1.0 / (sr * att_sec))
    rel_coeff = 1.0 - math.exp(-1.0 / (sr * rel_sec))

    ensure_persistent_jack_hub("SonoBeam_Hub")
    return update_hub_voice_ctrl(
        mic_actives=actives,
        mic_off_airs=off_airs,
        mic_is_minus=minus_flags,
        mic_gains_lin=gains_lin,
        global_off_air=bool(cfg.global_off_air),
        duck_enable=bool(bus_active and cfg.duck_enable),
        duck_thresh_lin=th_lin,
        duck_range_lin=rng_lin,
        duck_att_coeff=att_coeff,
        duck_rel_coeff=rel_coeff,
        monitor_enable=bool(cfg.local_monitor),
        monitor_exclude_voice=bool(cfg.monitor_exclude_voice),
        monitor_post_master=bool(cfg.monitor_post_master),
    )

def save_voice_config(cfg: VoiceMixerConfig, path: str = VOICE_CONFIG_PATH) -> None:
    with config_file_lock():
        atomic_write_json(path, asdict(cfg), mode=0o600)
        if os.path.exists(MAIN_CONFIG_PATH):
            try:
                with open(MAIN_CONFIG_PATH, "r", encoding="utf-8") as fp:
                    main_raw = json.load(fp)
                brd = main_raw.get("broadcast")
                if isinstance(brd, dict):
                    changed = False
                    if bool(brd.get("jack_local_monitor")) != bool(cfg.local_monitor):
                        brd["jack_local_monitor"] = bool(cfg.local_monitor)
                        changed = True
                    if bool(brd.get("jack_monitor_post_master", False)) != bool(cfg.monitor_post_master):
                        brd["jack_monitor_post_master"] = bool(cfg.monitor_post_master)
                        changed = True
                    if changed:
                        atomic_write_json(MAIN_CONFIG_PATH, main_raw, mode=0o600)

            except (OSError, ValueError, TypeError):
                pass

def _sync_from_main_sonobeam_conf(cfg: VoiceMixerConfig, preserve_runtime_monitor: bool = False) -> VoiceMixerConfig:
    """Allinea sample rate, monitor locale, client target e pattern sorgente da sonobeam.conf."""
    if not os.path.exists(MAIN_CONFIG_PATH):
        return cfg
    try:
        with config_file_lock():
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

def enforce_voice_safe_defaults(cfg: VoiceMixerConfig) -> VoiceMixerConfig:
    """Forza tutti i 4 canali voce a OFF (spenti) e Ascolto Master spento preservando la modalità salvata."""
    cfg.monitor_post_master = False
    for idx in range(1, 5):
        setattr(cfg, f"mic{idx}_enable", False)
        setattr(cfg, f"mic{idx}_mute", False)
        setattr(cfg, f"mic{idx}_off_air", False)
    return cfg

def reset_voice_defaults_and_push(path: str = VOICE_CONFIG_PATH) -> VoiceMixerConfig:
    """Resetta i 4 canali voce all'assetto sicuro predefinito, salva su disco e aggiorna l'Hub C."""
    cfg = load_voice_config(path)
    enforce_voice_safe_defaults(cfg)
    try:
        save_voice_config(cfg, path)
    except OSError:
        pass
    try:
        push_voice_ctrl_to_hub(cfg, bus_active=False)
    except Exception:
        pass
    return cfg


def load_voice_config(path: str = VOICE_CONFIG_PATH) -> VoiceMixerConfig:
    cfg = VoiceMixerConfig()
    if os.path.exists(path):
        try:
            with config_file_lock():
                with open(path, "r", encoding="utf-8") as fp:
                    raw = json.load(fp)
            valid = {k: v for k, v in raw.items() if k in VoiceMixerConfig.__dataclass_fields__}
            cfg = VoiceMixerConfig(**valid)
        except (OSError, ValueError, TypeError):
            cfg = VoiceMixerConfig()
    enforce_voice_safe_defaults(cfg)
    return _sync_from_main_sonobeam_conf(cfg)

def detect_usb_audio_devices() -> List[Tuple[str, str]]:
    """Individua i dispositivi audio di cattura disponibili tramite HAL."""
    return HAL.detect_capture_devices()

def _get_active_clock_source() -> str:
    if os.path.exists(MAIN_CONFIG_PATH):
        try:
            with open(MAIN_CONFIG_PATH, "r", encoding="utf-8") as fp:
                brd = json.load(fp).get("broadcast", {})
            if isinstance(brd, dict):
                val = str(brd.get("clock_source", "audio")).strip().lower()
                if val in ("audio", "system"):
                    return val
        except (OSError, ValueError, TypeError):
            pass
    return "audio"

def _configure_mic_dev(dev_path: str, rate: int, channels: int) -> None:
    HAL.prepare_capture_device(dev_path, rate, channels, blk_ms=20)

def sync_mics_to_hub(cfg: VoiceMixerConfig, active: bool) -> Tuple[int, Optional[subprocess.Popen]]:
    """Collega i 4 canali duali (Mic Puro o Mix-Minus VoIP) alle porte SonoBeam_Hub a latenza zero."""
    ensure_persistent_jack_hub("SonoBeam_Hub")
    graph = read_jack_graph()
    if graph is None:
        return 0, None
    _, out_ports, in_ports, links = graph

    all_hub_mic_ins = sorted(
        [p for p in in_ports if p.startswith(("SonoBeam_Hub:mic1_in_", "SonoBeam_Hub:mic2_in_", "SonoBeam_Hub:mic3_in_", "SonoBeam_Hub:mic4_in_"))],
        key=jack_port_sort_key,
    )
    all_hub_mm_outs = sorted(
        [p for p in out_ports if p.startswith("SonoBeam_Hub:mixminus_")],
        key=jack_port_sort_key,
    )

    if not active:
        for s in out_ports:
            for d in all_hub_mic_ins:
                if (s, d) in links:
                    HAL.disconnect_jack_ports(s, d)
        for s in all_hub_mm_outs:
            for d in in_ports:
                if (s, d) in links:
                    HAL.disconnect_jack_ports(s, d)
        for ch_idx in range(1, 5):
            HAL.teardown_voip_channel(ch_idx)
        return 0, None

    rate = int(get_jack_sample_rate() or cfg.sample_rate or 48000)
    voip_targets: dict[int, Tuple[str, str]] = {}
    for ch_idx in range(1, 5):
        en, mt, _, is_min, v_app, _, _, _ = _get_mic_slot_attrs(cfg, ch_idx)
        if en and not mt and is_min:
            voip_targets[ch_idx] = HAL.setup_voip_channel(ch_idx, v_app, rate)
        else:
            HAL.teardown_voip_channel(ch_idx)

    if voip_targets:
        time.sleep(0.08)
        g_refresh = read_jack_graph()
        if g_refresh is not None:
            _, out_ports, in_ports, links = g_refresh

    from sonobeam_jack import get_physical_jack_capture_ports
    connected_cnt = 0
    phys_caps = sorted(
        get_physical_jack_capture_ports() or [p for p in out_ports if HAL.is_hardware_input_port(p)],
        key=jack_port_sort_key,
    )
    phys_client_prefixes = tuple(sorted({f"{p.split(':', 1)[0]}:" for p in phys_caps if ":" in p}))
    usb_inputs: List[Tuple[int, str, int]] = []
    mm_outputs: List[Tuple[int, str]] = []

    for m_id in range(1, 5):
        en, mt, _, is_min, _, m_dev_raw, m_ch_raw, _ = _get_mic_slot_attrs(cfg, m_id)
        dst_ports = sorted([p for p in in_ports if p.startswith(f"SonoBeam_Hub:mic{m_id}_in_")], key=jack_port_sort_key)
        mm_src_ports = sorted([p for p in out_ports if p.startswith(f"SonoBeam_Hub:mixminus_{m_id}_out_")], key=jack_port_sort_key)

        if not en or mt or not dst_ports:
            for s in out_ports:
                for d in dst_ports:
                    if (s, d) in links:
                        HAL.disconnect_jack_ports(s, d)
            continue

        if is_min:
            v_in_prefix, v_out_prefix = voip_targets.get(m_id, ("", ""))
            m_dev = (m_dev_raw or "").strip()
            in_matches = [p for p in out_ports if v_in_prefix and p.startswith(v_in_prefix)]
            if not in_matches and m_dev:
                in_matches = [p for p in out_ports if p.startswith(m_dev)]
            if in_matches:
                for idx, dst in enumerate(dst_ports):
                    src = in_matches[idx % len(in_matches)]
                    if (src, dst) not in links:
                        HAL.connect_jack_ports(src, dst)
                    connected_cnt += 1
            elif v_in_prefix and HAL.is_device_available(v_in_prefix):
                _configure_mic_dev(v_in_prefix, rate, 2)
                usb_inputs.append((m_id, v_in_prefix, 2))

            out_matches = [p for p in in_ports if v_out_prefix and p.startswith(v_out_prefix)]
            if out_matches and mm_src_ports:
                for idx, dst in enumerate(out_matches):
                    src = mm_src_ports[idx % len(mm_src_ports)]
                    if (src, dst) not in links:
                        HAL.connect_jack_ports(src, dst)
                    connected_cnt += 1
            elif v_out_prefix and mm_src_ports and not HAL.uses_system_jack_daemon():
                mm_outputs.append((m_id, v_out_prefix))
        else:
            m_dev = (m_dev_raw or "").strip()
            if len(phys_caps) >= 2 and m_id == 1:
                default_phys = phys_caps[:2]
            else:
                default_phys = phys_caps[m_id - 1 : m_id] or phys_caps[:1]
            exact_jack = [p for p in out_ports if m_dev and p.startswith(m_dev)]
            is_already_jack_node = bool(m_dev) and any(
                (f"{m_dev}:" if ":" not in m_dev else m_dev).startswith(pref) for pref in phys_client_prefixes
            )

            if exact_jack:
                for idx, dst in enumerate(dst_ports):
                    src = exact_jack[idx % len(exact_jack)]
                    if (src, dst) not in links:
                        HAL.connect_jack_ports(src, dst)
                    connected_cnt += 1
            elif m_dev and not is_already_jack_node and m_dev not in ("default", HAL.default_device) and HAL.is_device_available(m_dev):
                safe_ch = max(1, min(2, int(m_ch_raw)))
                _configure_mic_dev(m_dev, rate, safe_ch)
                usb_inputs.append((m_id, m_dev, safe_ch))
            elif default_phys:
                for idx, dst in enumerate(dst_ports):
                    src = default_phys[idx % len(default_phys)]
                    if (src, dst) not in links:
                        HAL.connect_jack_ports(src, dst)
                    connected_cnt += 1


    if not usb_inputs and not mm_outputs:
        return connected_cnt, None

    ffmpeg_bin = find_ffmpeg_bin()
    if not ffmpeg_bin:
        return connected_cnt, None

    from sonobeam_jack import JackDuplexBridge, is_native_libjack_available
    use_native = is_native_libjack_available()

    cmd: List[str] = [
        ffmpeg_bin, "-hide_banner", "-nostats", "-loglevel", "error",
        "-fflags", "nobuffer", "-flags", "low_delay", "-probesize", "32", "-analyzeduration", "0",
    ]
    fc: List[str] = []
    in_groups: List[Tuple[str, int]] = []
    out_groups: List[Tuple[str, int]] = []
    next_in_idx = 0

    for m_id, m_dev, m_ch in usb_inputs:
        cmd += HAL.build_ffmpeg_input_args(m_dev, rate, m_ch, queue_size=256)
        fc.append(
            f"[{next_in_idx}:a]aresample=async=1:first_pts=0,"
            f"aformat=sample_fmts=fltp:sample_rates={rate}:channel_layouts=stereo[m{m_id}_out]"
        )
        out_groups.append((f"SonoBeam_MicFeed_{m_id}", 2))
        next_in_idx += 1

    for m_id, _ in mm_outputs:
        if use_native:
            cmd += ["-f", "f32le", "-ar", str(rate), "-ac", "2", "-i", "pipe:0"]
            in_groups.append((f"SonoBeam_MMFeed_{m_id}", 2))
        else:
            cmd += ["-f", "jack", "-ac", "2", "-i", f"SonoBeam_MMFeed_{m_id}"]
        next_in_idx += 1

    if use_native:
        map_nodes = [f"[m{m_id}_out]" for m_id, _, _ in usb_inputs]
        if fc:
            cmd += ["-filter_complex", ";".join(fc)]
        if len(map_nodes) == 1:
            cmd += ["-map", map_nodes[0], "-f", "f32le", "-ar", str(rate), "-ac", "2", "-flush_packets", "1", "pipe:1"]
        elif len(map_nodes) > 1:
            fc.append(f"{''.join(map_nodes)}amerge=inputs={len(map_nodes)}[all_mics]")
            cmd[-2:] = ["-filter_complex", ";".join(fc)]
            cmd += ["-map", "[all_mics]", "-f", "f32le", "-ar", str(rate), "-ac", str(2 * len(map_nodes)), "-flush_packets", "1", "pipe:1"]
        for idx_mm, (m_id, mm_dev) in enumerate(mm_outputs):
            in_i = len(usb_inputs) + idx_mm
            cmd += ["-map", f"{in_i}:a", "-f", "s16le", "-ar", str(rate), "-ac", "2", mm_dev]
    else:
        if fc:
            cmd += ["-filter_complex", ";".join(fc)]
        for m_id, _, _ in usb_inputs:
            cmd += ["-map", f"[m{m_id}_out]", "-f", "jack", f"SonoBeam_MicFeed_{m_id}"]
        for idx_mm, (m_id, mm_dev) in enumerate(mm_outputs):
            in_i = len(usb_inputs) + idx_mm
            cmd += ["-map", f"{in_i}:a", "-f", "s16le", "-ar", str(rate), "-ac", "2", mm_dev]

    try:
        proc = subprocess.Popen(
            cmd if use_native else HAL.wrap_jack_cmd(cmd),
            stdin=subprocess.PIPE if (use_native and in_groups) else subprocess.DEVNULL,
            stdout=subprocess.PIPE if (use_native and out_groups) else subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            bufsize=0,
        )
        if use_native and (in_groups or out_groups):
            bridge = JackDuplexBridge("SonoBeam_MicFeed", in_groups, out_groups, proc)
            setattr(proc, "_jack_bridge", bridge)
        time.sleep(0.15)
        g2 = read_jack_graph()
        if g2 is not None:
            _, out2, in2, links2 = g2
            for m_id, _, _ in usb_inputs:
                f_outs = sorted([p for p in out2 if p.startswith(f"SonoBeam_MicFeed_{m_id}:")], key=jack_port_sort_key)
                h_ins = sorted([p for p in in2 if p.startswith(f"SonoBeam_Hub:mic{m_id}_in_")], key=jack_port_sort_key)
                for i_p, dst in enumerate(h_ins):
                    if f_outs:
                        src = f_outs[i_p % len(f_outs)]
                        if (src, dst) not in links2:
                            HAL.connect_jack_ports(src, dst)
                        connected_cnt += 1
            for m_id, _ in mm_outputs:
                h_outs = sorted([p for p in out2 if p.startswith(f"SonoBeam_Hub:mixminus_{m_id}_out_")], key=jack_port_sort_key)
                f_ins = sorted([p for p in in2 if p.startswith(f"SonoBeam_MMFeed_{m_id}:")], key=jack_port_sort_key)
                for i_p, dst in enumerate(f_ins):
                    if h_outs:
                        src = h_outs[i_p % len(h_outs)]
                        if (src, dst) not in links2:
                            HAL.connect_jack_ports(src, dst)
                        connected_cnt += 1
        return connected_cnt, proc
    except OSError:
        return connected_cnt, None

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
        self.root.title(f"SonoBeam Voice — Regia 4 Canali Duali (Mic Puro / Mix-Minus) & Auto-Ducking ({HAL.os_name})")
        self.root.geometry("920x635")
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
        self.status_msg = "Pronto (Bus Voce in Standby — percorso diretto Sorgente -> SonoBeam)"
        self.var_rate = tk.StringVar(value=str(self.cfg.sample_rate))
        self.var_bus_name = tk.StringVar(value=self.cfg.jack_bus_name)
        self.var_music_pat = tk.StringVar(value=self.cfg.music_source_pattern)
        self.var_cap_target = tk.StringVar(value=self.cfg.capture_target_prefix)
        self.var_local_mon = tk.BooleanVar(value=self.cfg.local_monitor)
        self.var_mon_no_voice = tk.BooleanVar(value=self.cfg.monitor_exclude_voice)
        self.var_mon_post_master = tk.BooleanVar(value=False)
        self.var_global_off_air = tk.BooleanVar(value=self.cfg.global_off_air)
        self.slot_vars: dict[int, dict[str, tk.Variable]] = {}
        self.slot_widgets: dict[int, dict[str, tk.Widget]] = {}
        self._voip_label_to_id = {lbl: pid for lbl, pid in HAL.voip_platform_presets()}
        self._voip_id_to_label = {pid: lbl for lbl, pid in HAL.voip_platform_presets()}

        for idx in range(1, 5):
            en, mt, off_a, is_min, v_app, dev, ch, g_db = _get_mic_slot_attrs(self.cfg, idx)
            self.slot_vars[idx] = {
                "en": tk.BooleanVar(value=en),
                "mute": tk.BooleanVar(value=mt),
                "off_air": tk.BooleanVar(value=off_a),
                "is_minus": tk.BooleanVar(value=is_min),
                "voip_label": tk.StringVar(value=self._voip_id_to_label.get(v_app, "Telegram Desktop")),
                "dev": tk.StringVar(value=dev),
                "ch": tk.StringVar(value=str(ch)),
                "gain": tk.StringVar(value=f"{g_db:.1f}"),
            }

        self.var_duck_en = tk.BooleanVar(value=self.cfg.duck_enable)
        self.var_duck_th = tk.StringVar(value=f"{self.cfg.duck_threshold_db:.1f}")
        self.var_duck_red = tk.StringVar(value=f"{self.cfg.duck_reduction_db:.1f}")
        self.var_duck_att = tk.StringVar(value=f"{self.cfg.duck_attack_ms:.0f}")
        self.var_duck_rel = tk.StringVar(value=f"{self.cfg.duck_release_ms:.0f}")
        self.var_eco_mode = tk.BooleanVar(value=getattr(self.cfg, "eco_low_cpu", True))
        self._build_ui()
        self._refresh_leds()
        self._poll_status()

    def _build_ui(self):
        hdr = ttk.Frame(self.root)
        hdr.pack(fill="x", padx=10, pady=(8, 4))

        tk.Label(
            hdr,
            text="SonoBeam Voice — Regia 4 Canali (Mic Puro / Mix-Minus) & Auto-Ducking",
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

        self.btn_global_off_air = tk.Button(
            hdr,
            text="DIRETTA ATTIVA (TUTTI IN ONDA)",
            command=self._toggle_global_off_air,
            bg="#1e293b",
            fg="#ffffff",
            font=("Arial", 9, "bold"),
            padx=12,
            pady=3,
        )
        self.btn_global_off_air.pack(side="right", padx=(0, 8))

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

        self.chk_voice_mon = ttk.Checkbutton(
            r_rt1,
            text="Monitor",
            variable=self.var_local_mon,
            command=self._on_voice_monitor_toggled,
        )
        self.chk_voice_mon.pack(side="left", padx=(0, 3))
        self.chk_voice_no_voice = ttk.Checkbutton(
            r_rt1,
            text="No Voce Mon",
            variable=self.var_mon_no_voice,
            command=self._on_live_param_change,
        )
        self.chk_voice_no_voice.pack(side="left", padx=(0, 4))
        self.btn_voice_post_master = tk.Button(
            r_rt1,
            text="Ascolto Master",
            command=self._toggle_post_master_monitor,
            bg="#334155",
            fg="#ffffff",
            font=("Arial", 8, "bold"),
            padx=6,
            pady=1,
        )
        self.btn_voice_post_master.pack(side="left", padx=(0, 4))

        ttk.Button(r_rt1, text="Rileva USB", command=self._scan_usb_mics).pack(side="right")

        self.mics_grid = ttk.Frame(self.root)
        self.mics_grid.pack(fill="x", padx=10, pady=4)
        self.mics_grid.columnconfigure(0, weight=1, uniform="mcol")
        self.mics_grid.columnconfigure(1, weight=1, uniform="mcol")

        slot_titles = {
            1: "Canale 1 — Conduttore",
            2: "Canale 2 — Co-Conduttore / Ospite 1",
            3: "Canale 3 — Ospite 2 (VoIP / Mic)",
            4: "Canale 4 — Ospite 3 (VoIP / Mic)",
        }
        for idx in range(1, 5):
            r_idx = (idx - 1) // 2
            c_idx = (idx - 1) % 2
            sv = self.slot_vars[idx]
            box = ttk.LabelFrame(self.mics_grid, text=slot_titles[idx])
            box.grid(row=r_idx, column=c_idx, sticky="nsew", padx=4, pady=3)

            r_top = ttk.Frame(box)
            r_top.pack(fill="x", padx=6, pady=(4, 2))
            cv_led = tk.Canvas(r_top, width=14, height=14, highlightthickness=0)
            cv_led.pack(side="left", padx=(0, 4))
            led_id = cv_led.create_oval(2, 2, 12, 12, fill="#555555", outline="#333333")
            chk_en = ttk.Checkbutton(
                r_top, text=f"Ch {idx}", variable=sv["en"], command=lambda i=idx: self._on_slot_structure_change(i)
            )
            chk_en.pack(side="left")

            btn_mode = tk.Button(

                r_top, text="MIC PURO", width=11, font=("Arial", 8, "bold"),
                command=lambda i=idx: self._toggle_slot_minus(i),
            )
            btn_mode.pack(side="left", padx=(6, 4))

            btn_off = tk.Button(
                r_top, text="IN ONDA", width=10, font=("Arial", 8, "bold"),
                command=lambda i=idx: self._toggle_slot_off_air(i),
            )
            btn_off.pack(side="right", padx=(4, 0))

            btn_mute = tk.Button(
                r_top, text="ON AIR", width=8, font=("Arial", 8, "bold"),
                command=lambda i=idx: self._toggle_mute(i),
            )
            btn_mute.pack(side="right")

            r_src = ttk.Frame(box)
            r_src.pack(fill="x", padx=6, pady=2)
            lbl_src = ttk.Label(r_src, text="Device USB:", width=11)
            lbl_src.pack(side="left")
            ent_dev = ttk.Entry(r_src, textvariable=sv["dev"], width=16)
            ent_dev.pack(side="left", padx=(0, 6))
            ent_dev.bind("<Return>", lambda e, i=idx: self._on_slot_structure_change(i))
            ent_dev.bind("<FocusOut>", lambda e, i=idx: self._on_slot_structure_change(i))

            cb_voip = ttk.Combobox(
                r_src,
                textvariable=sv["voip_label"],
                values=[lbl for lbl, _ in HAL.voip_platform_presets()],
                state="readonly",
                width=22,
            )
            cb_voip.bind("<<ComboboxSelected>>", lambda e, i=idx: self._on_slot_structure_change(i))

            ttk.Label(r_src, text="Ch:").pack(side="left")
            cb_ch = ttk.Combobox(r_src, textvariable=sv["ch"], values=["1", "2"], state="readonly", width=3)
            cb_ch.pack(side="left", padx=3)
            cb_ch.bind("<<ComboboxSelected>>", lambda e, i=idx: self._on_slot_structure_change(i))

            r_gn = ttk.Frame(box)
            r_gn.pack(fill="x", padx=6, pady=(2, 5))
            ttk.Label(r_gn, text="Gain (dB):", width=11).pack(side="left")
            cb_g = ttk.Combobox(
                r_gn, textvariable=sv["gain"],
                values=["-12.0", "-6.0", "-3.0", "0.0", "3.0", "6.0", "9.0", "12.0", "15.0", "18.0"],
                width=6,
            )
            cb_g.pack(side="left", padx=(0, 6))
            cb_g.bind("<<ComboboxSelected>>", lambda e: self._on_live_param_change())
            cb_g.bind("<Return>", lambda e: self._on_live_param_change())
            btn_eq = ttk.Button(r_gn, text=f"EQ Ch{idx}", width=7, command=lambda i=idx: self._open_slot_eq(i))
            btn_eq.pack(side="right")

            self.slot_widgets[idx] = {
                "cv": cv_led, "led": led_id, "chk_en": chk_en, "btn_mode": btn_mode,
                "btn_off": btn_off, "btn_mute": btn_mute,
                "lbl_src": lbl_src, "ent_dev": ent_dev, "cb_voip": cb_voip,
                "cb_ch": cb_ch, "cb_gain": cb_g, "btn_eq": btn_eq,
            }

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

        f_v_eco = ttk.Frame(f_st)
        f_v_eco.pack(fill="x", padx=8, pady=(4, 2))

        self.btn_voice_vu_toggle = tk.Button(
            f_v_eco,
            text="ATTIVA BARRA VU (Pausa Eco UI)",
            command=self._toggle_voice_vu_test,
            bg="#0284c7",
            fg="#ffffff",
            activebackground="#0369a1",
            activeforeground="#ffffff",
            font=("Arial", 8, "bold"),
            padx=10,
            pady=2,
        )
        self.btn_voice_vu_toggle.pack(side="left", padx=(0, 8))

        tk.Label(
            f_v_eco,
            text="Azzurro = Barra grafica in pausa (zero ridisegni UI). "
            "Arancione = VU Peak Meter C attivo in tempo reale.",
            font=("Arial", 7, "italic"),
            fg="#444444",
            anchor="w",
        ).pack(side="left", fill="x", expand=True)

        self.cv_voice_vu = tk.Canvas(
            f_st, width=720, height=18, bg="#14171c", highlightthickness=1, highlightbackground="#2c333d"
        )
        self.cv_voice_vu.pack(fill="x", padx=8, pady=(4, 2))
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
            monitor_exclude_voice=bool(self.var_mon_no_voice.get()),
            monitor_post_master=bool(self.var_mon_post_master.get()),
            monitor_target_prefix=mon_prefix or "system:playback",

            global_off_air=bool(self.var_global_off_air.get()),
            **{
                k: v
                for idx in range(1, 5)
                for k, v in {
                    f"mic{idx}_enable": bool(self.slot_vars[idx]["en"].get()),
                    f"mic{idx}_mute": bool(self.slot_vars[idx]["mute"].get()),
                    f"mic{idx}_off_air": bool(self.slot_vars[idx]["off_air"].get()),
                    f"mic{idx}_is_minus": bool(self.slot_vars[idx]["is_minus"].get()),
                    f"mic{idx}_voip_app": self._voip_label_to_id.get(str(self.slot_vars[idx]["voip_label"].get()), "telegram"),
                    f"mic{idx}_device": str(self.slot_vars[idx]["dev"].get()).strip() or getattr(HAL, f"default_mic{idx}"),
                    f"mic{idx}_channels": _safe_int(self.slot_vars[idx]["ch"].get(), 1, 1, 2),
                    f"mic{idx}_gain_db": _safe_float(self.slot_vars[idx]["gain"].get(), 0.0, -24.0, 24.0),
                }.items()
            },

            duck_enable=bool(self.var_duck_en.get()),
            duck_threshold_db=_safe_float(self.var_duck_th.get(), -28.0, -60.0, -5.0),
            duck_reduction_db=_safe_float(self.var_duck_red.get(), -12.0, -30.0, -1.0),
            duck_attack_ms=_safe_float(self.var_duck_att.get(), 20.0, 2.0, 250.0),
            duck_release_ms=_safe_float(self.var_duck_rel.get(), 450.0, 50.0, 3000.0),
            eco_low_cpu=bool(self.var_eco_mode.get()),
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
                f"Nessun dispositivo secondario ({HAL.default_mic1}..) trovato su {HAL.os_name}.\n"
                "Collega il microfono USB e riprova.",
            )
            return

        pure_slots = [idx for idx in range(1, 5) if not bool(self.slot_vars[idx]["is_minus"].get())]
        for slot_idx, (dev_path, _) in zip(pure_slots, devs):
            self.slot_vars[slot_idx]["dev"].set(dev_path)
        summary = "\n".join(f"• {d} — {desc}" for d, desc in devs)
        self._on_live_param_change()
        if self.bus_active:
            with self.state_lock:
                self.restart_requested = True
        messagebox.showinfo("Microfoni USB Rilevati", f"Dispositivi individuati e assegnati ai canali Mic Puro:\n\n{summary}")

    def _toggle_mute(self, mic_num: int):
        sv = self.slot_vars[mic_num]
        sv["mute"].set(not sv["mute"].get())
        self._on_live_param_change()

    def _toggle_slot_off_air(self, mic_num: int):
        sv = self.slot_vars[mic_num]
        sv["off_air"].set(not sv["off_air"].get())
        self._on_live_param_change()

    def _toggle_global_off_air(self):
        self.var_global_off_air.set(not self.var_global_off_air.get())
        self._on_live_param_change()

    def _on_voice_monitor_toggled(self):
        if not bool(self.var_local_mon.get()) and bool(self.var_mon_post_master.get()):
            self.var_mon_post_master.set(False)
        self._on_live_param_change()

    def _toggle_post_master_monitor(self):
        if _get_active_clock_source() == "system":
            return
        new_state = not bool(self.var_mon_post_master.get())
        self.var_mon_post_master.set(new_state)
        if new_state and not bool(self.var_local_mon.get()):
            self.var_local_mon.set(True)
        self._on_live_param_change()

    def _toggle_slot_minus(self, mic_num: int):

        sv = self.slot_vars[mic_num]
        sv["is_minus"].set(not sv["is_minus"].get())
        self._on_slot_structure_change(mic_num)

    def _on_slot_structure_change(self, mic_num: int):
        self._on_live_param_change()
        if self.bus_active:
            with self.state_lock:
                self.restart_requested = True

    def _open_slot_eq(self, mic_num: int):
        eq_script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "SonoBeam_eq.py")
        if os.path.exists(eq_script):
            subprocess.Popen([sys.executable, eq_script, "--role", f"mic{mic_num}"])

    def _on_live_param_change(self):
        self._refresh_leds()
        cfg = self._collect_cfg()
        hub_updated = push_voice_ctrl_to_hub(cfg, bus_active=self.bus_active)
        try:
            save_voice_config(cfg)
            broadcast_sonobeam_event("VOICE_PARAM_CHANGED")
        except OSError:
            pass
        if self.bus_active:
            if hub_updated:
                with self.state_lock:
                    self.status_msg = "Regia Voce & Auto-Ducking attivi in C sull'Hub (0.0 ms latenza, live)"
            else:
                with self.state_lock:
                    self.restart_requested = True

    def _toggle_voice_vu_test(self):
        new_eco = not bool(self.var_eco_mode.get())
        self.var_eco_mode.set(new_eco)
        self._last_voice_vu_state = None
        self._refresh_leds()
        try:
            save_voice_config(self._collect_cfg())
        except OSError:
            pass

    def _refresh_leds(self):

        no_soundcard = (_get_active_clock_source() == "system")
        if no_soundcard and self.bus_active:
            self.toggle_bus()
        if hasattr(self, "btn_master"):
            self.btn_master.config(state="disabled" if no_soundcard else "normal")
        if hasattr(self, "chk_voice_mon"):
            self.chk_voice_mon.config(state="disabled" if no_soundcard else "normal")
        if hasattr(self, "chk_voice_no_voice"):
            self.chk_voice_no_voice.config(state="disabled" if no_soundcard else "normal")
        pm_on = bool(self.var_mon_post_master.get()) and not no_soundcard
        if hasattr(self, "btn_voice_post_master"):
            self.btn_voice_post_master.configure(
                text="ASCOLTO MASTER: ON" if pm_on else "Ascolto Master",
                bg="#d97706" if pm_on else "#334155",
                activebackground="#b45309" if pm_on else "#475569",
                fg="#ffffff",
                state="disabled" if no_soundcard else "normal",
            )
        g_off = bool(self.var_global_off_air.get())

        if hasattr(self, "btn_global_off_air"):
            if g_off:
                self.btn_global_off_air.configure(text="FUORI ONDA (PARLA IN LOCALE)", bg="#d97706", fg="#ffffff")
            else:
                self.btn_global_off_air.configure(text="DIRETTA ATTIVA (TUTTI IN ONDA)", bg="#1e293b", fg="#ffffff")
            self.btn_global_off_air.config(state="disabled" if no_soundcard else "normal")

        slot_state = "disabled" if no_soundcard else "normal"
        combo_state = "disabled" if no_soundcard else "readonly"

        for idx in range(1, 5):
            sv = self.slot_vars[idx]
            sw = self.slot_widgets[idx]
            en = bool(sv["en"].get()) and not no_soundcard
            mt = bool(sv["mute"].get())
            off_a = bool(sv["off_air"].get()) or g_off
            is_min = bool(sv["is_minus"].get())

            led_col = "#555555" if not en else ("#FF8800" if mt else ("#0284c7" if off_a else "#00FF00"))
            sw["cv"].itemconfig(sw["led"], fill=led_col)

            sw["chk_en"].config(state=slot_state)
            sw["btn_mode"].configure(
                text="MIX-MINUS" if is_min else "MIC PURO",
                bg="#0284c7" if is_min else "#334155",
                fg="#ffffff",
                state=slot_state,
            )
            sw["btn_off"].configure(
                text="FUORI ONDA" if bool(sv["off_air"].get()) else "IN ONDA",
                bg="#d97706" if bool(sv["off_air"].get()) else "#1e293b",
                fg="#ffffff",
                state=slot_state,
            )
            sw["btn_mute"].configure(
                text="MUTED" if mt else "ON AIR",
                bg="#cc0000" if mt else "#007700",
                fg="#ffffff",
                state=slot_state,
            )
            sw["cb_ch"].config(state=combo_state)
            sw["cb_gain"].config(state=slot_state)
            sw["btn_eq"].config(state=slot_state)
            if is_min:
                sw["lbl_src"].configure(text="App VoIP:")
                sw["ent_dev"].pack_forget()
                sw["cb_voip"].config(state=combo_state)
                sw["cb_voip"].pack(side="left", padx=(0, 6))
            else:
                sw["lbl_src"].configure(text="Device USB:")
                sw["cb_voip"].pack_forget()
                sw["ent_dev"].config(state=slot_state)
                sw["ent_dev"].pack(side="left", padx=(0, 6))

        self.cv_dk.itemconfig(self.led_dk, fill="#00FF00" if self.var_duck_en.get() else "#555555")

        if hasattr(self, "btn_voice_vu_toggle"):
            if self.var_eco_mode.get():
                self.btn_voice_vu_toggle.configure(
                    text="ATTIVA BARRA VU (Pausa Eco UI)",
                    bg="#0284c7",
                    activebackground="#0369a1",
                )
            else:
                self.btn_voice_vu_toggle.configure(
                    text="METTI IN PAUSA VU (Eco UI)",
                    bg="#d97706",
                    activebackground="#b45309",
                )

    def toggle_bus(self):
        if not self.bus_active:
            if _get_active_clock_source() == "system":
                messagebox.showwarning(
                    "Regia Voce Disabilitata",
                    "Con il Clock di Sistema (Software) la Regia Voce e i mixer sono disabilitati.\n\n"
                    "Seleziona 'Scheda Audio (Quarzo Hardware)' in SonoBeam per attivarli.",
                )
                return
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
            cfg_now = self._collect_cfg()
            push_voice_ctrl_to_hub(cfg_now, bus_active=True)
            self.worker_thread = threading.Thread(target=self._hub_voice_loop, args=(ev,), daemon=True)
            self.worker_thread.start()
        else:
            self.stop_event.set()
            self.bus_active = False
            self.btn_master.configure(text="ATTIVA BUS VOCE", bg="#007700")
            cfg_now = self._collect_cfg()
            push_voice_ctrl_to_hub(cfg_now, bus_active=False)

    def _hub_voice_loop(self, stop_ev: threading.Event):

        feed_proc: Optional[subprocess.Popen] = None
        os.makedirs(BASE_CONFIG_DIR, exist_ok=True)
        try:
            with open(VOICE_LOCK_PATH, "w", encoding="utf-8") as fp:
                fp.write(str(os.getpid()))
        except OSError:
            pass
        voice_event_bus = SonoBeamEventBus("voice")
        broadcast_sonobeam_event("VOICE_ON")

        def _stop_feeder(p: Optional[subprocess.Popen]) -> None:
            if p is None:
                return
            br = getattr(p, "_jack_bridge", None)
            if br is not None:
                br.close()
                setattr(p, "_jack_bridge", None)
            if p.poll() is None:
                try:
                    p.terminate()
                    p.wait(timeout=1.5)
                except subprocess.TimeoutExpired:
                    p.kill()
                except OSError:
                    pass

        try:
            from sonobeam_jack import get_c_helper_error
            cfg = self._collect_cfg()
            hub_ok = push_voice_ctrl_to_hub(cfg, bus_active=True)
            links_n, feed_proc = sync_mics_to_hub(cfg, active=True)
            c_err = get_c_helper_error()
            with self.state_lock:
                self.active_proc = feed_proc
                if not hub_ok and c_err:
                    self.status_msg = f"AVVISO MOTORE C: {c_err}"
                else:
                    self.status_msg = f"Regia Voce & Auto-Ducking attivi in C sull'Hub (0.0 ms | {links_n} porte Mic)"

            last_feed_spawn = time.monotonic()
            while not stop_ev.is_set():
                now_f = time.monotonic()
                if feed_proc is not None and feed_proc.poll() is not None:
                    _stop_feeder(feed_proc)
                    feed_proc = None
                    if now_f - last_feed_spawn >= 1.5:
                        with self.state_lock:
                            self.restart_requested = True

                with self.state_lock:
                    need_rewire = self.restart_requested
                    self.restart_requested = False

                if need_rewire:
                    _stop_feeder(feed_proc)
                    feed_proc = None
                    last_feed_spawn = time.monotonic()
                    cfg = self._collect_cfg()
                    push_voice_ctrl_to_hub(cfg, bus_active=True)
                    links_n, feed_proc = sync_mics_to_hub(cfg, active=True)
                    with self.state_lock:
                        self.active_proc = feed_proc
                        self.status_msg = f"Regia Voce aggiornata sull'Hub C (0.0 ms | {links_n} porte Mic)"

                ev_list = voice_event_bus.drain_events()
                if ev_list:
                    if any("MON_" in ev for ev in ev_list) and os.path.exists(MAIN_CONFIG_PATH):
                        try:
                            with config_file_lock():
                                with open(MAIN_CONFIG_PATH, "r", encoding="utf-8") as fp:
                                    brd_sync = json.load(fp).get("broadcast", {})
                            if isinstance(brd_sync, dict):
                                d_mon = bool(brd_sync.get("jack_local_monitor", self.var_local_mon.get()))
                                d_pm = bool(brd_sync.get("jack_monitor_post_master", False))
                                def _sync_mon_ui(m_v=d_mon, pm_v=d_pm):
                                    self.var_local_mon.set(m_v)
                                    self.var_mon_post_master.set(pm_v)
                                    self._refresh_leds()
                                self.root.after(0, _sync_mon_ui)
                        except Exception:
                            pass
                    cfg = self._collect_cfg()
                    push_voice_ctrl_to_hub(cfg, bus_active=True)
                    if any("CLOCK_" in ev for ev in ev_list):
                        try:
                            self.root.after(0, self._refresh_leds)
                        except RuntimeError:
                            pass

                time.sleep(0.08)
        finally:
            _stop_feeder(feed_proc)
            cfg_end = self._collect_cfg()
            push_voice_ctrl_to_hub(cfg_end, bus_active=False)
            sync_mics_to_hub(cfg_end, active=False)
            voice_event_bus.close()
            remove_if_exists(VOICE_LOCK_PATH)
            broadcast_sonobeam_event("VOICE_OFF")
            with self.state_lock:
                self.active_proc = None
                self.voice_peak_db = -60.0
                self.status_msg = "Bus Voce disattivato — Hub C in bypass diretto (0.0 ms)"

    def _poll_status(self):
        with self.state_lock:
            msg = self.status_msg
        vu_paused = bool(self.var_eco_mode.get())
        if self.bus_active and not vu_paused:
            _, _, pk = get_hub_peaks_db()
        else:
            pk = -60.0

        if hasattr(self, "cv_voice_vu"):
            if not self.bus_active:
                vu_state = ("off", 0.0)
            elif vu_paused:
                vu_state = ("paused", 0.0)
            else:
                vu_state = ("live", round(pk, 1))

            if vu_state != getattr(self, "_last_voice_vu_state", None):
                self._last_voice_vu_state = vu_state
                self.cv_voice_vu.delete("all")
                if not self.bus_active:
                    self.cv_voice_vu.create_text(
                        8,
                        9,
                        text="VOCE PEAK: Standby (attiva Bus Voce per misurazione C a 0% CPU)",
                        anchor="w",
                        fill="#8b949e",
                        font=("TkFixedFont", 8, "bold"),
                    )
                elif vu_paused:
                    self.cv_voice_vu.create_text(
                        8,
                        9,
                        text="VOCE PEAK: Barra grafica in pausa (Eco UI — premi il pulsante sopra per attivare)",
                        anchor="w",
                        fill="#38bdf8",
                        font=("TkFixedFont", 8, "bold"),
                    )
                else:
                    w = max(200, self.cv_voice_vu.winfo_width())
                    norm = min(1.0, max(0.0, (pk + 60.0) / 60.0))
                    fx = int(round(norm * w))
                    g_end = int(w * 0.72)
                    y_end = int(w * 0.90)
                    if fx > 0:
                        self.cv_voice_vu.create_rectangle(0, 2, min(fx, g_end), 16, fill="#0284c7", outline="")
                        if fx > g_end:
                            self.cv_voice_vu.create_rectangle(g_end, 2, min(fx, y_end), 16, fill="#e2e8f0", outline="")
                        if fx > y_end:
                            self.cv_voice_vu.create_rectangle(y_end, 2, fx, 16, fill="#991b1b", outline="")
                    v_txt = f"VOCE PEAK (Hub C): {pk:5.1f} dBFS"
                    self.cv_voice_vu.create_text(
                        9, 10, text=v_txt, anchor="w", fill="#0d1117", font=("TkFixedFont", 8, "bold")
                    )
                    self.cv_voice_vu.create_text(
                        8, 9, text=v_txt, anchor="w", fill="#f8fafc", font=("TkFixedFont", 8, "bold")
                    )

        self.lbl_status.configure(text=msg, fg="#007700" if self.bus_active else "#444444")
        poll_ms = 100 if (self.bus_active and not vu_paused) else 300
        self.root.after(poll_ms, self._poll_status)

    def on_close(self):
        was_running = bool(self.worker_thread and self.worker_thread.is_alive())
        self.stop_event.set()
        with self.state_lock:
            p = self.active_proc
        if p is not None:
            bridge = getattr(p, "_jack_bridge", None)
            if bridge is not None:
                bridge.close()
                setattr(p, "_jack_bridge", None)
            if p.poll() is None:
                try:
                    p.terminate()
                    p.wait(timeout=1.5)
                except subprocess.TimeoutExpired:
                    p.kill()
                except OSError:
                    pass
        if was_running and self.worker_thread is not None:
            self.worker_thread.join(timeout=3.0)
        reset_voice_defaults_and_push()
        try:
            if os.path.lexists(VOICE_LOCK_PATH):
                os.remove(VOICE_LOCK_PATH)
        except OSError:
            pass
        from sonobeam_jack import close_native_jack_probe
        close_native_jack_probe()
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
