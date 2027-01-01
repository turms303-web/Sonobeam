#!/usr/bin/env python3
"""
SonoBeam_eq.py - Equalizzatore Parametrico 32 Bande & Router Modulare (NetBSD 11.1)
Supporta modalità Stereo (Linked), Dual-Mono (Left/Right) e Mid/Side con elaborazione
interna a 64-bit float (dblp) e inserimento modulare su Musica, Voce, Master o Doppio Bus.
"""

from dataclasses import asdict, dataclass, field
import json
import math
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
from tkinter import filedialog, messagebox, ttk
from typing import Dict, List, Optional, Tuple

from sonobeam_common import (
    BASE_CONFIG_DIR,
    CONFIG_LOCK_PATH,
    CONFIG_PATH as MAIN_CONFIG_PATH,
    EQ_PRESETS_DIR,
    VOICE_CONFIG_PATH,
    SonoBeamEventBus,
    atomic_write_json,
    attach_players_to_hub_only,
    broadcast_sonobeam_event,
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

from sonobeam_jack import ensure_persistent_jack_hub, update_hub_eq_bank
from sonobeam_hal import HAL

def normalize_eq_role(role: str) -> str:
    r = str(role).strip().lower()
    if r in ("mic1", "voice", "voice1"):
        return "mic1"
    if r in ("mic2", "voice2"):
        return "mic2"
    if r in ("mic3", "voice3"):
        return "mic3"
    if r in ("mic4", "voice4"):
        return "mic4"
    if r in ("jingle", "jingles", "pad"):
        return "jingle"
    return "music"


def get_eq_config_path(role: str) -> str:
    clean_role = normalize_eq_role(role)
    return os.path.join(BASE_CONFIG_DIR, f"eq_{clean_role}.conf")


def default_bus_name_for_role(role: str) -> str:
    clean_role = normalize_eq_role(role)
    if clean_role in ("mic1", "mic2", "mic3", "mic4"):
        return f"SonoBeam_EQ_Mic{clean_role[-1]}"
    if clean_role == "jingle":
        return "SonoBeam_EQ_Jingle"
    return "SonoBeam_EQ_Music"

ISO_32_FREQS: List[float] = [
    20.0, 25.0, 31.5, 40.0, 50.0, 63.0, 80.0, 100.0,
    125.0, 160.0, 200.0, 250.0, 315.0, 400.0, 500.0, 630.0,
    800.0, 1000.0, 1250.0, 1600.0, 2000.0, 2500.0, 3150.0, 4000.0,
    5000.0, 6300.0, 8000.0, 10000.0, 12500.0, 14000.0, 16000.0, 20000.0,
]

@dataclass
class EQBandConfig:
    enabled: bool = True
    freq: float = 1000.0
    gain_db: float = 0.0
    q: float = 4.32
    filter_type: str = "peaking"  # "peaking" | "lowshelf" | "highshelf" | "highpass" | "lowpass" | "notch"
    slope: int = 2                # 1=6dB, 2=12dB, 3=18dB, 4=24dB (per highpass/lowpass)


def _default_32_bands() -> List[EQBandConfig]:
    bands: List[EQBandConfig] = []
    for idx, f_hz in enumerate(ISO_32_FREQS):
        ftype = "lowshelf" if idx == 0 else ("highshelf" if idx == 31 else "peaking")
        q_val = 0.71 if ftype in ("lowshelf", "highshelf") else 4.32
        bands.append(EQBandConfig(enabled=True, freq=f_hz, gain_db=0.0, q=q_val, filter_type=ftype, slope=2))
    return bands


@dataclass
class EQChannelBankConfig:
    process_mode: str = "stereo"  # "stereo" | "dual_mono" | "mid_side"
    preamp_db: float = 0.0
    output_gain_db: float = 0.0
    limiter_enable: bool = True
    bands_stereo: List[EQBandConfig] = field(default_factory=_default_32_bands)
    bands_left: List[EQBandConfig] = field(default_factory=_default_32_bands)
    bands_right: List[EQBandConfig] = field(default_factory=_default_32_bands)
    bands_mid: List[EQBandConfig] = field(default_factory=_default_32_bands)
    bands_side: List[EQBandConfig] = field(default_factory=_default_32_bands)


@dataclass
class EQMixerConfig:
    role: str = "music"  # "music" | "mic1" | "mic2"
    sample_rate: int = 48000
    global_bypass: bool = False
    bus_name: str = "SonoBeam_EQ_Music"
    bank: EQChannelBankConfig = field(default_factory=EQChannelBankConfig)


def push_eq_bank_to_hub(cfg: EQMixerConfig) -> bool:
    """Calcola i 32 biquad RBJ e li aggiorna in tempo reale nell'Hub C senza riavviare processi."""
    role_map = {"music": 0, "mic1": 1, "mic2": 2, "jingle": 3, "mic3": 4, "mic4": 5}
    bank_id = role_map.get(normalize_eq_role(cfg.role), 0)
    bank = cfg.bank
    sr = float(get_jack_sample_rate() or cfg.sample_rate or 48000)
    mode_str = bank.process_mode.lower()
    mode_id = 1 if mode_str == "dual_mono" else (2 if mode_str == "mid_side" else 0)

    def _pack_bands(bands: List[EQBandConfig]) -> Tuple[List[int], List[float]]:
        en_list: List[int] = []
        c_list: List[float] = []
        for idx in range(32):
            b = bands[idx] if idx < len(bands) else EQBandConfig(enabled=False)
            ftype = b.filter_type.lower()
            is_flat = (ftype in ("peaking", "lowshelf", "highshelf") and abs(b.gain_db) < 0.02)
            if not b.enabled or is_flat:
                en_list.append(0)
                c_list.extend([1.0, 0.0, 0.0, 0.0, 0.0])
            else:
                b0, b1, b2, a0, a1, a2 = _biquad_coeffs_rbj(b, sr)
                inv_a0 = 1.0 / (a0 if abs(a0) > 1e-18 else 1.0)
                en_list.append(1)
                c_list.extend([b0 * inv_a0, b1 * inv_a0, b2 * inv_a0, a1 * inv_a0, a2 * inv_a0])
        return en_list, c_list

    if mode_id == 1:
        b0_list, b1_list = bank.bands_left, bank.bands_right
    elif mode_id == 2:
        b0_list, b1_list = bank.bands_mid, bank.bands_side
    else:
        b0_list, b1_list = bank.bands_stereo, bank.bands_stereo

    en0, c0 = _pack_bands(b0_list)
    en1, c1 = _pack_bands(b1_list)
    pre_lin = 10.0 ** (max(-18.0, min(18.0, float(bank.preamp_db))) / 20.0)
    out_lin = 10.0 ** (max(-18.0, min(18.0, float(bank.output_gain_db))) / 20.0)

    ensure_persistent_jack_hub("SonoBeam_Hub")
    return update_hub_eq_bank(
        bank_id=bank_id,
        bypass=bool(cfg.global_bypass),
        mode=mode_id,
        preamp_lin=pre_lin,
        out_gain_lin=out_lin,
        limiter_enable=bool(bank.limiter_enable),
        en0=en0,
        coeffs0=c0,
        en1=en1,
        coeffs1=c1,
    )

def _parse_band_list(raw_list: object) -> List[EQBandConfig]:
    defaults = _default_32_bands()
    if not isinstance(raw_list, list):
        return defaults
    out: List[EQBandConfig] = []
    for idx in range(32):
        if idx < len(raw_list) and isinstance(raw_list[idx], dict):
            item = raw_list[idx]
            valid = {k: v for k, v in item.items() if k in EQBandConfig.__dataclass_fields__}
            b = EQBandConfig(**valid)
            b.freq = max(15.0, min(22000.0, float(b.freq)))
            b.gain_db = max(-24.0, min(24.0, float(b.gain_db)))
            b.q = max(0.10, min(20.0, float(b.q)))
            b.slope = max(1, min(4, int(b.slope)))
            out.append(b)
        else:
            out.append(defaults[idx])
    return out


def _parse_bank(raw_bank: object) -> EQChannelBankConfig:
    if not isinstance(raw_bank, dict):
        return EQChannelBankConfig()
    mode = str(raw_bank.get("process_mode", "stereo")).strip().lower()
    if mode not in ("stereo", "dual_mono", "mid_side"):
        mode = "stereo"
    return EQChannelBankConfig(
        process_mode=mode,
        preamp_db=max(-18.0, min(18.0, float(raw_bank.get("preamp_db", 0.0)))),
        output_gain_db=max(-18.0, min(18.0, float(raw_bank.get("output_gain_db", 0.0)))),
        limiter_enable=bool(raw_bank.get("limiter_enable", True)),
        bands_stereo=_parse_band_list(raw_bank.get("bands_stereo")),
        bands_left=_parse_band_list(raw_bank.get("bands_left")),
        bands_right=_parse_band_list(raw_bank.get("bands_right")),
        bands_mid=_parse_band_list(raw_bank.get("bands_mid")),
        bands_side=_parse_band_list(raw_bank.get("bands_side")),
    )


def save_eq_config(cfg: EQMixerConfig, path: Optional[str] = None) -> None:
    target = path or get_eq_config_path(cfg.role)
    with config_file_lock():
        atomic_write_json(target, asdict(cfg), mode=0o600)


def load_eq_config(role: str = "music", path: Optional[str] = None) -> EQMixerConfig:
    clean_role = normalize_eq_role(role)
    target = path or get_eq_config_path(clean_role)
    cfg = EQMixerConfig(role=clean_role, bus_name=default_bus_name_for_role(clean_role))
    if os.path.exists(target):
        try:
            with config_file_lock():
                with open(target, "r", encoding="utf-8") as fp:
                    raw = json.load(fp)
            if isinstance(raw, dict):
                cfg.global_bypass = bool(raw.get("global_bypass", False))
                custom_bus = str(raw.get("bus_name", "")).strip()
                if custom_bus:
                    cfg.bus_name = custom_bus
                if "bank" in raw:
                    cfg.bank = _parse_bank(raw.get("bank"))
                elif clean_role in ("mic1", "mic2") and "voice_bank" in raw:
                    cfg.bank = _parse_bank(raw.get("voice_bank"))
                elif clean_role == "music" and "music_bank" in raw:
                    cfg.bank = _parse_bank(raw.get("music_bank"))
        except (OSError, ValueError, TypeError):
            cfg = EQMixerConfig(role=clean_role, bus_name=default_bus_name_for_role(clean_role))

    jack_sr = get_jack_sample_rate()
    if jack_sr is not None:
        cfg.sample_rate = jack_sr
    return cfg

def _biquad_coeffs_rbj(band: EQBandConfig, sample_rate: float) -> Tuple[float, float, float, float, float, float]:
    """Calcola i coefficienti biquad normalizzati (b0, b1, b2, a0, a1, a2) secondo RBJ Cookbook."""
    fs = max(8000.0, float(sample_rate))
    f0 = max(10.0, min(fs * 0.48, float(band.freq)))
    q = max(0.10, min(20.0, float(band.q)))
    gain = max(-24.0, min(24.0, float(band.gain_db)))
    ftype = band.filter_type.lower()

    w0 = 2.0 * math.pi * f0 / fs
    cos_w0 = math.cos(w0)
    sin_w0 = math.sin(w0)
    alpha = sin_w0 / (2.0 * q)
    a_amp = 10.0 ** (gain / 40.0)

    if ftype == "lowshelf":
        sq = 2.0 * math.sqrt(a_amp) * alpha
        b0 = a_amp * ((a_amp + 1.0) - (a_amp - 1.0) * cos_w0 + sq)
        b1 = 2.0 * a_amp * ((a_amp - 1.0) - (a_amp + 1.0) * cos_w0)
        b2 = a_amp * ((a_amp + 1.0) - (a_amp - 1.0) * cos_w0 - sq)
        a0 = (a_amp + 1.0) + (a_amp - 1.0) * cos_w0 + sq
        a1 = -2.0 * ((a_amp - 1.0) + (a_amp + 1.0) * cos_w0)
        a2 = (a_amp + 1.0) + (a_amp - 1.0) * cos_w0 - sq
    elif ftype == "highshelf":
        sq = 2.0 * math.sqrt(a_amp) * alpha
        b0 = a_amp * ((a_amp + 1.0) + (a_amp - 1.0) * cos_w0 + sq)
        b1 = -2.0 * a_amp * ((a_amp - 1.0) + (a_amp + 1.0) * cos_w0)
        b2 = a_amp * ((a_amp + 1.0) + (a_amp - 1.0) * cos_w0 - sq)
        a0 = (a_amp + 1.0) - (a_amp - 1.0) * cos_w0 + sq
        a1 = 2.0 * ((a_amp - 1.0) - (a_amp + 1.0) * cos_w0)
        a2 = (a_amp + 1.0) - (a_amp - 1.0) * cos_w0 - sq
    elif ftype == "highpass":
        b0 = (1.0 + cos_w0) / 2.0
        b1 = -(1.0 + cos_w0)
        b2 = (1.0 + cos_w0) / 2.0
        a0 = 1.0 + alpha
        a1 = -2.0 * cos_w0
        a2 = 1.0 - alpha
    elif ftype == "lowpass":
        b0 = (1.0 - cos_w0) / 2.0
        b1 = 1.0 - cos_w0
        b2 = (1.0 - cos_w0) / 2.0
        a0 = 1.0 + alpha
        a1 = -2.0 * cos_w0
        a2 = 1.0 - alpha
    elif ftype == "notch":
        b0 = 1.0
        b1 = -2.0 * cos_w0
        b2 = 1.0
        a0 = 1.0 + alpha
        a1 = -2.0 * cos_w0
        a2 = 1.0 - alpha
    else:  # peaking
        b0 = 1.0 + alpha * a_amp
        b1 = -2.0 * cos_w0
        b2 = 1.0 - alpha * a_amp
        a0 = 1.0 + alpha / a_amp
        a1 = -2.0 * cos_w0
        a2 = 1.0 - alpha / a_amp

    return b0, b1, b2, a0, a1, a2


def evaluate_band_response_db(band: EQBandConfig, eval_freqs: List[float], sample_rate: float = 48000.0) -> List[float]:
    """Calcola la risposta in magnitudine (dB) di una singola banda alle frequenze indicate."""
    if not band.enabled:
        return [0.0] * len(eval_freqs)
    ftype = band.filter_type.lower()
    if ftype in ("peaking", "lowshelf", "highshelf") and abs(band.gain_db) < 0.02:
        return [0.0] * len(eval_freqs)

    b0, b1, b2, a0, a1, a2 = _biquad_coeffs_rbj(band, sample_rate)
    stages = max(1, (int(band.slope) + 1) // 2) if ftype in ("highpass", "lowpass") else 1
    fs = max(8000.0, float(sample_rate))
    out: List[float] = []

    for f_hz in eval_freqs:
        w = 2.0 * math.pi * f_hz / fs
        cos1 = math.cos(w)
        sin1 = math.sin(w)
        cos2 = math.cos(2.0 * w)
        sin2 = math.sin(2.0 * w)

        num_re = b0 + b1 * cos1 + b2 * cos2
        num_im = -b1 * sin1 - b2 * sin2
        den_re = a0 + a1 * cos1 + a2 * cos2
        den_im = -a1 * sin1 - a2 * sin2

        num_mag2 = num_re * num_re + num_im * num_im
        den_mag2 = max(1e-24, den_re * den_re + den_im * den_im)
        db = 10.0 * math.log10(max(1e-12, num_mag2 / den_mag2)) * stages
        out.append(max(-36.0, min(36.0, db)))
    return out


def evaluate_chain_response_db(
    bands: List[EQBandConfig],
    eval_freqs: List[float],
    sample_rate: float = 48000.0,
    preamp_db: float = 0.0,
    output_gain_db: float = 0.0,
) -> List[float]:
    """Somma la risposta in dB dell'intera catena a 32 bande + preamp/output."""
    total = [float(preamp_db) + float(output_gain_db)] * len(eval_freqs)
    for b in bands:
        if not b.enabled:
            continue
        resp = evaluate_band_response_db(b, eval_freqs, sample_rate)
        for i in range(len(eval_freqs)):
            total[i] = max(-36.0, min(36.0, total[i] + resp[i]))
    return total
def _band_to_ffmpeg_filters(band: EQBandConfig, sample_rate: int) -> List[str]:
    """Converte una singola EQBandConfig in uno o più filtri biquad ffmpeg."""
    if not band.enabled:
        return []
    ftype = band.filter_type.lower()
    f_hz = max(15.0, min(sample_rate * 0.48, float(band.freq)))
    q = max(0.10, min(20.0, float(band.q)))
    gain = max(-24.0, min(24.0, float(band.gain_db)))

    if ftype in ("peaking", "lowshelf", "highshelf") and abs(gain) < 0.05:
        return []

    if ftype == "lowshelf":
        return [f"lowshelf=f={f_hz:.2f}:t=q:w={q:.3f}:g={gain:.2f}"]
    if ftype == "highshelf":
        return [f"highshelf=f={f_hz:.2f}:t=q:w={q:.3f}:g={gain:.2f}"]
    if ftype == "notch":
        return [f"bandreject=f={f_hz:.2f}:t=q:w={q:.3f}"]
    if ftype == "highpass":
        stages = max(1, (int(band.slope) + 1) // 2)
        return [f"highpass=f={f_hz:.2f}:t=q:w={q:.3f}" for _ in range(stages)]
    if ftype == "lowpass":
        stages = max(1, (int(band.slope) + 1) // 2)
        return [f"lowpass=f={f_hz:.2f}:t=q:w={q:.3f}" for _ in range(stages)]
    return [f"equalizer=f={f_hz:.2f}:t=q:w={q:.3f}:g={gain:.2f}"]


def _build_band_chain_str(bands: List[EQBandConfig], sample_rate: int) -> str:
    items: List[str] = []
    for b in bands:
        items.extend(_band_to_ffmpeg_filters(b, sample_rate))
    return ",".join(items) if items else "anull"

def _probe_usb_mic_for_role(role: str, sample_rate: int) -> Optional[Tuple[str, int]]:
    """Individua l'eventuale device USB/secondario configurato per mic1..mic4 tramite HAL."""
    clean = normalize_eq_role(role)
    if clean not in ("mic1", "mic2", "mic3", "mic4"):
        return None

    m_num = int(clean[-1])
    dev = getattr(HAL, f"default_mic{m_num}", HAL.default_mic1)
    ch = 1

    if os.path.exists(VOICE_CONFIG_PATH):
        try:
            with open(VOICE_CONFIG_PATH, "r", encoding="utf-8") as fp:
                vraw = json.load(fp)
            if isinstance(vraw, dict):
                dev = str(vraw.get(f"mic{m_num}_device", dev)).strip() or dev
                ch = max(1, min(2, int(vraw.get(f"mic{m_num}_channels", 1))))
        except (OSError, ValueError, TypeError):
            pass

    if not dev or dev == HAL.default_device:
        return None

    HAL.prepare_capture_device(dev, sample_rate, ch, blk_ms=20)
    if HAL.is_device_available(dev):
        return dev, ch

    if is_voice_lock_alive():
        return "BUSY", ch
    return None

def build_eq_bus_pipeline(
    bank: EQChannelBankConfig,
    bus_base_name: str,
    sample_rate: int,
    global_bypass: bool = False,
    ms_solo_mode: str = "both",  # "both" | "mid" | "side"
    role: str = "music",
) -> Tuple[Optional[subprocess.Popen], str, bool]:
    """
    Avvia un processo ffmpeg JACK a 64-bit float (dblp) per il banco EQ selezionato.
    Per mic1/mic2 usa automaticamente il device USB (/dev/audio1 o /dev/audio2) se presente,
    altrimenti apre l'ingresso JACK dedicato (<bus_base_name>_In).
    """
    ffmpeg_bin = find_ffmpeg_bin()
    if not ffmpeg_bin:
        return None, "Binario ffmpeg6 / ffmpeg non trovato.", False
    if not is_jack_running():
        return None, "Server JACK non attivo.", False

    jack_sr = get_jack_sample_rate()
    rate = jack_sr if jack_sr is not None else max(8000, min(192000, int(sample_rate)))
    in_name = f"{bus_base_name}_In"
    out_name = f"{bus_base_name}_Out"

    usb_mic = _probe_usb_mic_for_role(role, rate)
    if usb_mic is not None and usb_mic[0] == "BUSY":
        return None, f"{bus_base_name}: in attesa rilascio device USB dalla Regia Voce...", True
    uses_usb = usb_mic is not None

    fc: List[str] = []
    src_node = "[0:a]"
    if uses_usb:
        fc.append(
            f"[0:a]aresample=async=1:first_pts=0,"
            f"aformat=sample_fmts=dblp:sample_rates={rate}:channel_layouts=stereo[usb_st]"
        )
        src_node = "[usb_st]"

    if global_bypass:
        fc.append(f"{src_node}anull[out_bus]")
    else:
        pre = max(-18.0, min(18.0, float(bank.preamp_db)))
        out_g = max(-18.0, min(18.0, float(bank.output_gain_db)))
        head: List[str] = [f"aformat=sample_fmts=dblp:sample_rates={rate}:channel_layouts=stereo"]
        if abs(pre) >= 0.05:
            head.append(f"volume={pre:.2f}dB")
        fc.append(f"{src_node}{','.join(head)}[pre_dbl]")

        mode = bank.process_mode.lower()
        if mode == "dual_mono":
            l_chain = _build_band_chain_str(bank.bands_left, rate)
            r_chain = _build_band_chain_str(bank.bands_right, rate)
            fc.append("[pre_dbl]channelsplit=channel_layout=stereo[in_l][in_r]")
            fc.append(f"[in_l]{l_chain}[eq_l]")
            fc.append(f"[in_r]{r_chain}[eq_r]")
            fc.append("[eq_l][eq_r]amerge=inputs=2[eq_done]")
        elif mode == "mid_side":
            m_chain = _build_band_chain_str(bank.bands_mid, rate)
            s_chain = _build_band_chain_str(bank.bands_side, rate)
            fc.append(
                "[pre_dbl]pan=stereo|c0=0.5*c0+0.5*c1|c1=0.5*c0-0.5*c1,"
                "channelsplit=channel_layout=stereo[in_m][in_s]"
            )
            fc.append(f"[in_m]{m_chain}[eq_m]")
            fc.append(f"[in_s]{s_chain}[eq_s]")
            fc.append("[eq_m][eq_s]amerge=inputs=2[ms_merged]")
            if ms_solo_mode == "mid":
                fc.append("[ms_merged]pan=stereo|c0=c0|c1=c0[eq_done]")
            elif ms_solo_mode == "side":
                fc.append("[ms_merged]pan=stereo|c0=c1|c1=-1*c1[eq_done]")
            else:
                fc.append("[ms_merged]pan=stereo|c0=c0+c1|c1=c0-c1[eq_done]")
        else:
            st_chain = _build_band_chain_str(bank.bands_stereo, rate)
            fc.append(f"[pre_dbl]{st_chain}[eq_done]")

        tail: List[str] = []
        if abs(out_g) >= 0.05:
            tail.append(f"volume={out_g:.2f}dB")
        tail.append(f"aformat=sample_fmts=fltp:sample_rates={rate}:channel_layouts=stereo")
        if bank.limiter_enable:
            tail.append("alimiter=limit=0.891:attack=5.0:release=50.0:level=false")
        fc.append(f"[eq_done]{','.join(tail)}[out_bus]")

    cmd: List[str] = [
        ffmpeg_bin,
        "-hide_banner",
        "-nostats",
        "-loglevel",
        "error",
        "-fflags",
        "nobuffer",
        "-flags",
        "low_delay",
        "-probesize",
        "32",
        "-analyzeduration",
        "0",
    ]


    from sonobeam_jack import JackDuplexBridge, is_native_libjack_available
    use_native_bridge = is_native_libjack_available()

    if uses_usb and usb_mic is not None:

        usb_dev, usb_ch = usb_mic
        cmd += HAL.build_ffmpeg_input_args(usb_dev, rate, usb_ch, queue_size=512)
        src_desc = f"USB {usb_dev}"
    elif use_native_bridge:
        cmd += ["-f", "f32le", "-ar", str(rate), "-ac", "2", "-i", "pipe:0"]
        src_desc = "JACK 32-bit"
    else:
        cmd += ["-f", "jack", "-ac", "2", "-i", in_name]
        src_desc = "JACK"

    cmd += ["-filter_complex", ";".join(fc), "-map", "[out_bus]"]
    if use_native_bridge:
        cmd += ["-f", "f32le", "-ar", str(rate), "-ac", "2", "-flush_packets", "1", "pipe:1"]
    else:
        cmd += ["-f", "jack", out_name]

    try:
        proc = subprocess.Popen(
            cmd if use_native_bridge else HAL.wrap_jack_cmd(cmd),
            stdin=subprocess.PIPE if (use_native_bridge and not uses_usb) else subprocess.DEVNULL,
            stdout=subprocess.PIPE if use_native_bridge else subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            bufsize=0,
        )
        if use_native_bridge:
            in_grps = [] if uses_usb else [(f"{bus_base_name}_In", 2)]
            out_grps = [(f"{bus_base_name}_Out", 2)]
            try:
                bridge = JackDuplexBridge(bus_base_name, in_grps, out_grps, proc)
                setattr(proc, "_jack_bridge", bridge)
            except Exception as b_exc:
                proc.terminate()
                return None, f"Errore bridge JACK {bus_base_name}: {b_exc}", uses_usb
        if proc.stderr is not None:
            os.set_blocking(proc.stderr.fileno(), False)
        return proc, f"{bus_base_name} attivo [{src_desc}] ({bank.process_mode.upper()}, 64-bit DSP)", uses_usb
    except OSError as exc:
        return None, f"Errore avvio {bus_base_name}: {exc}", uses_usb

def apply_factory_eq_preset(bank: EQChannelBankConfig, preset_name: str, target_channel: str = "stereo") -> None:
    """Applica un preset di fabbrica al canale selezionato del banco EQ."""
    bands = _default_32_bands()
    name = preset_name.strip().lower()

    if "warmth" in name:
        bands[2] = EQBandConfig(True, 30.0, 0.0, 0.71, "highpass", 2)
        bands[5] = EQBandConfig(True, 63.0, 2.2, 1.41, "peaking", 2)
        bands[8] = EQBandConfig(True, 125.0, 1.5, 1.80, "peaking", 2)
        bands[13] = EQBandConfig(True, 400.0, -1.8, 2.20, "peaking", 2)
        bands[22] = EQBandConfig(True, 3150.0, 1.5, 1.60, "peaking", 2)
        bands[29] = EQBandConfig(True, 14000.0, 2.0, 0.71, "highshelf", 2)
    elif "voice" in name:
        bands[6] = EQBandConfig(True, 85.0, 0.0, 0.71, "highpass", 4)
        bands[10] = EQBandConfig(True, 200.0, -2.5, 2.50, "peaking", 2)
        bands[14] = EQBandConfig(True, 500.0, -1.5, 2.00, "peaking", 2)
        bands[21] = EQBandConfig(True, 2500.0, 3.0, 1.80, "peaking", 2)
        bands[23] = EQBandConfig(True, 4000.0, 2.2, 2.20, "peaking", 2)
        bands[25] = EQBandConfig(True, 7200.0, -3.5, 5.50, "peaking", 2)
        bands[28] = EQBandConfig(True, 12500.0, 2.0, 0.71, "highshelf", 2)
    elif "loudness" in name:
        bands[4] = EQBandConfig(True, 50.0, 4.0, 0.71, "lowshelf", 2)
        bands[6] = EQBandConfig(True, 80.0, 2.5, 1.41, "peaking", 2)
        bands[17] = EQBandConfig(True, 1000.0, -2.0, 1.20, "peaking", 2)
        bands[27] = EQBandConfig(True, 10000.0, 3.5, 0.71, "highshelf", 2)
    elif "subsonic" in name:
        bands[2] = EQBandConfig(True, 30.0, 0.0, 0.71, "highpass", 4)
    elif "air" in name:
        bands[26] = EQBandConfig(True, 8000.0, 1.8, 1.41, "peaking", 2)
        bands[29] = EQBandConfig(True, 14000.0, 3.5, 0.71, "highshelf", 2)

    ch = target_channel.lower()
    if ch == "left":
        bank.bands_left = bands
    elif ch == "right":
        bank.bands_right = bands
    elif ch == "mid":
        bank.bands_mid = bands
    elif ch == "side":
        bank.bands_side = bands
    else:
        bank.bands_stereo = bands
def list_own_jack_ports(bus_base_name: str) -> Tuple[List[str], List[str]]:
    """Elenca esclusivamente le porte JACK di questa sessione EQ."""
    graph = read_jack_graph()
    if graph is None:
        return [], []
    _, out_ports, in_ports, _ = graph
    in_prefix = f"{bus_base_name}_In:"
    out_prefix = f"{bus_base_name}_Out:"
    in_p = sorted([p for p in in_ports if p.startswith(in_prefix)], key=jack_port_sort_key)
    out_p = sorted([p for p in out_ports if p.startswith(out_prefix)], key=jack_port_sort_key)
    return in_p, out_p

def _read_runtime_routing_prefs() -> Tuple[str, str, str, bool, str, str]:
    music_pat = "strawberry|gst-launch|jackaudiosink"
    cap_prefix = "SonoBeam_Capture"
    mon_prefix = "system:playback"
    local_mon = True
    voice_bus = "SonoBeam_VoiceBus"
    clock_source = "audio"

    if os.path.exists(MAIN_CONFIG_PATH):
        try:
            with open(MAIN_CONFIG_PATH, "r", encoding="utf-8") as fp:
                brd = json.load(fp).get("broadcast", {})
            if isinstance(brd, dict):
                if brd.get("jack_source_pattern"):
                    cleaned = re.sub(
                        r"\b(?:SonoBeam_VoiceBus|SonoBeam_EQ_\w+)(?:_Out|_In)?\|?",
                        "",
                        str(brd["jack_source_pattern"]),
                    ).strip("|")
                    if cleaned:
                        music_pat = cleaned
                if brd.get("jack_client_name"):
                    cap_prefix = str(brd["jack_client_name"]).strip()
                if brd.get("jack_monitor_target"):
                    mon_prefix = str(brd["jack_monitor_target"]).strip()
                if "jack_local_monitor" in brd:
                    local_mon = bool(brd["jack_local_monitor"])
                if brd.get("clock_source"):
                    val_clk = str(brd["clock_source"]).strip().lower()
                    if val_clk in ("audio", "system"):
                        clock_source = val_clk
        except (OSError, ValueError, TypeError):
            pass

    if os.path.exists(VOICE_CONFIG_PATH):
        try:
            with open(VOICE_CONFIG_PATH, "r", encoding="utf-8") as fp:
                vraw = json.load(fp)
            if isinstance(vraw, dict):
                if vraw.get("jack_bus_name"):
                    voice_bus = str(vraw["jack_bus_name"]).strip()
                if "local_monitor" in vraw:
                    local_mon = bool(vraw["local_monitor"])
        except (OSError, ValueError, TypeError):
            pass

    return music_pat, cap_prefix, mon_prefix, local_mon, voice_bus, clock_source


def _wire_ports_pair(
    conn_bin: str,
    disc_bin: str,
    srcs: List[str],
    dsts: List[str],
    links: set[Tuple[str, str]],
    exclusive_mono: bool = True,
) -> int:
    if not srcs or not dsts:
        return 0
    count = 0
    if len(dsts) == 1 and len(srcs) >= 2:
        dst = dsts[0]
        primary = srcs[0]
        if exclusive_mono:
            for extra in srcs[1:]:
                if (extra, dst) in links:
                    HAL.disconnect_jack_ports(extra, dst)
        if (primary, dst) not in links:
            if HAL.connect_jack_ports(primary, dst):
                count += 1
        else:
            count += 1
        return count

    for idx, dst in enumerate(dsts):
        src = srcs[idx % len(srcs)]
        if (src, dst) not in links:
            if HAL.connect_jack_ports(src, dst):
                count += 1
        else:
            count += 1
    return count

def sync_eq_role_routing(cfg: EQMixerConfig, active: bool, uses_usb: bool = False) -> Tuple[int, int]:
    """
    Collega automaticamente SOLO il ramo del ruolo corrente (music | mic1 | mic2)
    e ripristina in sicurezza i collegamenti alla disattivazione/chiusura.
    """
    conn_bin = ""
    disc_bin = ""
    graph = read_jack_graph()
    if graph is None:
        return 0, 0


    _, out_ports, in_ports, links = graph
    role = normalize_eq_role(cfg.role)
    bus_base = cfg.bus_name.strip() or default_bus_name_for_role(role)
    eq_in, eq_out = list_own_jack_ports(bus_base)

    music_pat, cap_name, mon_name, local_mon, voice_bus, clk_src = _read_runtime_routing_prefs()
    cap_in = sorted([p for p in in_ports if p.startswith(f"{cap_name}:")], key=jack_port_sort_key)
    mon_in = resolve_hardware_playback_ports(in_ports, mon_name)
    vmix_in = sorted([p for p in in_ports if p.startswith(f"{voice_bus}_In:")], key=jack_port_sort_key)

    if role == "music":
        excluded = ("SonoBeam_EQ_", f"{voice_bus}_", f"{cap_name}:", "SonoBeam_Hub:", "SonoBeam_Clock:", "system:")
        src_ports, _ = resolve_music_source_ports(out_ports, music_pat, excluded)

        allow_hw_mon = bool(local_mon) and (clk_src != "system")
        downstream_in = vmix_in if vmix_in else cap_in
        downstream_mon = [] if vmix_in else (mon_in if allow_hw_mon else [])

    else:
        m_num = int(role[-1]) if role in ("mic1", "mic2", "mic3", "mic4") else 1
        if uses_usb:
            src_ports = []
        else:
            sys_caps = sorted([p for p in out_ports if p.startswith("system:capture")], key=jack_port_sort_key)
            if len(sys_caps) >= m_num:
                src_ports = [sys_caps[m_num - 1]]
            else:
                src_ports = [sys_caps[0]] if sys_caps else []
        if is_voice_lock_alive():
            mic_tag = f"Mic{m_num}"
            vmix_mic_in = sorted([p for p in in_ports if p.startswith(f"{voice_bus}_{mic_tag}_In:")], key=jack_port_sort_key)
            downstream_in = vmix_mic_in
        else:
            downstream_in = []
        downstream_mon = []

    if not active:
        for s in out_ports:
            for d in eq_in:
                if (s, d) in links:
                    HAL.disconnect_jack_ports(s, d)
        for s in eq_out:
            for d in in_ports:
                if (s, d) in links:
                    HAL.disconnect_jack_ports(s, d)
        if role == "music":
            if src_ports and downstream_in:
                _wire_ports_pair(conn_bin, disc_bin, src_ports, downstream_in, links)
            if src_ports and downstream_mon:
                _wire_ports_pair(conn_bin, disc_bin, src_ports, downstream_mon, links)
            elif mon_in and not vmix_in:
                for s in out_ports:
                    for d in mon_in:
                        if (s, d) in links:
                            HAL.disconnect_jack_ports(s, d)
        return 0, 0

    if not eq_out or (not uses_usb and not eq_in):
        return 0, 0

    for s in src_ports:
        for d in downstream_in + downstream_mon:
            if (s, d) in links:
                HAL.disconnect_jack_ports(s, d)

    # Scollega eventuali uscite EQ rimaste attaccate a destinazioni obsolete (es. cambio stato Bus Voce)
    allowed_dsts = set(downstream_in + downstream_mon)
    for s in eq_out:
        for d in in_ports:
            if d not in allowed_dsts and (s, d) in links:
                HAL.disconnect_jack_ports(s, d)

    is_music = (role == "music")
    in_l = 1 if uses_usb else _wire_ports_pair(conn_bin, disc_bin, src_ports, eq_in, links, exclusive_mono=is_music)
    out_l = _wire_ports_pair(conn_bin, disc_bin, eq_out, downstream_in, links, exclusive_mono=is_music)
    if downstream_mon:
        _wire_ports_pair(conn_bin, disc_bin, eq_out, downstream_mon, links, exclusive_mono=is_music)
    return in_l, out_l

class EQResponseGraphCanvas(tk.Canvas):
    """Grafico logaritmico della curva di risposta in frequenza H(z) a 32 bande."""

    def __init__(self, master, width: int = 1200, height: int = 135, **kwargs):
        super().__init__(
            master,
            width=width,
            height=height,
            bg="#14171c",
            highlightthickness=1,
            highlightbackground="#2c333d",
            **kwargs,
        )
        self.g_w = width
        self.g_h = height
        self.margin_l = 38
        self.margin_r = 16
        self.margin_t = 12
        self.margin_b = 20
        self.eval_freqs = self._build_log_freqs(180)

    @staticmethod
    def _build_log_freqs(n_pts: int) -> List[float]:
        f_min = math.log10(20.0)
        f_max = math.log10(20000.0)
        return [10.0 ** (f_min + (f_max - f_min) * i / max(1, n_pts - 1)) for i in range(n_pts)]

    def _freq_to_x(self, freq_hz: float) -> float:
        f_clamped = max(20.0, min(20000.0, float(freq_hz)))
        norm = (math.log10(f_clamped) - math.log10(20.0)) / (math.log10(20000.0) - math.log10(20.0))
        return self.margin_l + norm * (self.g_w - self.margin_l - self.margin_r)

    def _db_to_y(self, db_val: float) -> float:
        db_clamped = max(-24.0, min(24.0, float(db_val)))
        norm = (24.0 - db_clamped) / 48.0
        return self.margin_t + norm * (self.g_h - self.margin_t - self.margin_b)

    def redraw(
        self,
        primary_bands: List[EQBandConfig],
        secondary_bands: Optional[List[EQBandConfig]],
        selected_idx: int,
        sample_rate: float = 48000.0,
        preamp_db: float = 0.0,
        output_gain_db: float = 0.0,
        secondary_label: str = "R/S",
    ) -> None:
        self.delete("all")

        # Griglia verticale logaritmica (Hz)
        grid_freqs = [
            (20.0, "20"), (50.0, "50"), (100.0, "100"), (200.0, "200"),
            (500.0, "500"), (1000.0, "1k"), (2000.0, "2k"), (5000.0, "5k"),
            (10000.0, "10k"), (20000.0, "20k"),
        ]
        for gf, glbl in grid_freqs:
            gx = self._freq_to_x(gf)
            self.create_line(gx, self.margin_t, gx, self.g_h - self.margin_b, fill="#22272e")
            self.create_text(gx, self.g_h - 8, text=glbl, fill="#8b949e", font=("TkFixedFont", 7))

        # Griglia orizzontale (dB)
        for gdb in (-18.0, -12.0, -6.0, 0.0, 6.0, 12.0, 18.0):
            gy = self._db_to_y(gdb)
            is_zero = abs(gdb) < 0.01
            self.create_line(
                self.margin_l,
                gy,
                self.g_w - self.margin_r,
                gy,
                fill="#444c56" if is_zero else "#22272e",
                dash=() if is_zero else (2, 2),
            )
            self.create_text(20, gy, text=f"{gdb:+.0f}" if not is_zero else "0dB", fill="#8b949e", font=("TkFixedFont", 7))

        # Curva secondaria (Right o Side) se in modalità Dual-Mono o Mid/Side
        if secondary_bands is not None:
            sec_db = evaluate_chain_response_db(secondary_bands, self.eval_freqs, sample_rate, preamp_db, output_gain_db)
            pts_sec: List[float] = []
            for f_hz, val_db in zip(self.eval_freqs, sec_db):
                pts_sec.extend([self._freq_to_x(f_hz), self._db_to_y(val_db)])
            if len(pts_sec) >= 4:
                self.create_line(*pts_sec, fill="#ff9f43", width=1.5, smooth=True)

        # Curva singola banda selezionata (evidenziata)
        if 0 <= selected_idx < len(primary_bands):
            sel_b = primary_bands[selected_idx]
            single_db = evaluate_band_response_db(sel_b, self.eval_freqs, sample_rate)
            pts_single: List[float] = []
            for f_hz, val_db in zip(self.eval_freqs, single_db):
                pts_single.extend([self._freq_to_x(f_hz), self._db_to_y(val_db)])
            if len(pts_single) >= 4:
                self.create_line(*pts_single, fill="#388bfd", width=1.2, dash=(3, 2))

        # Curva primaria totale (Stereo / Left / Mid)
        pri_db = evaluate_chain_response_db(primary_bands, self.eval_freqs, sample_rate, preamp_db, output_gain_db)
        pts_pri: List[float] = []
        for f_hz, val_db in zip(self.eval_freqs, pri_db):
            pts_pri.extend([self._freq_to_x(f_hz), self._db_to_y(val_db)])
        if len(pts_pri) >= 4:
            self.create_line(*pts_pri, fill="#2ea043", width=2.2, smooth=True)

        # Pallini di controllo delle 32 bande
        for idx, b in enumerate(primary_bands):
            bx = self._freq_to_x(b.freq)
            by = self._db_to_y(b.gain_db if b.filter_type not in ("highpass", "lowpass", "notch") else 0.0)
            is_sel = (idx == selected_idx)
            r = 4.5 if is_sel else 2.5
            fill_c = "#ffffff" if is_sel else ("#2ea043" if b.enabled else "#555555")
            out_c = "#ff5555" if is_sel else "#14171c"
            self.create_oval(bx - r, by - r, bx + r, by + r, fill=fill_c, outline=out_c)
class SonoBeamEQApp:
    def __init__(self, root: tk.Tk, role: str = "music", auto_start: bool = True):
        self.root = root
        self.role = normalize_eq_role(role)
        role_names = {
            "music": "MUSICA",
            "mic1": "MIC 1",
            "mic2": "MIC 2",
            "mic3": "MIC 3",
            "mic4": "MIC 4",
            "jingle": "JINGLE",
        }
        self.role_label = role_names[self.role]
        self.cfg = load_eq_config(self.role)
        self.peer_procs: Dict[str, subprocess.Popen] = {}

        self.root.title(
            f"SonoBeam EQ [{self.role_label}] — Parametrico 32 Bande ({HAL.os_name} | {self.cfg.bus_name})"
        )

        self.root.geometry("1230x625")
        self.root.resizable(False, False)

        style = ttk.Style()
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass

        self.bus_active = False
        self.stop_event = threading.Event()
        self.worker_thread: Optional[threading.Thread] = None
        self.state_lock = threading.Lock()
        self.restart_requested = False
        self.active_proc: Optional[subprocess.Popen] = None
        self.status_msg = f"Avvio automatico bus {self.cfg.bus_name}..."

        self.active_chan_key = "stereo"  # "stereo" | "left" | "right" | "mid" | "side"
        self.selected_band_idx = 0
        self._suppress_ui_sync = False
        self._apply_timer_id: Optional[str] = None

        self.var_global_bypass = tk.BooleanVar(value=self.cfg.global_bypass)
        self.var_proc_mode = tk.StringVar(value=self.cfg.bank.process_mode)
        self.var_edit_chan = tk.StringVar(value="stereo")
        self.var_ms_solo = tk.StringVar(value="both")
        self.var_preamp = tk.StringVar(value=f"{self.cfg.bank.preamp_db:.1f}")
        self.var_out_gain = tk.StringVar(value=f"{self.cfg.bank.output_gain_db:.1f}")
        self.var_limiter = tk.BooleanVar(value=self.cfg.bank.limiter_enable)
        self.var_preset_sel = tk.StringVar(
            value="Voice Presence & De-Ess" if self.role in ("mic1", "mic2", "mic3", "mic4") else "Flat (0 dB)"
        )

        # Variabili Inspector Banda Selezionata
        self.var_b_en = tk.BooleanVar(value=True)
        self.var_b_freq = tk.StringVar(value="20.0")
        self.var_b_gain = tk.StringVar(value="0.0")
        self.var_b_q = tk.StringVar(value="0.71")
        self.var_b_type = tk.StringVar(value="lowshelf")
        self.var_b_slope = tk.StringVar(value="2")

        self.band_leds: List[Tuple[tk.Canvas, int]] = []
        self.band_freq_lbls: List[tk.Label] = []
        self.band_sliders: List[tk.Scale] = []
        self.band_gain_lbls: List[tk.Label] = []
        self.band_type_lbls: List[tk.Label] = []
        self.band_cols: List[tk.Frame] = []

        self._build_ui()
        self._load_bank_into_ui()
        self._poll_status()
        if auto_start:
            self.root.after(120, self._auto_activate_on_startup)

    def _current_bank(self) -> EQChannelBankConfig:
        return self.cfg.bank

    def _current_band_list(self) -> List[EQBandConfig]:
        bank = self._current_bank()
        c = self.active_chan_key
        if c == "left":
            return bank.bands_left
        if c == "right":
            return bank.bands_right
        if c == "mid":
            return bank.bands_mid
        if c == "side":
            return bank.bands_side
        return bank.bands_stereo

    def _build_ui(self):
        # 1. Header Superiore
        hdr = ttk.Frame(self.root)
        hdr.pack(fill="x", padx=10, pady=(6, 2))

        role_colors = {
            "music": "#0055aa",
            "mic1": "#8a2be2",
            "mic2": "#b03060",
            "mic3": "#0d9488",
            "mic4": "#c2410c",
            "jingle": "#007a78",
        }
        tk.Label(
            hdr,
            text=f"SonoBeam EQ — Sessione {self.role_label} ({self.cfg.bus_name})",
            font=("Arial", 11, "bold"),
            fg=role_colors[self.role],
        ).pack(side="left")

        btn_specs = [
            ("music", "+ Musica"),
            ("jingle", "+ Jingle"),
            ("mic1", "+ Mic 1"),
            ("mic2", "+ Mic 2"),
            ("mic3", "+ Mic 3"),
            ("mic4", "+ Mic 4"),
        ]
        for idx_b, (r_key, r_txt) in enumerate(btn_specs):
            if r_key == self.role:
                continue
            ttk.Button(
                hdr,
                text=r_txt,
                command=lambda r=r_key: self._launch_separate_session(r),
            ).pack(side="left", padx=(12 if idx_b == 0 else 4, 2))

        ttk.Button(
            hdr,
            text="Apri Tutti (Musica + Jingle + Mic 1..4)",
            command=self._launch_all_sessions,
        ).pack(side="left", padx=(6, 8))

        self.btn_master = tk.Button(
            hdr,
            text="ATTIVA BUS EQ",
            command=self.toggle_bus,
            bg="#007700",
            fg="#ffffff",
            font=("Arial", 9, "bold"),
            padx=12,
            pady=2,
        )
        self.btn_master.pack(side="right", padx=(6, 0))

        self.btn_bypass = tk.Button(
            hdr,
            text="BYPASS: ON" if self.cfg.global_bypass else "BYPASS: OFF",
            command=self._toggle_global_bypass,
            bg="#d29922" if self.cfg.global_bypass else "#333333",
            fg="#ffffff",
            font=("Arial", 8, "bold"),
            padx=10,
            pady=2,
        )
        self.btn_bypass.pack(side="right", padx=4)

        # 2. Barra Modalità Stereo / L-R / Mid-Side & Preset
        bar_mid = ttk.Frame(self.root)
        bar_mid.pack(fill="x", padx=10, pady=2)

        ttk.Label(bar_mid, text="Modo:").pack(side="left")
        cb_pm = ttk.Combobox(
            bar_mid,
            textvariable=self.var_proc_mode,
            values=["stereo", "dual_mono", "mid_side"],
            state="readonly",
            width=10,
        )
        cb_pm.pack(side="left", padx=(3, 8))
        cb_pm.bind("<<ComboboxSelected>>", lambda e: self._on_proc_mode_changed())

        ttk.Label(bar_mid, text="Canale:").pack(side="left")
        self.cb_chan = ttk.Combobox(
            bar_mid,
            textvariable=self.var_edit_chan,
            values=["stereo"],
            state="readonly",
            width=8,
        )
        self.cb_chan.pack(side="left", padx=(3, 6))
        self.cb_chan.bind("<<ComboboxSelected>>", lambda e: self._on_channel_switched())

        ttk.Button(bar_mid, text="Copia L/M -> R/S", command=self._copy_primary_to_secondary).pack(side="left", padx=(0, 8))

        ttk.Label(bar_mid, text="M/S Solo:").pack(side="left")
        self.cb_ms_solo = ttk.Combobox(
            bar_mid,
            textvariable=self.var_ms_solo,
            values=["both", "mid", "side"],
            state="disabled",
            width=6,
        )
        self.cb_ms_solo.pack(side="left", padx=(3, 10))
        self.cb_ms_solo.bind("<<ComboboxSelected>>", lambda e: self._schedule_live_restart())

        ttk.Label(bar_mid, text="Pre(dB):").pack(side="left")
        ent_pre = ttk.Entry(bar_mid, textvariable=self.var_preamp, width=5)
        ent_pre.pack(side="left", padx=(2, 6))
        ttk.Label(bar_mid, text="Out(dB):").pack(side="left")
        ent_out = ttk.Entry(bar_mid, textvariable=self.var_out_gain, width=5)
        ent_out.pack(side="left", padx=(2, 6))
        for ent_g in (ent_pre, ent_out):
            ent_g.bind("<Return>", lambda e: self._on_gain_trim_changed())
            ent_g.bind("<FocusOut>", lambda e: self._on_gain_trim_changed())

        ttk.Checkbutton(bar_mid, text="Limiter", variable=self.var_limiter, command=self._on_gain_trim_changed).pack(side="left", padx=(0, 8))

        cb_pre = ttk.Combobox(
            bar_mid,
            textvariable=self.var_preset_sel,
            values=[
                "Flat (0 dB)",
                "Broadcast Warmth",
                "Voice Presence & De-Ess",
                "Loudness / Night Radio",
                "Subsonic Cut 30Hz",
                "Air & Sheen",
            ],
            state="readonly",
            width=21,
        )
        cb_pre.pack(side="left", padx=(2, 4))
        ttk.Button(bar_mid, text="Applica", command=self._apply_selected_factory_preset).pack(side="left", padx=2)
        ttk.Button(bar_mid, text="Salva...", command=self._save_preset_file).pack(side="right", padx=2)
        ttk.Button(bar_mid, text="Carica...", command=self._load_preset_file).pack(side="right", padx=2)

        # 3. Grafico Risposta in Frequenza
        self.graph = EQResponseGraphCanvas(self.root, width=1205, height=130)
        self.graph.pack(padx=10, pady=3)
        # 4. Banco Centrale a 32 Slider Verticali Affiancati
        bank_frame = ttk.Frame(self.root)
        bank_frame.pack(fill="x", padx=10, pady=2)

        type_short_map = {
            "peaking": "PK",
            "lowshelf": "LS",
            "highshelf": "HS",
            "highpass": "HP",
            "lowpass": "LP",
            "notch": "NT",
        }
        self._type_short_map = type_short_map

        for idx in range(32):
            col = tk.Frame(bank_frame, bd=1, relief="groove", bg="#ececec")
            col.pack(side="left", fill="y", padx=0)
            self.band_cols.append(col)

            cv_led = tk.Canvas(col, width=32, height=14, bg="#ececec", highlightthickness=0)
            cv_led.pack(pady=(2, 0))
            oval = cv_led.create_oval(12, 3, 20, 11, fill="#00cc00", outline="#333333")
            cv_led.bind("<Button-1>", lambda e, i=idx: self._toggle_band_enabled(i))
            self.band_leds.append((cv_led, oval))

            f_hz = ISO_32_FREQS[idx]
            f_txt = f"{int(f_hz / 1000)}k" if f_hz >= 1000 and f_hz % 1000 == 0 else (f"{f_hz / 1000:.1f}k" if f_hz >= 1000 else f"{f_hz:g}")
            lbl_f = tk.Label(col, text=f_txt, font=("TkFixedFont", 7, "bold"), bg="#ececec", width=4)
            lbl_f.pack()
            lbl_f.bind("<Button-1>", lambda e, i=idx: self._select_band(i))
            self.band_freq_lbls.append(lbl_f)

            sc = tk.Scale(
                col,
                from_=18.0,
                to=-18.0,
                resolution=0.2,
                orient="vertical",
                length=220,
                width=11,
                sliderlength=14,
                showvalue=False,
                bg="#ececec",
                highlightthickness=0,
                command=lambda val, i=idx: self._on_slider_moved(i, val),
            )
            sc.set(0.0)
            sc.pack(pady=1)
            sc.bind("<Button-1>", lambda e, i=idx: self._select_band(i))
            sc.bind("<Double-Button-1>", lambda e, i=idx: self._reset_band_gain(i))
            sc.bind("<ButtonRelease-1>", lambda e: self._schedule_live_restart())
            self.band_sliders.append(sc)

            lbl_g = tk.Label(col, text="0.0", font=("TkFixedFont", 7), bg="#ececec", width=4)
            lbl_g.pack()
            lbl_g.bind("<Button-1>", lambda e, i=idx: self._select_band(i))
            self.band_gain_lbls.append(lbl_g)

            lbl_t = tk.Label(col, text="PK", font=("TkFixedFont", 7, "bold"), fg="#0055aa", bg="#ececec", width=4)
            lbl_t.pack(pady=(0, 2))
            lbl_t.bind("<Button-1>", lambda e, i=idx: self._select_band(i))
            self.band_type_lbls.append(lbl_t)

        # 5. Inspector Parametrico Banda Selezionata
        insp = ttk.LabelFrame(self.root, text="Inspector Parametrico — Banda Selezionata")
        insp.pack(fill="x", padx=10, pady=(2, 2))

        r_in = ttk.Frame(insp)
        r_in.pack(fill="x", padx=8, pady=4)

        self.lbl_sel_band = tk.Label(r_in, text="Banda #01", font=("Arial", 9, "bold"), fg="#0055aa", width=10)
        self.lbl_sel_band.pack(side="left")

        ttk.Checkbutton(r_in, text="Attiva", variable=self.var_b_en, command=self._on_inspector_changed).pack(side="left", padx=(4, 10))

        ttk.Label(r_in, text="Tipo:").pack(side="left")
        cb_bt = ttk.Combobox(
            r_in,
            textvariable=self.var_b_type,
            values=["peaking", "lowshelf", "highshelf", "highpass", "lowpass", "notch"],
            state="readonly",
            width=10,
        )
        cb_bt.pack(side="left", padx=(3, 10))
        cb_bt.bind("<<ComboboxSelected>>", lambda e: self._on_inspector_changed())

        ttk.Label(r_in, text="Freq (Hz):").pack(side="left")
        ent_bf = ttk.Entry(r_in, textvariable=self.var_b_freq, width=8)
        ent_bf.pack(side="left", padx=(3, 10))

        ttk.Label(r_in, text="Gain (dB):").pack(side="left")
        ent_bg = ttk.Entry(r_in, textvariable=self.var_b_gain, width=6)
        ent_bg.pack(side="left", padx=(3, 10))

        ttk.Label(r_in, text="Q:").pack(side="left")
        ent_bq = ttk.Entry(r_in, textvariable=self.var_b_q, width=6)
        ent_bq.pack(side="left", padx=(3, 10))

        ttk.Label(r_in, text="Slope (HP/LP):").pack(side="left")
        cb_bs = ttk.Combobox(r_in, textvariable=self.var_b_slope, values=["1", "2", "3", "4"], state="readonly", width=3)
        cb_bs.pack(side="left", padx=(3, 10))
        cb_bs.bind("<<ComboboxSelected>>", lambda e: self._on_inspector_changed())

        for ent_i in (ent_bf, ent_bg, ent_bq):
            ent_i.bind("<Return>", lambda e: self._on_inspector_changed())
            ent_i.bind("<FocusOut>", lambda e: self._on_inspector_changed())

        ttk.Button(r_in, text="Reset Banda", command=lambda: self._reset_band_gain(self.selected_band_idx)).pack(side="right", padx=3)
        ttk.Button(r_in, text="Applica Ora", command=self._on_inspector_changed).pack(side="right", padx=3)

        # 6. Barra Stato Inferiore
        self.lbl_status = tk.Label(
            self.root,
            text=self.status_msg,
            font=("Arial", 9, "bold"),
            fg="#333333",
            anchor="w",
        )
        self.lbl_status.pack(fill="x", padx=12, pady=(2, 6))
    def _load_bank_into_ui(self):
        self._suppress_ui_sync = True
        try:
            bank = self._current_bank()
            self.var_proc_mode.set(bank.process_mode)
            self.var_preamp.set(f"{bank.preamp_db:.1f}")
            self.var_out_gain.set(f"{bank.output_gain_db:.1f}")
            self.var_limiter.set(bank.limiter_enable)

            if bank.process_mode == "dual_mono":
                self.cb_chan.config(values=["left", "right"], state="readonly")
                if self.active_chan_key not in ("left", "right"):
                    self.active_chan_key = "left"
                self.cb_ms_solo.config(state="disabled")
            elif bank.process_mode == "mid_side":
                self.cb_chan.config(values=["mid", "side"], state="readonly")
                if self.active_chan_key not in ("mid", "side"):
                    self.active_chan_key = "mid"
                self.cb_ms_solo.config(state="readonly")
            else:
                self.cb_chan.config(values=["stereo"], state="disabled")
                self.active_chan_key = "stereo"
                self.cb_ms_solo.config(state="disabled")

            self.var_edit_chan.set(self.active_chan_key)
            bands = self._current_band_list()

            for idx, b in enumerate(bands):
                cv, oval = self.band_leds[idx]
                cv.itemconfig(oval, fill="#00cc00" if b.enabled else "#555555")
                f_txt = (
                    f"{int(b.freq / 1000)}k"
                    if b.freq >= 1000 and b.freq % 1000 == 0
                    else (f"{b.freq / 1000:.1f}k" if b.freq >= 1000 else f"{b.freq:g}")
                )
                self.band_freq_lbls[idx].config(text=f_txt)
                self.band_sliders[idx].set(b.gain_db)
                self.band_gain_lbls[idx].config(text=f"{b.gain_db:+.1f}" if abs(b.gain_db) >= 0.05 else "0.0")
                self.band_type_lbls[idx].config(text=self._type_short_map.get(b.filter_type, "PK"))

            self._highlight_selected_band()
            self._load_selected_band_to_inspector()
            self._redraw_graph()
        finally:
            self._suppress_ui_sync = False

    def _highlight_selected_band(self):
        for idx, col in enumerate(self.band_cols):
            bg = "#d8e6f3" if idx == self.selected_band_idx else "#ececec"
            col.config(bg=bg)
            self.band_leds[idx][0].config(bg=bg)
            self.band_freq_lbls[idx].config(bg=bg)
            self.band_sliders[idx].config(bg=bg)
            self.band_gain_lbls[idx].config(bg=bg)
            self.band_type_lbls[idx].config(bg=bg)

    def _load_selected_band_to_inspector(self):
        b = self._current_band_list()[self.selected_band_idx]
        self.lbl_sel_band.config(text=f"Banda #{self.selected_band_idx + 1:02d}")
        self.var_b_en.set(b.enabled)
        self.var_b_type.set(b.filter_type)
        self.var_b_freq.set(f"{b.freq:.1f}")
        self.var_b_gain.set(f"{b.gain_db:.1f}")
        self.var_b_q.set(f"{b.q:.2f}")
        self.var_b_slope.set(str(b.slope))

    def _redraw_graph(self):
        bank = self._current_bank()
        bands = self._current_band_list()
        sec_bands: Optional[List[EQBandConfig]] = None
        if bank.process_mode == "dual_mono":
            sec_bands = bank.bands_right if self.active_chan_key == "left" else bank.bands_left
        elif bank.process_mode == "mid_side":
            sec_bands = bank.bands_side if self.active_chan_key == "mid" else bank.bands_mid
        sr = float(get_jack_sample_rate() or self.cfg.sample_rate)
        self.graph.redraw(bands, sec_bands, self.selected_band_idx, sr, bank.preamp_db, bank.output_gain_db)

    def _select_band(self, idx: int):
        self.selected_band_idx = max(0, min(31, idx))
        self._suppress_ui_sync = True
        try:
            self._highlight_selected_band()
            self._load_selected_band_to_inspector()
            self._redraw_graph()
        finally:
            self._suppress_ui_sync = False

    def _on_slider_moved(self, idx: int, val_str: str):
        if self._suppress_ui_sync:
            return
        try:
            g_val = max(-18.0, min(18.0, float(val_str)))
        except ValueError:
            return
        bands = self._current_band_list()
        bands[idx].gain_db = g_val
        self.band_gain_lbls[idx].config(text=f"{g_val:+.1f}" if abs(g_val) >= 0.05 else "0.0")
        if idx == self.selected_band_idx:
            self.var_b_gain.set(f"{g_val:.1f}")
        self._redraw_graph()

    def _reset_band_gain(self, idx: int):
        bands = self._current_band_list()
        bands[idx].gain_db = 0.0
        self._load_bank_into_ui()
        self._schedule_live_restart()

    def _toggle_band_enabled(self, idx: int):
        bands = self._current_band_list()
        bands[idx].enabled = not bands[idx].enabled
        self._load_bank_into_ui()
        self._schedule_live_restart()

    def _on_inspector_changed(self):
        if self._suppress_ui_sync:
            return
        b = self._current_band_list()[self.selected_band_idx]
        b.enabled = bool(self.var_b_en.get())
        b.filter_type = self.var_b_type.get().strip().lower() or "peaking"
        try:
            b.freq = max(15.0, min(22000.0, float(self.var_b_freq.get().replace(",", "."))))
        except ValueError:
            pass
        try:
            b.gain_db = max(-24.0, min(24.0, float(self.var_b_gain.get().replace(",", "."))))
        except ValueError:
            pass
        try:
            b.q = max(0.10, min(20.0, float(self.var_b_q.get().replace(",", "."))))
        except ValueError:
            pass
        try:
            b.slope = max(1, min(4, int(self.var_b_slope.get())))
        except ValueError:
            pass
        self._load_bank_into_ui()
        self._schedule_live_restart()
    def _launch_separate_session(self, target_role: str, warn_if_open: bool = True):
        clean_role = normalize_eq_role(target_role)
        if clean_role == self.role:
            return
        for k in list(self.peer_procs.keys()):
            if self.peer_procs[k].poll() is not None:
                del self.peer_procs[k]
        existing = self.peer_procs.get(clean_role)
        if existing is not None and existing.poll() is None:
            if warn_if_open:
                messagebox.showinfo(
                    "Sessione Già Aperta",
                    f"La sessione separata {clean_role.upper()} è già attiva in un'altra finestra.",
                )
            return
        script_path = os.path.abspath(__file__)
        try:
            self.peer_procs[clean_role] = subprocess.Popen(
                [sys.executable, script_path, "--role", clean_role, "--child"]
            )
        except OSError as exc:
            messagebox.showerror("Errore Avvio Sessione", f"Impossibile aprire la sessione {clean_role}:\n{exc}")

    def _launch_all_sessions(self):
        if not self.bus_active:
            self.toggle_bus(silent=True)
        for r_key in ("music", "jingle", "mic1", "mic2", "mic3", "mic4"):
            if r_key != self.role:
                self._launch_separate_session(r_key, warn_if_open=False)

    def _auto_activate_on_startup(self):
        if self.bus_active:
            return
        if is_jack_running():
            self.toggle_bus(silent=True)
        else:
            with self.state_lock:
                self.status_msg = (
                    f"In attesa di server JACK per auto-attivare e collegare {self.cfg.bus_name}..."
                )
            self.root.after(1500, self._auto_activate_on_startup)

    def _on_proc_mode_changed(self):
        bank = self._current_bank()
        bank.process_mode = self.var_proc_mode.get().strip().lower()
        self._load_bank_into_ui()
        self._schedule_live_restart()

    def _on_channel_switched(self):
        self.active_chan_key = self.var_edit_chan.get().strip().lower()
        self._load_bank_into_ui()

    def _copy_primary_to_secondary(self):
        bank = self._current_bank()
        if bank.process_mode == "dual_mono":
            bank.bands_right = [EQBandConfig(**asdict(b)) for b in bank.bands_left]
        elif bank.process_mode == "mid_side":
            bank.bands_side = [EQBandConfig(**asdict(b)) for b in bank.bands_mid]
        self._load_bank_into_ui()
        self._schedule_live_restart()

    def _on_gain_trim_changed(self):
        bank = self._current_bank()
        try:
            bank.preamp_db = max(-18.0, min(18.0, float(self.var_preamp.get().replace(",", "."))))
        except ValueError:
            pass
        try:
            bank.output_gain_db = max(-18.0, min(18.0, float(self.var_out_gain.get().replace(",", "."))))
        except ValueError:
            pass
        bank.limiter_enable = bool(self.var_limiter.get())
        self._redraw_graph()
        self._schedule_live_restart()

    def _toggle_global_bypass(self):
        self.cfg.global_bypass = not self.cfg.global_bypass
        self.var_global_bypass.set(self.cfg.global_bypass)
        self.btn_bypass.configure(
            text="BYPASS: ON" if self.cfg.global_bypass else "BYPASS: OFF",
            bg="#d29922" if self.cfg.global_bypass else "#333333",
        )
        self._schedule_live_restart()

    def _apply_selected_factory_preset(self):
        apply_factory_eq_preset(self._current_bank(), self.var_preset_sel.get(), self.active_chan_key)
        self._load_bank_into_ui()
        self._schedule_live_restart()

    def _save_preset_file(self):
        os.makedirs(EQ_PRESETS_DIR, exist_ok=True)
        path = filedialog.asksaveasfilename(
            title=f"Salva Preset EQ [{self.role_label}]",
            initialdir=EQ_PRESETS_DIR,
            defaultextension=".json",
            initialfile=f"eq_{self.role}_preset.json",
            filetypes=[("JSON", "*.json"), ("Tutti i file", "*.*")],
        )
        if path:
            save_eq_config(self.cfg, path)

    def _load_preset_file(self):
        os.makedirs(EQ_PRESETS_DIR, exist_ok=True)
        path = filedialog.askopenfilename(
            title=f"Carica Preset EQ [{self.role_label}]",
            initialdir=EQ_PRESETS_DIR,
            filetypes=[("JSON", "*.json"), ("Tutti i file", "*.*")],
        )
        if path and os.path.exists(path):
            loaded = load_eq_config(self.role, path)
            loaded.role = self.role
            loaded.bus_name = self.cfg.bus_name
            self.cfg = loaded
            self.var_global_bypass.set(self.cfg.global_bypass)
            self.btn_bypass.configure(
                text="BYPASS: ON" if self.cfg.global_bypass else "BYPASS: OFF",
                bg="#d29922" if self.cfg.global_bypass else "#333333",
            )
            self._load_bank_into_ui()
            self._schedule_live_restart()

    def _schedule_live_restart(self):
        try:
            save_eq_config(self.cfg)
        except OSError:
            pass
        if not self.bus_active:
            return
        if push_eq_bank_to_hub(self.cfg):
            with self.state_lock:
                self.status_msg = (
                    f"EQ [{self.role_label}] attivo in C 64-bit sull'Hub (0.0 ms latenza, live)"
                )
            return
        if self._apply_timer_id is not None:
            try:
                self.root.after_cancel(self._apply_timer_id)
            except tk.TclError:
                pass
        self._apply_timer_id = self.root.after(220, self._trigger_worker_restart)

    def _trigger_worker_restart(self):
        self._apply_timer_id = None
        with self.state_lock:
            self.restart_requested = True

    def toggle_bus(self, silent: bool = False):
        if not self.bus_active:
            if not is_jack_running():
                if not silent:
                    messagebox.showerror(
                        "Server JACK Non Attivo",
                        "Avvia prima il server JACK per attivare e collegare l'equalizzatore.",
                    )
                return
            self.bus_active = True
            self.btn_master.configure(text="DISATTIVA BUS EQ", bg="#cc0000")
            if push_eq_bank_to_hub(self.cfg):
                broadcast_sonobeam_event(f"EQ_{self.role.upper()}_ON")
                with self.state_lock:
                    self.status_msg = (
                        f"EQ [{self.role_label}] attivo in C 64-bit sull'Hub (0.0 ms latenza, zero sottoprocessi)"
                    )
                return
            if self.worker_thread and self.worker_thread.is_alive():
                self.worker_thread.join(timeout=2.0)
            self.stop_event = threading.Event()
            self.worker_thread = threading.Thread(target=self._eq_loop, args=(self.stop_event,), daemon=True)
            self.worker_thread.start()
        else:
            prev_bypass = self.cfg.global_bypass
            self.cfg.global_bypass = True
            push_eq_bank_to_hub(self.cfg)
            self.cfg.global_bypass = prev_bypass
            self.stop_event.set()
            self.bus_active = False
            self.btn_master.configure(text="ATTIVA BUS EQ", bg="#007700")
            broadcast_sonobeam_event(f"EQ_{self.role.upper()}_OFF")
            with self.state_lock:
                self.status_msg = f"EQ [{self.role_label}] in bypass (0.0 ms)"

    def _stop_proc(self, proc: Optional[subprocess.Popen]):
        if proc is not None:
            bridge = getattr(proc, "_jack_bridge", None)
            if bridge is not None:
                bridge.close()
                setattr(proc, "_jack_bridge", None)
            if proc.poll() is None:
                try:
                    proc.terminate()
                    proc.wait(timeout=1.5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                except OSError:
                    pass


    def _eq_loop(self, stop_ev: threading.Event):
        proc: Optional[subprocess.Popen] = None
        uses_usb = False
        last_route = 0.0
        last_ffmpeg_err = ""
        last_voice_state: Optional[bool] = None
        mic_flag_path: Optional[str] = None

        if self.role in ("mic1", "mic2", "mic3", "mic4"):
            os.makedirs(BASE_CONFIG_DIR, exist_ok=True)
            mic_flag_path = os.path.join(BASE_CONFIG_DIR, f".eq-{self.role}-active")
            try:
                with open(mic_flag_path, "w", encoding="utf-8") as fp:
                    fp.write(str(os.getpid()))
            except OSError:
                pass

        eq_event_bus = SonoBeamEventBus(f"eq_{self.role}")
        broadcast_sonobeam_event(f"EQ_{self.role.upper()}_ON")
        try:
            while not stop_ev.is_set():

                with self.state_lock:
                    need_restart = self.restart_requested
                    self.restart_requested = False

                if need_restart and proc is not None:
                    self._stop_proc(proc)
                    proc = None
                    last_ffmpeg_err = ""
                    for _ in range(15):
                        if stop_ev.is_set():
                            break
                        in_chk, out_chk = list_own_jack_ports(self.cfg.bus_name)
                        if not in_chk and not out_chk:
                            break
                        time.sleep(0.05)

                if proc is not None and proc.poll() is not None:
                    if proc.stderr is not None:
                        try:
                            rem = os.read(proc.stderr.fileno(), 8192).decode("utf-8", errors="ignore").strip()
                            if rem:
                                last_ffmpeg_err = rem.splitlines()[-1][:90]
                        except (BlockingIOError, OSError):
                            pass
                    self._stop_proc(proc)
                    proc = None

                if proc is None:
                    jack_sr = get_jack_sample_rate()
                    if jack_sr is not None:
                        self.cfg.sample_rate = jack_sr
                    solo = self.var_ms_solo.get()
                    proc, msg, uses_usb = build_eq_bus_pipeline(
                        self.cfg.bank,
                        self.cfg.bus_name,
                        self.cfg.sample_rate,
                        self.cfg.global_bypass,
                        solo,
                        role=self.role,
                    )
                    with self.state_lock:
                        self.active_proc = proc
                        self.status_msg = f"ERRORE EQ: {last_ffmpeg_err} | {msg}" if last_ffmpeg_err else msg

                    if proc is None:
                        if self.role in ("mic1", "mic2", "mic3", "mic4"):

                            hotplug_wake = threading.Event()
                            threading.Thread(
                                target=HAL.watch_audio_device_events,
                                args=(stop_ev, hotplug_wake.set),
                                daemon=True,
                            ).start()
                            while not stop_ev.is_set() and not hotplug_wake.is_set():
                                with self.state_lock:
                                    if self.restart_requested:
                                        break
                                hotplug_wake.wait(timeout=1.5)
                        else:
                            time.sleep(0.5)
                        continue

                    last_ffmpeg_err = ""
                    in_l, out_l = 0, 0
                    for _ in range(15):
                        if stop_ev.is_set() or proc.poll() is not None:
                            break
                        in_l, out_l = sync_eq_role_routing(self.cfg, active=True, uses_usb=uses_usb)
                        if in_l > 0 or out_l > 0:
                            break
                        time.sleep(0.10)
                    last_route = time.monotonic()
                    with self.state_lock:
                        self.status_msg = (
                            f"{msg} | Collegato ({self.role_label}): {in_l} IN, {out_l} OUT"
                        )

                if proc is not None and proc.stderr is not None:
                    try:
                        rlist, _, _ = select.select([proc.stderr], [], [], 0.10)
                        if proc.stderr in rlist:
                            while True:
                                try:
                                    chunk = os.read(proc.stderr.fileno(), 8192)
                                    if not chunk:
                                        break
                                    txt = chunk.decode("utf-8", errors="ignore").strip()
                                    if txt:
                                        last_ffmpeg_err = txt.splitlines()[-1][:90]
                                except BlockingIOError:
                                    break
                                except OSError:
                                    break
                    except (OSError, ValueError):
                        time.sleep(0.10)
                else:
                    time.sleep(0.10)

                ev_list = eq_event_bus.drain_events()
                if ev_list:
                    in_l, out_l = sync_eq_role_routing(self.cfg, active=True, uses_usb=uses_usb)
                    with self.state_lock:
                        self.status_msg = (
                            f"{self.cfg.bus_name} riallineato ({self.role_label}): {in_l} IN, {out_l} OUT"
                        )
                elif self.role == "music":
                    from sonobeam_jack import get_native_jack_graph_epoch
                    cur_ep = get_native_jack_graph_epoch()
                    if cur_ep > 0 and cur_ep != getattr(self, "_last_eq_jack_epoch", -1):
                        self._last_eq_jack_epoch = cur_ep
                        music_pat, cap_name, mon_name, _, voice_bus, _ = _read_runtime_routing_prefs()
                        excl = ("SonoBeam_EQ_", f"{voice_bus}_", f"{cap_name}:", "SonoBeam_Hub:", "SonoBeam_Clock:", "system:")
                        attach_players_to_hub_only(music_pat, excl, mon_name)

        finally:
            eq_event_bus.close()

            if mic_flag_path and os.path.lexists(mic_flag_path):
                try:
                    os.remove(mic_flag_path)
                except OSError:
                    pass
            self._stop_proc(proc)
            sync_eq_role_routing(self.cfg, active=False, uses_usb=uses_usb)
            broadcast_sonobeam_event(f"EQ_{self.role.upper()}_OFF")
            with self.state_lock:
                self.active_proc = None
                self.status_msg = f"Bus {self.cfg.bus_name} disattivato — ripristinato percorso diretto {self.role_label}"

    def _poll_status(self):
        with self.state_lock:
            msg = self.status_msg
        self.lbl_status.configure(text=msg, fg="#007700" if self.bus_active else "#444444")
        self.root.after(80, self._poll_status)

    def on_close(self):
        if self.bus_active:
            prev_bypass = self.cfg.global_bypass
            self.cfg.global_bypass = True
            try:
                push_eq_bank_to_hub(self.cfg)
            except Exception:
                pass
            self.cfg.global_bypass = prev_bypass
            self.bus_active = False
            broadcast_sonobeam_event(f"EQ_{self.role.upper()}_OFF")
        was_running = bool(self.worker_thread and self.worker_thread.is_alive())
        self.stop_event.set()
        with self.state_lock:
            proc = self.active_proc
        self._stop_proc(proc)

        for p_role, p_proc in list(self.peer_procs.items()):
            if p_proc is not None and p_proc.poll() is None:
                try:
                    p_proc.terminate()
                    p_proc.wait(timeout=1.5)
                except subprocess.TimeoutExpired:
                    p_proc.kill()
                except OSError:
                    pass
        self.peer_procs.clear()
        if was_running and self.worker_thread is not None:
            self.worker_thread.join(timeout=2.0)
        from sonobeam_jack import close_native_jack_probe
        close_native_jack_probe()
        self.root.destroy()

def main():
    role = "music"
    open_all = False
    is_child = "--child" in sys.argv
    auto_start = "--no-autostart" not in sys.argv

    for idx, arg in enumerate(sys.argv[1:], start=1):
        if arg in ("--all", "--both"):
            open_all = True
        elif arg in ("--mic1", "--voice"):
            role = "mic1"
        elif arg == "--mic2":
            role = "mic2"
        elif arg == "--mic3":
            role = "mic3"
        elif arg == "--mic4":
            role = "mic4"
        elif arg == "--music":
            role = "music"
        elif arg in ("--jingle", "--jingles"):
            role = "jingle"
        elif arg.startswith("--role="):
            role = normalize_eq_role(arg.split("=", 1)[1])
        elif arg == "--role" and idx + 1 < len(sys.argv):
            role = normalize_eq_role(sys.argv[idx + 1])

    if open_all and not is_child:
        role = "music"

    root = tk.Tk()
    app = SonoBeamEQApp(root, role=role, auto_start=auto_start)
    if open_all and not is_child:
        root.after(180, app._launch_all_sessions)
    root.protocol("WM_DELETE_WINDOW", app.on_close)

    def _on_term_signal(_signum, _frame):
        try:
            root.after(0, app.on_close)
        except RuntimeError:
            pass

    signal.signal(signal.SIGTERM, _on_term_signal)
    signal.signal(signal.SIGINT, _on_term_signal)
    root.mainloop()


if __name__ == "__main__":
    main()


