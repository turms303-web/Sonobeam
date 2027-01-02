#!/usr/bin/env python3
"""
SonoBeam_gui.py - Audio Control Center & Broadcast Studio (Multi-OS)
Architettura modulare a schede con gerarchia codec
(Opus -> Vorbis -> AAC -> MP3 -> FLAC -> WAV), preset TX adattivi,
controllo DSP libsoxr/dither e gestione kernel audio(4) / pad(4).
"""


import json
import os
import re
import select
import signal
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from typing import Any

from sonobeam_common import (
    LIMITER_PRESETS_DIR,
    SonoBeamEventBus,
    atomic_write_json,
    attach_players_to_hub_only,
    broadcast_sonobeam_event,
    config_file_lock,
    is_pid_lock_alive,
)

from Sonobeam import (
    BACKUP_PATH,
    BASE_CONFIG_DIR,
    CONFIG_PATH,
    JACK_PID_PATH,
    PAD_ACTIVE_PATH,
    PAD_DISABLED_PATH,
    PLAYER_PROFILES,
    PRESETS_DIR,
    VOICE_LOCK_PATH,
    BroadcastConfig,
    BroadcastSender,
    ProtocolQualityConfig,
    ServerConfig,
    VuMeterState,
    adapt_codec_to_tier,
    build_ffmpeg_pipeline,
    build_silence_keepalive_pipeline,
    configure_netbsd_audio,
    detect_ffmpeg_encoders,
    effective_output_params,
    effective_quality_summary,
    extract_ffmpeg_error_line,
    fetch_server_listeners,
    get_active_voice_bus_name,
    get_jack_sample_rate,
    initialize_config_env,
    is_jack_running,
    is_pad_loopback_active,
    is_voice_lock_alive,
    load_full_config,
    parse_ebur128_stderr_line,
    read_jack_status,
    read_netbsd_audio_status,
    remove_if_exists,
    restore_config_from_backup,
    poll_strawberry_dbus,
    save_full_config,
    set_pad_loopback_state,
    stop_encoder_process,
    start_jack_server,
    stop_jack_server,
    sync_jack_routing,
)

from sonobeam_hal import HAL

DETTAGLI_TECNICI = {
    "codec-hierarchy": (
        "• Gerarchia Qualitativa Codec (Opus -> Vorbis -> AAC -> MP3 -> FLAC -> WAV):\n"
        "- 1. Opus (Priorità Massima): codec moderno a bassa latenza nativo a 48 kHz, superiore su ogni bitrate (da 48 a 256+ kbps).\n"
        "- 2. Ogg Vorbis: seconda scelta open-source, ideale per compatibilità Icecast e streaming trasparente VBR/CBR.\n"
        "- 3. AAC / HE-AAC: indicato per player mobili/Safari su contenitore ADTS.\n"
        "- 4. MP3 (LAME): usa Joint Stereo (Mid/Side) fino a 192 kbps per evitare artefatti e commuta su Stereo puro (L/R) a 320 kbps.\n"
        "- 5. FLAC & 6. WAV: flussi lossless compressi o PCM non compressi per rete locale."
    ),
    "dsp-resample": (
        "• Motore DSP & Resampler libsoxr (aresample):\n"
        "- Bypass Bit-Perfect (resample.disable = true): se il rate di /dev/audio coincide con il codec, ffmpeg invia i campioni senza filtri.\n"
        "- Precisione (16 - 28 bit): regola la profondità di calcolo del filtro polifase SoXR (20 bit standard, 28 bit VHQ Master).\n"
        "- Fase / Controllo Ringing: 'linear' (50%, simmetrico), 'intermediate' (25%), 'minimum' (0%, elimina completamente il pre-ringing sui transienti)."
    ),
    "dsp-dither": (
        "• Gestione Dither (dither_method):\n"
        "- none: nessun dither applicato (consigliato per codifica lossy Opus/Vorbis/AAC/MP3 e bit-stream puro).\n"
        "- rectangular / triangular (TPDF): linearizza l'errore di quantizzazione nella riduzione a 16-bit.\n"
        "- shibata / lipshitz: noise shaping psicoacustico ad alta frequenza per uscite PCM/FLAC."
    ),
    "kernel-clock": (
        "• Kernel Audio NetBSD (audioctl) & Famiglie Rate:\n"
        "- Famiglia 48.0 kHz (48000 / 96000 Hz): frequenza nativa di Opus e standard studio/broadcast.\n"
        "- Famiglia 44.1 kHz (22050 / 44100 Hz): frequenza nativa CD, ideale per MP3 e archivi 44.1k.\n"
        "- Quantum / Blocco Kernel (record.blk_ms): dimensione in millisecondi dei blocchi DMA del kernel audio(4) (es. 20 ms)."
    ),
       "pad-loopback": (
        "• Dispositivo Virtuale Loopback NetBSD (pad(4) / 10-pad-loopback.conf):\n"
        "- Permette di catturare l'audio riprodotto da player come Strawberry su NetBSD impostando /dev/pad0 come uscita nel player e sorgente in SonoBeam.\n"
        "- Attivo (.conf) / Disattivato (.disable): gestisce il profilo interno di SonoBeam in ~/.config/sonobeam/."
    ),
    "jack-32bit": (
        "• Catena Studio 32-bit Float (JACK Audio Server) & Ascolto Locale:\n"
        "- Cattura PCM nativo a 32-bit float (f32le) direttamente dal server JACK senza troncamento a 16 bit di pad(4), con elaborazione interna DSP a 64-bit IEEE 754.\n"
        "- Driver 'sun': usa la scheda audio NetBSD per l'ascolto locale simultaneo (system:playback_1/2) e lo streaming.\n"
        "- Driver 'dummy': regia digitale silenziosa senza occupare l'hardware audio.\n"
        "- Configurazione Strawberry: Impostazioni -> Backend -> Dispositivo di uscita -> JACK Audio Connection Kit."
    ),

    "preset-tx-96": (
        "• Preset 96 kbps TX (Bassa Banda — Opus / Vorbis Privilegiati):\n"
        "- Privilegia Opus 96 kbps VBR (48 kHz) con filtro SoXR anti-ringing a fase minima e dither disattivato.\n"
        "- Target EBU R128 consigliato: -18 / -16 LUFS (Max -1.5 dBTP) per evitare saturazione psicoacustica e pre-echo sui transienti.\n"
        "- Se cambi codec manualmente dopo aver attivato questo preset, il sistema adatta automaticamente i parametri a 96 kbps (con MP3 in Joint Stereo)."
    ),
    "preset-tx-128": (
        "• Preset 128 kbps TX (Standard Streaming — Opus Privilegiato):\n"
        "- Privilegia Opus 128 kbps VBR (48 kHz) per trasparenza elevata con banda contenuta.\n"
        "- Target EBU R128 consigliato: -16 / -15 LUFS (Max -1.0 dBTP — standard AES TD1008) per bilanciare volume e pulizia della scena stereo.\n"
        "- Adatta automaticamente Vorbis (Q4), AAC (128k LC) o MP3 (128k Joint Stereo) in caso di cambio codec."
    ),
    "preset-tx-192": (
        "• Preset 192 kbps TX (Alta Qualità Broadcast — Opus Privilegiato):\n"
        "- Privilegia Opus 192 kbps VBR (48 kHz) con precisione SoXR a 24 bit.\n"
        "- Target EBU R128 consigliato: -15 / -14 LUFS (Max -1.0 dBTP) per sfruttare la quasi-trasparenza del codec mantenendo piena dinamica.\n"
        "- Adatta automaticamente Vorbis (Q6), AAC (192k LC) o MP3 (192k Joint Stereo High Quality) al cambio codec."
    ),
    "preset-tx-320": (
        "• Preset 320 kbps TX (Master Studio — Trasparenza Massima):\n"
        "- Privilegia Opus 256 kbps VBR (tetto trasparente Opus) con precisione DSP a 28 bit VHQ.\n"
        "- Target EBU R128 consigliato: -14 / -13 LUFS o dinamica nativa (Max -1.0 dBTP) per preservare integralmente i picchi dei master ripuliti.\n"
        "- Se selezioni MP3, commuta automaticamente su 320 kbps CBR in modalità Stereo puro (L/R indipendenti)."
    ),
    "limiter-dynamic": (
        "• Limiter Dinamico Selettivo (Motore C Hub — 0.0 ms Latenza Aggiunta):\n"
        "- Routing Selettivo: consente di agganciare al limiter solo le sorgenti desiderate (es. Voce e/o Jingle), lasciando in bypass bit-transparent la Musica già normalizzata EBU R128.\n"
        "- Lookahead & Hold: anticipa i transienti (0.5 - 5.0 ms) e mantiene il guadagno durante i cicli gravi della voce (Hold 18 ms) per eliminare ogni distorsione armonica.\n"
        "- Output Ceiling & Soft-Clipper: garantisce il tetto massimo in uscita (es. -1.0 dBTP AES TD1008) proteggendo l'encoder da intersample peaks."
    ),

}

def _safe_int(val: Any, default: int, min_val: int | None = None, max_val: int | None = None) -> int:
    try:
        num = int(str(val).strip())
    except (ValueError, TypeError):
        num = default
    if min_val is not None:
        num = max(min_val, num)
    if max_val is not None:
        num = min(max_val, num)
    return num


def _safe_float(val: Any, default: float, min_val: float | None = None, max_val: float | None = None) -> float:
    try:
        num = float(str(val).replace(",", ".").strip())
    except (ValueError, TypeError):
        num = default
    if min_val is not None:
        num = max(min_val, num)
    if max_val is not None:
        num = min(max_val, num)
    return num

class VuMeterCanvas(tk.Canvas):
    """Barra VU meter orizzontale con livello RMS, saturazione e tacca di Peak Hold."""

    def __init__(self, master, label: str, width: int = 430, height: int = 20, **kwargs):
        super().__init__(
            master,
            width=width,
            height=height,
            bg="#14171c",
            highlightthickness=1,
            highlightbackground="#2c333d",
            **kwargs,
        )
        self.label = label
        self.bar_w = width
        self.bar_h = height
        self._last_drawn: tuple[float, float, bool] | None = None

        self._rect_low = self.create_rectangle(0, 2, 0, self.bar_h - 2, fill="#0284c7", outline="", state="hidden")
        self._rect_mid = self.create_rectangle(0, 2, 0, self.bar_h - 2, fill="#e2e8f0", outline="", state="hidden")
        self._rect_high = self.create_rectangle(0, 2, 0, self.bar_h - 2, fill="#991b1b", outline="", state="hidden")
        self._line_hold = self.create_line(0, 1, 0, self.bar_h - 1, fill="#38bdf8", width=2, state="hidden")
        self._txt_shadow = self.create_text(
            9,
            (self.bar_h // 2) + 1,
            text="",
            anchor="w",
            fill="#0d1117",
            font=("TkFixedFont", 8, "bold"),
        )
        self._txt_main = self.create_text(
            8,
            self.bar_h // 2,
            text="",
            anchor="w",
            fill="#f8fafc",
            font=("TkFixedFont", 8, "bold"),
        )
        self.draw(-96.0, -96.0, eco_mode=True)

    def draw(self, rms_db: float, peak_hold_db: float, eco_mode: bool = False):
        cur_pair = (round(rms_db, 1), round(peak_hold_db, 1), eco_mode)
        if cur_pair == self._last_drawn:
            return
        self._last_drawn = cur_pair

        norm = min(1.0, max(0.0, (rms_db + 60.0) / 60.0))
        fill_x = int(round(norm * self.bar_w))

        green_end = int(self.bar_w * 0.70)
        yellow_end = int(self.bar_w * 0.88)

        if fill_x > 0:
            g_w = min(fill_x, green_end)
            if g_w > 0:
                self.coords(self._rect_low, 0, 2, g_w, self.bar_h - 2)
                self.itemconfig(self._rect_low, state="normal")
            else:
                self.itemconfig(self._rect_low, state="hidden")

            if fill_x > green_end:
                y_w = min(fill_x, yellow_end)
                self.coords(self._rect_mid, green_end, 2, y_w, self.bar_h - 2)
                self.itemconfig(self._rect_mid, state="normal")
            else:
                self.itemconfig(self._rect_mid, state="hidden")

            if fill_x > yellow_end:
                self.coords(self._rect_high, yellow_end, 2, fill_x, self.bar_h - 2)
                self.itemconfig(self._rect_high, state="normal")
            else:
                self.itemconfig(self._rect_high, state="hidden")
        else:
            self.itemconfig(self._rect_low, state="hidden")
            self.itemconfig(self._rect_mid, state="hidden")
            self.itemconfig(self._rect_high, state="hidden")

        if peak_hold_db > -59.0:
            hold_norm = min(1.0, max(0.0, (peak_hold_db + 60.0) / 60.0))
            hold_x = int(round(hold_norm * (self.bar_w - 2)))
            self.coords(self._line_hold, hold_x, 1, hold_x, self.bar_h - 1)
            self.itemconfig(self._line_hold, state="normal")
        else:
            self.itemconfig(self._line_hold, state="hidden")

        if eco_mode:
            txt = f"{self.label}: PK {rms_db:5.1f} dBFS (Peak Meter C)"
        else:
            txt = f"{self.label}: M {rms_db:5.1f} LUFS | TPK {peak_hold_db:5.1f} dBTP"
        self.itemconfig(self._txt_shadow, text=txt)
        self.itemconfig(self._txt_main, text=txt)

class SonoBeamTkApp:
    def __init__(self, root: tk.Tk):
        initialize_config_env()
        self.available_encoders = detect_ffmpeg_encoders()

        self.root = root
        self.root.title(f"SonoBeam Fortezza — Audio Control Center ({HAL.os_name})")
        self.root.geometry("1280x660")
        self.root.resizable(True, False)

        style = ttk.Style()
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure("TNotebook.Tab", padding=[7, 3], font=("Arial", 9))

        self.streaming = False
        self.server_connected = False
        self.conn_stop_event = threading.Event()
        self.conn_worker_thread: threading.Thread | None = None
        self.stop_event = threading.Event()
        self.worker_thread = None

        self.state_lock = threading.Lock()
        self.vu = VuMeterState()
        self.status_text = "Pronto (Standby)"
        self.connected_flag = False
        self.conn_detail_text = "Disconnesso"
        self.pending_title: str | None = None
        self.active_sender: BroadcastSender | None = None
        self.active_enc_proc: subprocess.Popen | None = None
        self.live_auto_dbus: bool = True
        self.live_selected_player: str = "Strawberry"
        self.live_clock_source: str = "audio"
        self.var_jack_auto_src = tk.BooleanVar(value=True)
        self.var_selected_player = tk.StringVar(value="Strawberry")
        self.var_jack_src_pattern = tk.StringVar(value="strawberry|gst-launch|jackaudiosink")
        self.var_jack_local_mon = tk.BooleanVar(value=False)
        self.var_jack_mon_post_master = tk.BooleanVar(value=False)
        self.live_jack_mon_target: str = "system:playback"
        # Ingresso & Formato attivo (Gerarchia: Opus -> Vorbis -> AAC -> MP3 -> FLAC -> WAV)
        self.var_dev = tk.StringVar(value=HAL.default_device)
        self.var_codec = tk.StringVar(value="opus")
        self.var_rate = tk.StringVar(value="48000")
        self.var_channels = tk.StringVar(value="2")
        self.var_active_tier = tk.StringVar(value="custom")

        # 1. Opus opzioni dettagliate (Priorità Massima)
        self.var_opus_mode = tk.StringVar(value="vbr")
        self.var_opus_bitrate = tk.StringVar(value="128")
        self.var_opus_frame = tk.StringVar(value="20")
        self.var_opus_comp = tk.StringVar(value="10")
        self.var_opus_ch = tk.StringVar(value="2")

        # 2. Vorbis opzioni dettagliate
        self.var_vorbis_mode = tk.StringVar(value="vbr")
        self.var_vorbis_q = tk.StringVar(value="5.0")
        self.var_vorbis_bitrate = tk.StringVar(value="160")
        self.var_vorbis_ch = tk.StringVar(value="2")

        # 3. AAC opzioni dettagliate
        self.var_aac_profile = tk.StringVar(value="aac_lc")
        self.var_aac_bitrate = tk.StringVar(value="128")
        self.var_aac_rate_mode = tk.StringVar(value="cbr")
        self.var_aac_vbr_q = tk.StringVar(value="3")
        self.var_aac_stereo = tk.StringVar(value="stereo")

        # 4. MP3 opzioni dettagliate
        self.var_mp3_mode = tk.StringVar(value="cbr")
        self.var_mp3_bitrate = tk.StringVar(value="192")
        self.var_mp3_vbr_q = tk.StringVar(value="2")
        self.var_mp3_stereo = tk.StringVar(value="joint_stereo")
        self.var_mp3_enc_q = tk.StringVar(value="standard")

        # 5. FLAC opzioni dettagliate
        self.var_flac_level = tk.StringVar(value="5")
        self.var_flac_rate = tk.StringVar(value="48000")
        self.var_flac_ch = tk.StringVar(value="2")

        # 6. WAV opzioni dettagliate
        self.var_wav_fmt = tk.StringVar(value="pcm_s16le")
        self.var_wav_rate = tk.StringVar(value="48000")
        self.var_wav_ch = tk.StringVar(value="2")

        # DSP, Resampler libsoxr & Dither
        self.var_res_bypass = tk.BooleanVar(value=True)
        self.var_res_precision = tk.StringVar(value="20")
        self.var_res_phase = tk.StringVar(value="linear")
        self.var_res_cutoff = tk.StringVar(value="0.00")
        self.var_dither_method = tk.StringVar(value="none")

        # Kernel Audio & Loopback
        self.var_kernel_blk_ms = tk.StringVar(value="20")
        self.var_pad_active = tk.BooleanVar(value=is_pad_loopback_active())
        self.var_pad_dev = tk.StringVar(value=HAL.default_loopback)

        # Backend Cattura & JACK Audio Server (32-bit float + Ascolto Locale)
        self.jack_server_proc: subprocess.Popen | None = None
        self.jack_running_cached: bool = False
        self.jack_sample_rate_cached: int | None = None
        self._jack_probe_busy: bool = False
        self.listeners_text: str = "Standby"
        self._listeners_busy: bool = False
        self._last_listeners_poll: float = 0.0
        self.var_capture_backend = tk.StringVar(value="jack" if HAL.uses_system_jack_daemon() else "netbsd")
        self.var_clock_source = tk.StringVar(value="audio")
        self.var_jack_client = tk.StringVar(value="SonoBeam_Capture")
        self.var_jack_driver = tk.StringVar(value=HAL.jack_drivers[0])
        self.var_jack_device = tk.StringVar(value=HAL.default_device)
        self.var_jack_period = tk.StringVar(value="1024")
        self.var_jack_nperiods = tk.StringVar(value="2")
        self.var_jack_realtime = tk.BooleanVar(value=True)
        self.var_jack_mon_target = tk.StringVar(value="system:playback")

        # Server & Protocollo
        self.var_proto = tk.StringVar(value="icecast")
        self.var_host = tk.StringVar(value="127.0.0.1")
        self.var_port = tk.StringVar(value="8000")
        self.var_mount = tk.StringVar(value="/live.opus")
        self.var_user = tk.StringVar(value="source")
        self.var_pass = tk.StringVar(value="hackme")
        self.var_srv_name = tk.StringVar(value="SonoBeam Live Radio")
        self.var_srv_desc = tk.StringVar(value="SonoBeam Broadcast Stream")
        self.var_srv_genre = tk.StringVar(value="Live")
        self.var_srv_url = tk.StringVar(value="https://github.com")
        self.var_use_ssl = tk.BooleanVar(value=False)
        self.var_ssl_verify = tk.BooleanVar(value=True)

                # Limiter Dinamico Selettivo (Hub C 0.0 ms)
        self.var_lim_enable = tk.BooleanVar(value=True)
        self.var_lim_route_music = tk.BooleanVar(value=False)
        self.var_lim_route_jingle = tk.BooleanVar(value=False)
        self.var_lim_route_voice = tk.BooleanVar(value=True)
        self.var_lim_drive = tk.StringVar(value="0.0")
        self.var_lim_thresh = tk.StringVar(value="-1.5")
        self.var_lim_ceiling = tk.StringVar(value="-1.0")
        self.var_lim_lookahead = tk.StringVar(value="2.0")
        self.var_lim_hold = tk.StringVar(value="18")
        self.var_lim_release = tk.StringVar(value="65")
        self.var_lim_soft_clip = tk.BooleanVar(value=True)
        self.var_lim_preset_sel = tk.StringVar(value="Solo Voce Trasparente (Default)")

        # Metadati e Registrazione (Zero-PCM Bit-Transparent)
        self.var_title = tk.StringVar(value="Artista - Titolo Brano")
        self.var_auto_dbus = tk.BooleanVar(value=True)
        self.var_record = tk.BooleanVar(value=False)
        self.var_rec_path = tk.StringVar(value="broadcast_live.opus")
        self.var_eco_mode = tk.BooleanVar(value=True)
        self.codec_leds: dict[str, tuple[tk.Canvas, int]] = {}
        self.tx_preset_leds: dict[str, tuple[tk.Canvas, int]] = {}
        self.var_active_tx_preset_id = tk.StringVar(value="")
        self._suppress_manual_tier_reset = False
        self._ui_event_bus = SonoBeamEventBus("gui_ui")
        self._build_ui()
        self._bind_manual_codec_traces()
        self._load_saved_startup_config()
        self._refresh_leds_and_ui()
        self._poll_ui()

    def _set_tech_detail(self, key: str):
        if not hasattr(self, "txt_exp"):
            return
        self.txt_exp.config(state="normal")
        self.txt_exp.delete("1.0", tk.END)
        self.txt_exp.insert("1.0", DETTAGLI_TECNICI.get(key, "Seleziona un'opzione per visualizzare i dettagli tecnici."))
        self.txt_exp.config(state="disabled")

    def _make_led_check(self, parent, text: str, var: tk.BooleanVar, tech_key: str, cmd=None):
        row = ttk.Frame(parent)
        row.pack(anchor="w", padx=10, pady=2)
        cv = tk.Canvas(row, width=14, height=14, highlightthickness=0)
        cv.pack(side="left", padx=(0, 6))
        led = cv.create_oval(2, 2, 12, 12, fill="#555555", outline="#333333")

        def on_toggle():
            self._refresh_leds_and_ui()
            if tech_key:
                self._set_tech_detail(tech_key)
            if cmd:
                cmd()

        chk = ttk.Checkbutton(row, text=text, variable=var, command=on_toggle)
        chk.pack(side="left")
        return cv, led, chk

    def _build_ui(self):
        # Barra superiore
        hdr = ttk.Frame(self.root)

        hdr.pack(fill="x", padx=10, pady=(8, 2))

        tk.Label(
            hdr,
            text=f"SonoBeam Fortezza — Audio Control Center ({HAL.os_name})",
            font=("Arial", 11, "bold"),
        ).pack(side="left")

        self.btn_toggle = tk.Button(
            hdr,
            text="AVVIA STREAM",
            command=self.toggle_stream,
            bg="#007700",
            fg="#ffffff",
            font=("Arial", 9, "bold"),
            padx=14,
            pady=3,
        )
        self.btn_toggle.pack(side="right", padx=(8, 0))

        self.lbl_status = tk.Label(
            hdr,
            text="Stato: Pronto (Standby)",
            font=("Arial", 9, "bold"),
            fg="#444444",
        )
        self.lbl_status.pack(side="right", padx=10)

        self.notebook = ttk.Notebook(self.root)
        self.notebook.pack(fill="both", expand=True, padx=10, pady=6)

        # --- TAB 1: BROADCAST, METERING & SERVER ---
        tab_main = ttk.Frame(self.notebook)
        self.notebook.add(tab_main, text="Broadcast & Server")

        top_split = ttk.Frame(tab_main)
        top_split.pack(fill="x", padx=10, pady=5)

        vu_frame = ttk.LabelFrame(top_split, text="Misuratore EBU R128 (LUFS / True Peak) — Percorso Bit-Transparent")
        vu_frame.pack(side="left", fill="both", expand=True, padx=(0, 5))

        self.vu_left = VuMeterCanvas(vu_frame, "L", width=470, height=22)
        self.vu_left.pack(padx=8, pady=(8, 4))
        self.vu_right = VuMeterCanvas(vu_frame, "R", width=470, height=22)
        self.vu_right.pack(padx=8, pady=(0, 6))

        f_lufs = ttk.Frame(vu_frame)
        f_lufs.pack(fill="x", padx=8, pady=(2, 4))
        self.lbl_ebur128 = tk.Label(
            f_lufs,
            text="EBU R128 (ffmpeg): Disattivato — Modalità Eco / Low-CPU attiva",
            font=("Arial", 8, "bold"),
            fg="#0055aa",
        )
        self.lbl_ebur128.pack(side="left", anchor="w")

        f_ebu_box = ttk.LabelFrame(vu_frame, text="Modalità Misurazione (Peak Meter C vs Analizzatore EBU R128)")
        f_ebu_box.pack(fill="x", padx=8, pady=(2, 6))

        self.btn_ebu_toggle = tk.Button(
            f_ebu_box,
            text="ECO: PEAK METER C (Attiva EBU R128)",
            command=self._toggle_ebur128_test,
            bg="#0284c7",
            fg="#ffffff",
            activebackground="#0369a1",
            activeforeground="#ffffff",
            font=("Arial", 8, "bold"),
            padx=10,
            pady=3,
        )
        self.btn_ebu_toggle.pack(side="left", padx=(6, 8), pady=4)

        tk.Label(
            f_ebu_box,
            text="Azzurro = Eco (Peak dBFS C a 0% CPU). Arancione = Analisi EBU R128 LUFS/dBTP (ffmpeg).\nLa grafica commuta subito; per applicare al motore ffmpeg occorre riavviare lo stream.",
            font=("Arial", 7, "italic"),
            fg="#444444",
            justify="left",
        ).pack(side="left", padx=(0, 6), pady=2)

        meta_frame = ttk.LabelFrame(top_split, text="Metadati Live (D-Bus Strawberry & ICY) & Registrazione")
        meta_frame.pack(side="right", fill="both", expand=True, padx=(5, 0))

        f_t1 = ttk.Frame(meta_frame)
        f_t1.pack(fill="x", padx=8, pady=(8, 4))
        ttk.Label(f_t1, text="Titolo Brano:", width=13).pack(side="left")
        ent_title = ttk.Entry(f_t1, textvariable=self.var_title, width=34)
        ent_title.pack(side="left", padx=4)
        ent_title.bind("<Return>", lambda e: self.send_title_now())
        ttk.Button(f_t1, text="Invia Ora", command=self.send_title_now).pack(side="left", padx=4)

        self.cv_dbus, self.led_dbus, _ = self._make_led_check(
            meta_frame,
            "Sincronizza automaticamente titolo da Player Attivo (D-Bus MPRIS)",
            self.var_auto_dbus,
            "",
        )

        f_t3 = ttk.Frame(meta_frame)
        f_t3.pack(fill="x", padx=10, pady=(6, 6))
        self.cv_rec = tk.Canvas(f_t3, width=14, height=14, highlightthickness=0)
        self.cv_rec.pack(side="left", padx=(0, 6))
        self.led_rec = self.cv_rec.create_oval(2, 2, 12, 12, fill="#555555", outline="#333333")
        ttk.Checkbutton(f_t3, text="Registra copia locale:", variable=self.var_record, command=self._refresh_leds_and_ui).pack(side="left")
        ttk.Entry(f_t3, textvariable=self.var_rec_path, width=26).pack(side="left", padx=4)
        ttk.Button(f_t3, text="Sfoglia...", command=self._choose_rec_file).pack(side="left")

        srv_frame = ttk.LabelFrame(tab_main, text="Configurazione Server Icecast / Shoutcast & Device Kernel")
        srv_frame.pack(fill="x", padx=10, pady=5)

        r0 = ttk.Frame(srv_frame)
        r0.pack(fill="x", padx=8, pady=4)
        ttk.Label(r0, text="Protocollo:", width=11).pack(side="left")
        ttk.Combobox(r0, textvariable=self.var_proto, values=["icecast", "shoutcast"], state="readonly", width=11).pack(side="left", padx=(0, 10))
        ttk.Label(r0, text="Host:", width=6).pack(side="left")
        ttk.Entry(r0, textvariable=self.var_host, width=18).pack(side="left", padx=(0, 10))
        ttk.Label(r0, text="Porta:", width=6).pack(side="left")
        ttk.Entry(r0, textvariable=self.var_port, width=8).pack(side="left", padx=(0, 10))
        ttk.Label(r0, text="Mountpoint:", width=11).pack(side="left")
        ttk.Entry(r0, textvariable=self.var_mount, width=16).pack(side="left", padx=(0, 10))
        ttk.Label(r0, text="Device:", width=7).pack(side="left")
        ttk.Entry(r0, textvariable=self.var_dev, width=14).pack(side="left")

        r1 = ttk.Frame(srv_frame)
        r1.pack(fill="x", padx=8, pady=2)
        ttk.Label(r1, text="Utente:", width=11).pack(side="left")
        ttk.Entry(r1, textvariable=self.var_user, width=11).pack(side="left", padx=(0, 8))
        ttk.Label(r1, text="Password:", width=9).pack(side="left")
        ttk.Entry(r1, textvariable=self.var_pass, show="*", width=12).pack(side="left", padx=(0, 8))
        ttk.Label(r1, text="Nome Radio:", width=11).pack(side="left")
        ttk.Entry(r1, textvariable=self.var_srv_name, width=20).pack(side="left", padx=(0, 8))
        ttk.Label(r1, text="Genere:", width=7).pack(side="left")
        ttk.Entry(r1, textvariable=self.var_srv_genre, width=10).pack(side="left", padx=(0, 8))
        ttk.Label(r1, text="URL / OS:", width=8).pack(side="left")
        ttk.Entry(r1, textvariable=self.var_srv_url, width=18).pack(side="left")

        r2 = ttk.Frame(srv_frame)
        r2.pack(fill="x", padx=8, pady=(2, 4))
        ttk.Label(r2, text="Descrizione:", width=11).pack(side="left")
        ttk.Entry(r2, textvariable=self.var_srv_desc, width=64).pack(side="left", fill="x", expand=True, padx=(0, 10))
        ttk.Checkbutton(
            r2,
            text="SSL / TLS (HTTPS)",
            variable=self.var_use_ssl,
            command=self._on_ssl_toggled,
        ).pack(side="left", padx=(0, 8))
        self.chk_ssl_verify = ttk.Checkbutton(
            r2,
            text="Verifica Certificato",
            variable=self.var_ssl_verify,
        )
        self.chk_ssl_verify.pack(side="left")

        r3_conn = ttk.Frame(srv_frame)
        r3_conn.pack(fill="x", padx=8, pady=(2, 6))

        self.btn_connect_srv = tk.Button(
            r3_conn,
            text="CONNETTI",
            command=self.toggle_server_connection,
            bg="#0055aa",
            fg="#ffffff",
            font=("Arial", 8, "bold"),
            padx=12,
            pady=2,
        )
        self.btn_connect_srv.pack(side="left", padx=(0, 10))

        self.cv_conn_leds = tk.Canvas(r3_conn, width=68, height=18, highlightthickness=0)
        self.cv_conn_leds.pack(side="left", padx=(0, 6))
        self.led_conn_red = self.cv_conn_leds.create_oval(4, 3, 16, 15, fill="#ff3333", outline="#333333")
        self.led_conn_yellow = self.cv_conn_leds.create_oval(26, 3, 38, 15, fill="#444444", outline="#333333")
        self.led_conn_green = self.cv_conn_leds.create_oval(48, 3, 60, 15, fill="#444444", outline="#333333")

        tk.Label(
            r3_conn,
            text="Rosso: Disconnesso   |   Giallo: Connesso in attesa (Keep-Alive)   |   Verde: Connesso e ON AIR",
            font=("Arial", 8, "italic"),
            fg="#333333",
        ).pack(side="left", padx=(4, 10))

        self.lbl_conn_detail = tk.Label(
            r3_conn,
            text="[Disconnesso]",
            font=("Arial", 8, "bold"),
            fg="#cc0000",
        )
        self.lbl_conn_detail.pack(side="right")

        mon_tx_frame = ttk.LabelFrame(tab_main, text="Monitoraggio Server & Settaggio Trasmissione Attivo")
        mon_tx_frame.pack(fill="x", padx=10, pady=(4, 6))

        box_lst = tk.Frame(mon_tx_frame, bg="#14171c", bd=1, relief="sunken", padx=10, pady=4)
        box_lst.pack(fill="x", padx=8, pady=(6, 3))
        self.lbl_listeners = tk.Label(
            box_lst,
            text="Ascoltatori: Standby",
            font=("TkFixedFont", 9, "bold"),
            bg="#14171c",
            fg="#2ea043",
            anchor="w",
        )
        self.lbl_listeners.pack(fill="x")

        self.lbl_active_codec_summary = tk.Label(
            mon_tx_frame,
            text="Settaggio Trasmissione: Opus VBR 128 kbps frame=20ms comp=10 (2ch)",
            font=("Arial", 9, "bold"),
            fg="#0055aa",
            anchor="w",
        )
        self.lbl_active_codec_summary.pack(fill="x", padx=10, pady=(2, 6))

        # --- TAB 2: CODEC IMPILATI IN ORDINE GERARCHICO ---

        tab_codecs = ttk.Frame(self.notebook)
        self.notebook.add(tab_codecs, text="Codec (Ordine Gerarchico)")

        hdr_c = ttk.Frame(tab_codecs)
        hdr_c.pack(fill="x", padx=10, pady=4)
        tk.Label(
            hdr_c,
            text="Gerarchia: 1. Opus -> 2. Ogg Vorbis -> 3. AAC -> 4. MP3 -> 5. FLAC -> 6. WAV (tutti disponibili)",
            font=("Arial", 10, "bold"),
        ).pack(side="left")

        ttk.Label(hdr_c, text="Codec Attivo:").pack(side="right", padx=(8, 4))
        self.cmb_codec = ttk.Combobox(
            hdr_c,
            textvariable=self.var_codec,
            values=["opus", "vorbis", "aac", "mp3", "flac", "wav"],
            state="readonly",
            width=10,
        )
        self.cmb_codec.pack(side="right")
        self.cmb_codec.bind("<<ComboboxSelected>>", self._on_codec_changed)

        self.lbl_tier_badge = tk.Label(
            hdr_c,
            text="Profilo TX: Personalizzato",
            font=("Arial", 9, "italic"),
            fg="#0055aa",
        )
        self.lbl_tier_badge.pack(side="right", padx=12)

        self.codec_stack_box = ttk.Frame(tab_codecs)
        self.codec_stack_box.pack(fill="both", expand=True, padx=10, pady=2)

        def _add_codec_panel(title: str, key: str) -> ttk.Frame:
            lf = ttk.LabelFrame(self.codec_stack_box, text=title)
            lf.pack(fill="x", pady=2)
            row = ttk.Frame(lf)
            row.pack(fill="x", padx=8, pady=2)
            cv = tk.Canvas(row, width=14, height=14, highlightthickness=0)
            cv.pack(side="left", padx=(0, 6))
            led = cv.create_oval(2, 2, 12, 12, fill="#555555", outline="#333333")
            self.codec_leds[key] = (cv, led)
            ttk.Radiobutton(row, text="Attiva", variable=self.var_codec, value=key, command=self._on_codec_changed).pack(side="left", padx=(0, 10))
            ok_ff = self.available_encoders.get(key, False)
            tk.Label(row, text="[ffmpeg OK]" if ok_ff else "[non rilevato]", font=("Arial", 8), fg="#007700" if ok_ff else "#888888").pack(side="right")
            return row

        self._add_codec_panel = _add_codec_panel

        # 1. OPUS
        r1 = self._add_codec_panel("1. OPUS — Priorità Massima (Privilegiato < 128 kbps e >= 128 kbps, nativo 48 kHz)", "opus")
        ttk.Label(r1, text="Modo:").pack(side="left")
        ttk.Combobox(r1, textvariable=self.var_opus_mode, values=["vbr", "cbr", "constrained_vbr"], state="readonly", width=14).pack(side="left", padx=(3, 10))
        ttk.Label(r1, text="kbps:").pack(side="left")
        ttk.Combobox(r1, textvariable=self.var_opus_bitrate, values=["32", "48", "64", "96", "128", "160", "192", "256", "320"], state="readonly", width=5).pack(side="left", padx=(3, 10))
        ttk.Label(r1, text="Frame ms:").pack(side="left")
        ttk.Combobox(r1, textvariable=self.var_opus_frame, values=["2.5", "5", "10", "20", "40", "60"], state="readonly", width=5).pack(side="left", padx=(3, 10))
        ttk.Label(r1, text="Complessità:").pack(side="left")
        ttk.Combobox(r1, textvariable=self.var_opus_comp, values=["0", "2", "4", "6", "8", "10"], state="readonly", width=3).pack(side="left", padx=(3, 10))
        ttk.Label(r1, text="Ch:").pack(side="left")
        ttk.Combobox(r1, textvariable=self.var_opus_ch, values=["1", "2"], state="readonly", width=3).pack(side="left", padx=3)

        # 2. OGG VORBIS
        r2 = self._add_codec_panel("2. OGG VORBIS — Seconda Scelta Lossy (Alternativa < 128 kbps e Standard Open Broadcast)", "vorbis")
        ttk.Label(r2, text="Modo:").pack(side="left")
        ttk.Combobox(r2, textvariable=self.var_vorbis_mode, values=["vbr", "cbr", "abr"], state="readonly", width=6).pack(side="left", padx=(3, 10))
        ttk.Label(r2, text="Qualità Q:").pack(side="left")
        ttk.Combobox(r2, textvariable=self.var_vorbis_q, values=["0.0", "1.0", "2.0", "3.0", "4.0", "5.0", "6.0", "7.0", "8.0", "9.0", "10.0"], state="readonly", width=5).pack(side="left", padx=(3, 10))
        ttk.Label(r2, text="kbps:").pack(side="left")
        ttk.Combobox(r2, textvariable=self.var_vorbis_bitrate, values=["64", "96", "128", "160", "192", "256", "320"], state="readonly", width=5).pack(side="left", padx=(3, 10))
        ttk.Label(r2, text="Ch:").pack(side="left")
        ttk.Combobox(r2, textvariable=self.var_vorbis_ch, values=["1", "2"], state="readonly", width=3).pack(side="left", padx=3)

                # 3. AAC / HE-AAC
        has_fdk = self.available_encoders.get("fdk_aac", False)
        aac_title = (
            "3. AAC / HE-AAC (libfdk_aac) — Terza Scelta Lossy (Mobile / Safari / ADTS)"
            if has_fdk
            else "3. AAC-LC (ffmpeg nativo) — Terza Scelta Lossy (HE-AAC richiede libfdk_aac)"
        )
        aac_profiles = ["aac_lc", "he_aac", "he_aac_v2"] if has_fdk else ["aac_lc"]
        aac_modes = ["cbr", "vbr", "abr"] if has_fdk else ["cbr", "abr"]
        if not has_fdk:
            self.var_aac_profile.set("aac_lc")
            if self.var_aac_rate_mode.get() == "vbr":
                self.var_aac_rate_mode.set("cbr")

        r3 = self._add_codec_panel(aac_title, "aac")
        ttk.Label(r3, text="Profilo:").pack(side="left")
        ttk.Combobox(r3, textvariable=self.var_aac_profile, values=aac_profiles, state="readonly", width=9).pack(side="left", padx=(3, 10))
        ttk.Label(r3, text="Modo:").pack(side="left")
        ttk.Combobox(r3, textvariable=self.var_aac_rate_mode, values=aac_modes, state="readonly", width=5).pack(side="left", padx=(3, 10))
        ttk.Label(r3, text="kbps:").pack(side="left")
        ttk.Combobox(r3, textvariable=self.var_aac_bitrate, values=["48", "64", "96", "128", "160", "192", "256", "320"], state="readonly", width=5).pack(side="left", padx=(3, 10))
        ttk.Label(r3, text="VBR Q:").pack(side="left")
        self.cb_aac_vbr_q = ttk.Combobox(
            r3,
            textvariable=self.var_aac_vbr_q,
            values=["1", "2", "3", "4", "5"],
            state="readonly" if (has_fdk and self.var_aac_rate_mode.get() == "vbr") else "disabled",
            width=3,
        )
        self.cb_aac_vbr_q.pack(side="left", padx=(3, 10))
        ttk.Label(r3, text="Stereo:").pack(side="left")
        ttk.Combobox(r3, textvariable=self.var_aac_stereo, values=["stereo", "joint_stereo", "mono"], state="readonly", width=11).pack(side="left", padx=3)

        # 4. MP3
        r4 = self._add_codec_panel("4. MP3 (LAME) — Quarta Scelta Lossy (Joint Stereo <= 192 kbps, Stereo puro a 320 kbps)", "mp3")
        ttk.Label(r4, text="Modo:").pack(side="left")
        ttk.Combobox(r4, textvariable=self.var_mp3_mode, values=["cbr", "vbr", "abr"], state="readonly", width=5).pack(side="left", padx=(3, 10))
        ttk.Label(r4, text="kbps:").pack(side="left")
        ttk.Combobox(r4, textvariable=self.var_mp3_bitrate, values=["64", "96", "128", "160", "192", "224", "256", "320"], state="readonly", width=5).pack(side="left", padx=(3, 10))
        ttk.Label(r4, text="VBR Q:").pack(side="left")
        ttk.Combobox(r4, textvariable=self.var_mp3_vbr_q, values=["0", "1", "2", "3", "4", "5", "6", "7", "8", "9"], state="readonly", width=3).pack(side="left", padx=(3, 10))
        ttk.Label(r4, text="Stereo:").pack(side="left")
        ttk.Combobox(r4, textvariable=self.var_mp3_stereo, values=["joint_stereo", "stereo", "mono"], state="readonly", width=11).pack(side="left", padx=(3, 10))
        ttk.Label(r4, text="Qualità:").pack(side="left")
        ttk.Combobox(r4, textvariable=self.var_mp3_enc_q, values=["high", "standard", "fast"], state="readonly", width=8).pack(side="left", padx=3)

        # 5. FLAC
        r5 = self._add_codec_panel("5. FLAC — Quinto Livello (Lossless Compresso)", "flac")
        ttk.Label(r5, text="Livello (0-8):").pack(side="left")
        ttk.Combobox(r5, textvariable=self.var_flac_level, values=["0", "1", "2", "3", "4", "5", "6", "7", "8"], state="readonly", width=3).pack(side="left", padx=(3, 12))
        ttk.Label(r5, text="Rate:").pack(side="left")
        ttk.Combobox(r5, textvariable=self.var_flac_rate, values=["44100", "48000", "96000"], state="readonly", width=7).pack(side="left", padx=(3, 12))
        ttk.Label(r5, text="Ch:").pack(side="left")
        ttk.Combobox(r5, textvariable=self.var_flac_ch, values=["1", "2"], state="readonly", width=3).pack(side="left", padx=3)

        # 6. WAV
        r6 = self._add_codec_panel("6. WAV PCM — Sesto Livello (Audio Non Compresso)", "wav")
        ttk.Label(r6, text="Formato:").pack(side="left")
        ttk.Combobox(r6, textvariable=self.var_wav_fmt, values=["pcm_s16le", "pcm_s24le", "pcm_f32le"], state="readonly", width=10).pack(side="left", padx=(3, 12))
        ttk.Label(r6, text="Rate:").pack(side="left")
        ttk.Combobox(r6, textvariable=self.var_wav_rate, values=["44100", "48000", "96000"], state="readonly", width=7).pack(side="left", padx=(3, 12))
        ttk.Label(r6, text="Ch:").pack(side="left")
        ttk.Combobox(r6, textvariable=self.var_wav_ch, values=["1", "2"], state="readonly", width=3).pack(side="left", padx=3)

        # --- TAB 3: PRESET STREAMING (TX ADATTIVI) ---
        tab_tx = ttk.Frame(self.notebook)
        self.notebook.add(tab_tx, text="Preset Streaming (TX)")

        tk.Label(
            tab_tx,
            text="Profili TX calibrati: Opus privilegiato (>= 128k e < 128k), Vorbis secondo; adattamento automatico se cambi codec.",
            font=("Arial", 10, "bold"),
        ).pack(anchor="w", padx=10, pady=6)

        tx_cols = ttk.Frame(tab_tx)
        tx_cols.pack(fill="x", padx=10, pady=4)

        def _add_tx_preset_button(parent, preset_id: str, text: str, cmd):
            row = ttk.Frame(parent)
            row.pack(fill="x", padx=10, pady=4)
            cv = tk.Canvas(row, width=14, height=14, highlightthickness=0)
            cv.pack(side="left", padx=(0, 8))
            led = cv.create_oval(2, 2, 12, 12, fill="#555555", outline="#333333")
            self.tx_preset_leds[preset_id] = (cv, led)
            ttk.Button(row, text=text, command=cmd).pack(side="left", fill="x", expand=True)

        f_tx_opus = ttk.LabelFrame(tx_cols, text="Profili Primari — Opus (48.0 kHz Nativo)")
        f_tx_opus.pack(side="left", fill="both", expand=True, padx=(0, 5))

        _add_tx_preset_button(
            f_tx_opus,
            "tx_96_opus",
            "96 kbps TX — Opus VBR 96k (Bassa Banda / Anti-Ringing Minimum)",
            lambda: self._apply_tx_preset("tx_96_opus", "tx_96", "opus", "48000", 18, "minimum", "preset-tx-96", "96 kbps TX (Opus Primario)"),
        )
        _add_tx_preset_button(
            f_tx_opus,
            "tx_128_opus",
            "128 kbps TX — Opus VBR 128k (Standard Streaming Privilegiato)",
            lambda: self._apply_tx_preset("tx_128_opus", "tx_128", "opus", "48000", 20, "linear", "preset-tx-128", "128 kbps TX (Opus Primario)"),
        )
        _add_tx_preset_button(
            f_tx_opus,
            "tx_192_opus",
            "192 kbps TX — Opus VBR 192k (Alta Qualità Broadcast / 24-bit SoXR)",
            lambda: self._apply_tx_preset("tx_192_opus", "tx_192", "opus", "48000", 24, "linear", "preset-tx-192", "192 kbps TX (Opus Primario)"),
        )
        _add_tx_preset_button(
            f_tx_opus,
            "tx_320_opus",
            "320 kbps TX — Opus VBR 256k Master (28-bit VHQ / Trasparenza Totale)",
            lambda: self._apply_tx_preset("tx_320_opus", "tx_320", "opus", "48000", 28, "linear", "preset-tx-320", "320 kbps TX (Opus Master)"),
        )

        f_tx_alt = ttk.LabelFrame(tx_cols, text="Profili Alternativi — Ogg Vorbis & Retrocompatibilità")
        f_tx_alt.pack(side="right", fill="both", expand=True, padx=(5, 0))

        _add_tx_preset_button(
            f_tx_alt,
            "tx_96_vorbis",
            "96 kbps TX — Ogg Vorbis 96k (Alternativa < 128 kbps / 48 kHz)",
            lambda: self._apply_tx_preset("tx_96_vorbis", "tx_96", "vorbis", "48000", 18, "minimum", "preset-tx-96", "96 kbps TX (Vorbis Alternativo)"),
        )
        _add_tx_preset_button(
            f_tx_alt,
            "tx_128_vorbis",
            "128 kbps TX — Ogg Vorbis Q4.0 (Standard Open / 48 kHz)",
            lambda: self._apply_tx_preset("tx_128_vorbis", "tx_128", "vorbis", "48000", 20, "linear", "preset-tx-128", "128 kbps TX (Vorbis Q4.0)"),
        )
        _add_tx_preset_button(
            f_tx_alt,
            "tx_192_vorbis",
            "192 kbps TX — Ogg Vorbis Q6.0 (Broadcast Open / 48 kHz)",
            lambda: self._apply_tx_preset("tx_192_vorbis", "tx_192", "vorbis", "48000", 24, "linear", "preset-tx-192", "192 kbps TX (Vorbis Q6.0)"),
        )
        _add_tx_preset_button(
            f_tx_alt,
            "tx_320_vorbis",
            "320 kbps TX — Ogg Vorbis Q9.0 (Master Open / 48 kHz VHQ)",
            lambda: self._apply_tx_preset("tx_320_vorbis", "tx_320", "vorbis", "48000", 28, "linear", "preset-tx-320", "320 kbps TX (Vorbis Q9.0)"),
        )
        _add_tx_preset_button(
            f_tx_alt,
            "tx_128_mp3",
            "128 kbps TX — MP3 Joint Stereo 44.1 kHz (Compatibilità Standard)",
            lambda: self._apply_tx_preset("tx_128_mp3", "tx_128", "mp3", "44100", 20, "linear", "preset-tx-128", "128 kbps TX (MP3 Joint Stereo)"),
        )
        _add_tx_preset_button(
            f_tx_alt,
            "tx_192_mp3",
            "192 kbps TX — MP3 Joint Stereo 44.1 kHz (Compatibilità Legacy)",
            lambda: self._apply_tx_preset("tx_192_mp3", "tx_192", "mp3", "44100", 24, "linear", "preset-tx-192", "192 kbps TX (MP3 Joint Stereo)"),
        )


        _add_tx_preset_button(
            f_tx_alt,
            "tx_320_mp3",
            "320 kbps TX — MP3 Stereo Puro 44.1 kHz (L/R Indipendenti VHQ)",
            lambda: self._apply_tx_preset("tx_320_mp3", "tx_320", "mp3", "44100", 28, "linear", "preset-tx-320", "320 kbps TX (MP3 Stereo Puro)"),
        )

        self.lbl_tx_status = tk.Label(
            tab_tx,
            text="Seleziona un profilo TX: se poi cambi codec nella scheda Codec, i parametri verranno adattati automaticamente.",
            font=("Arial", 9, "italic"),
            fg="#007700",
        )
        self.lbl_tx_status.pack(anchor="w", padx=12, pady=8)

        # --- TAB 4: DSP, RESAMPLER (SOXR) & DITHER ---
        tab_dsp = ttk.Frame(self.notebook)
        self.notebook.add(tab_dsp, text="DSP, Resampler & Dither")

        tk.Label(
            tab_dsp,
            text="Controllo del motore DSP ffmpeg/libsoxr, fase/ringing e dithering",
            font=("Arial", 10, "bold"),
        ).pack(anchor="w", padx=10, pady=6)


        f_bypass = ttk.LabelFrame(tab_dsp, text="Percorso Segnale & Bit-Perfect")
        f_bypass.pack(fill="x", padx=10, pady=4)

        self.cv_res_bypass, self.led_res_bypass, _ = self._make_led_check(
            f_bypass,
            "Bypass Resampler (resample.disable = true — bit-perfect diretto quando il sample rate coincide)",
            self.var_res_bypass,
            "dsp-resample",
        )


        f_soxr = ttk.LabelFrame(tab_dsp, text="Parametri Filtro Polifase SoXR (Controllo Ringing & Fase)")
        f_soxr.pack(fill="x", padx=10, pady=4)

        r_s1 = ttk.Frame(f_soxr)
        r_s1.pack(fill="x", padx=10, pady=4)
        ttk.Label(r_s1, text="Precisione Filtro SoXR (16-bit fast -> 28-bit VHQ):", width=48).pack(side="left")
        self.cb_res_prec = ttk.Combobox(r_s1, textvariable=self.var_res_precision, values=["16", "18", "20", "24", "28"], state="readonly", width=8)
        self.cb_res_prec.pack(side="left", padx=5)
        self.cb_res_prec.bind("<<ComboboxSelected>>", lambda e: self._set_tech_detail("dsp-resample"))

        r_s2 = ttk.Frame(f_soxr)
        r_s2.pack(fill="x", padx=10, pady=4)
        ttk.Label(r_s2, text="Risposta di Fase / Anti-Ringing (linear / intermediate / minimum):", width=48).pack(side="left")
        self.cb_res_phase = ttk.Combobox(r_s2, textvariable=self.var_res_phase, values=["linear", "intermediate", "minimum"], state="readonly", width=14)
        self.cb_res_phase.pack(side="left", padx=5)
        self.cb_res_phase.bind("<<ComboboxSelected>>", lambda e: self._set_tech_detail("dsp-resample"))

        r_s3 = ttk.Frame(f_soxr)
        r_s3.pack(fill="x", padx=10, pady=4)
        ttk.Label(r_s3, text="Cutoff Roll-off (0.00 = automatico, oppure 0.80 - 0.99):", width=48).pack(side="left")
        self.ent_res_cut = ttk.Entry(r_s3, textvariable=self.var_res_cutoff, width=10)
        self.ent_res_cut.pack(side="left", padx=5)
        self.ent_res_cut.bind("<FocusIn>", lambda e: self._set_tech_detail("dsp-resample"))

        f_dith = ttk.LabelFrame(tab_dsp, text="Gestione Dither in Uscita (dither_method)")
        f_dith.pack(fill="x", padx=10, pady=4)
        r_d1 = ttk.Frame(f_dith)
        r_d1.pack(fill="x", padx=10, pady=5)
        ttk.Label(r_d1, text="Algoritmo Dithering (attivo solo su FLAC / WAV lossless):", width=48).pack(side="left")
        self.cb_dith = ttk.Combobox(r_d1, textvariable=self.var_dither_method, values=["none", "rectangular", "triangular", "shibata", "lipshitz"], state="readonly", width=16)
        self.cb_dith.pack(side="left", padx=5)
        self.cb_dith.bind("<<ComboboxSelected>>", lambda e: self._set_tech_detail("dsp-dither"))

        # --- TAB 4B: LIMITER & DINAMICA SELETTIVA (HUB C 0.0 MS) ---
        tab_lim = ttk.Frame(self.notebook)
        self.notebook.add(tab_lim, text="Limiter & Dinamica")

        hdr_lim = ttk.Frame(tab_lim)
        hdr_lim.pack(fill="x", padx=10, pady=(6, 2))
        tk.Label(
            hdr_lim,
            text="Limiter Lookahead Regolabile con Routing Selettivo (0.0 ms Latenza Aggiunta — Motore C Hub)",
            font=("Arial", 10, "bold"),
        ).pack(side="left")

        ttk.Button(hdr_lim, text="Carica Preset...", command=self._load_limiter_preset_file).pack(side="right", padx=2)
        ttk.Button(hdr_lim, text="Salva Preset...", command=self._save_limiter_preset_file).pack(side="right", padx=2)
        ttk.Button(hdr_lim, text="Applica", command=self._apply_selected_limiter_preset).pack(side="right", padx=(4, 6))
        cb_lim_pre = ttk.Combobox(
            hdr_lim,
            textvariable=self.var_lim_preset_sel,
            values=[
                "Solo Voce Trasparente (Default)",
                "Parlato Radio & Jingle (Punch)",
                "Master Protection Broadcast (AES -1.0 dBTP)",
                "Bypass Totale (Bit-Transparent)",
            ],
            state="readonly",
            width=36,
        )
        cb_lim_pre.pack(side="right", padx=2)

        f_lim_route = ttk.LabelFrame(tab_lim, text="Attivazione & Matrice di Aggancio Sorgenti (Scegli cosa limitare)")
        f_lim_route.pack(fill="x", padx=10, pady=4)

        r_lr1 = ttk.Frame(f_lim_route)
        r_lr1.pack(fill="x", padx=10, pady=5)

        self.cv_lim_en = tk.Canvas(r_lr1, width=14, height=14, highlightthickness=0)
        self.cv_lim_en.pack(side="left", padx=(0, 6))
        self.led_lim_en = self.cv_lim_en.create_oval(2, 2, 12, 12, fill="#00FF00", outline="#333333")
        ttk.Checkbutton(
            r_lr1,
            text="Abilita Limiter Dinamico",
            variable=self.var_lim_enable,
            command=self._on_limiter_param_changed,
        ).pack(side="left", padx=(0, 22))

        tk.Label(r_lr1, text="Sorgenti agganciate:", font=("Arial", 9, "bold"), fg="#1e293b").pack(side="left", padx=(0, 10))

        self.cv_lim_mus = tk.Canvas(r_lr1, width=12, height=12, highlightthickness=0)
        self.cv_lim_mus.pack(side="left", padx=(0, 4))
        self.led_lim_mus = self.cv_lim_mus.create_oval(1, 1, 11, 11, fill="#555555", outline="#333333")
        ttk.Checkbutton(
            r_lr1,
            text="Musica",
            variable=self.var_lim_route_music,
            command=self._on_limiter_param_changed,
        ).pack(side="left", padx=(0, 14))

        self.cv_lim_jng = tk.Canvas(r_lr1, width=12, height=12, highlightthickness=0)
        self.cv_lim_jng.pack(side="left", padx=(0, 4))
        self.led_lim_jng = self.cv_lim_jng.create_oval(1, 1, 11, 11, fill="#555555", outline="#333333")
        ttk.Checkbutton(
            r_lr1,
            text="Jingle (12 Pad)",
            variable=self.var_lim_route_jingle,
            command=self._on_limiter_param_changed,
        ).pack(side="left", padx=(0, 14))

        self.cv_lim_voc = tk.Canvas(r_lr1, width=12, height=12, highlightthickness=0)
        self.cv_lim_voc.pack(side="left", padx=(0, 4))
        self.led_lim_voc = self.cv_lim_voc.create_oval(1, 1, 11, 11, fill="#00FF00", outline="#333333")
        ttk.Checkbutton(
            r_lr1,
            text="Voce (Mic 1–4)",
            variable=self.var_lim_route_voice,
            command=self._on_limiter_param_changed,
        ).pack(side="left", padx=(0, 10))

        tk.Label(
            f_lim_route,
            text="Nota: Le sorgenti NON selezionate passano in bypass bit-transparent senza subire compressione né ritardo lookahead.",
            font=("Arial", 8, "italic"),
            fg="#475569",
        ).pack(anchor="w", padx=12, pady=(0, 5))

        f_lim_dsp = ttk.LabelFrame(tab_lim, text="Parametri Dinamici & Invilluppo Lookahead (Aggiornamento Live 0.0 ms)")
        f_lim_dsp.pack(fill="x", padx=10, pady=4)

        r_ld1 = ttk.Frame(f_lim_dsp)
        r_ld1.pack(fill="x", padx=10, pady=5)

        ttk.Label(r_ld1, text="Input Drive (dB):").pack(side="left")
        cb_ldrv = ttk.Combobox(
            r_ld1,
            textvariable=self.var_lim_drive,
            values=["-6.0", "-3.0", "-1.5", "0.0", "1.0", "2.0", "2.5", "3.0", "4.5", "6.0", "9.0", "12.0"],
            width=6,
        )
        cb_ldrv.pack(side="left", padx=(4, 14))

        ttk.Label(r_ld1, text="Threshold / Soglia (dBFS):").pack(side="left")
        cb_lth = ttk.Combobox(
            r_ld1,
            textvariable=self.var_lim_thresh,
            values=["-18.0", "-15.0", "-12.0", "-9.0", "-6.0", "-4.0", "-3.0", "-2.0", "-1.5", "-1.0", "-0.5", "0.0"],
            width=6,
        )
        cb_lth.pack(side="left", padx=(4, 14))

        ttk.Label(r_ld1, text="Output Ceiling (dBFS):").pack(side="left")
        cb_lceil = ttk.Combobox(
            r_ld1,
            textvariable=self.var_lim_ceiling,
            values=["-6.0", "-3.0", "-2.0", "-1.5", "-1.0", "-0.5", "-0.3", "-0.1"],
            width=6,
        )
        cb_lceil.pack(side="left", padx=(4, 14))

        ttk.Checkbutton(
            r_ld1,
            text="Soft-Clipper Finale Anti-ISP",
            variable=self.var_lim_soft_clip,
            command=self._on_limiter_param_changed,
        ).pack(side="left", padx=4)

        r_ld2 = ttk.Frame(f_lim_dsp)
        r_ld2.pack(fill="x", padx=10, pady=(2, 6))

        ttk.Label(r_ld2, text="Lookahead (ms):").pack(side="left")
        cb_lla = ttk.Combobox(
            r_ld2,
            textvariable=self.var_lim_lookahead,
            values=["0.5", "1.0", "1.5", "2.0", "2.5", "3.0", "4.0", "5.0"],
            width=6,
        )
        cb_lla.pack(side="left", padx=(4, 18))

        ttk.Label(r_ld2, text="Hold Time (ms):").pack(side="left")
        cb_lhd = ttk.Combobox(
            r_ld2,
            textvariable=self.var_lim_hold,
            values=["0", "5", "10", "15", "18", "20", "25", "35", "50"],
            width=6,
        )
        cb_lhd.pack(side="left", padx=(4, 18))

        ttk.Label(r_ld2, text="Release (ms):").pack(side="left")
        cb_lrel = ttk.Combobox(
            r_ld2,
            textvariable=self.var_lim_release,
            values=["15", "25", "40", "55", "65", "80", "100", "150", "250", "400"],
            width=6,
        )
        cb_lrel.pack(side="left", padx=(4, 18))

        for cb_l in (cb_ldrv, cb_lth, cb_lceil, cb_lla, cb_lhd, cb_lrel):
            cb_l.bind("<<ComboboxSelected>>", lambda e: self._on_limiter_param_changed())
            cb_l.bind("<Return>", lambda e: self._on_limiter_param_changed())
            cb_l.bind("<FocusOut>", lambda e: self._on_limiter_param_changed())

        f_lim_gr = ttk.LabelFrame(tab_lim, text="Telemetria Gain Reduction (GR) in Tempo Reale — Motore C Hub")
        f_lim_gr.pack(fill="x", padx=10, pady=4)

        self.cv_lim_gr = tk.Canvas(
            f_lim_gr, width=900, height=22, bg="#14171c", highlightthickness=1, highlightbackground="#2c333d"
        )
        self.cv_lim_gr.pack(fill="x", padx=10, pady=(6, 4))
        self.lbl_lim_gr_info = tk.Label(
            f_lim_gr,
            text="Gain Reduction: 0.0 dB (Nessuna riduzione attiva — segnale entro la soglia)",
            font=("Arial", 8, "bold"),
            fg="#0284c7",
            anchor="w",
        )
        self.lbl_lim_gr_info.pack(fill="x", padx=10, pady=(0, 6))

        # --- TAB 4C: ALBERO GERARCHICO CATENA AUDIO & DIPENDENZE ---
        tab_tree = ttk.Frame(self.notebook)
        self.notebook.add(tab_tree, text="Catena Audio (Albero)")

        hdr_tr = ttk.Frame(tab_tree)
        hdr_tr.pack(fill="x", padx=10, pady=(6, 4))
        tk.Label(
            hdr_tr,
            text="Albero Espandibile della Catena Audio (Clicca su ▸ per aprire i rami | LED Rosso = Attivo)",
            font=("Arial", 10, "bold"),
        ).pack(side="left")

        ttk.Button(hdr_tr, text="Comprimi Tutto", command=lambda: self._set_tree_expand_all(False)).pack(side="right", padx=2)
        ttk.Button(hdr_tr, text="Espandi Tutto", command=lambda: self._set_tree_expand_all(True)).pack(side="right", padx=2)
        ttk.Button(hdr_tr, text="Aggiorna Ora", command=self._refresh_audio_chain_tree).pack(side="right", padx=(2, 8))

        self._img_led_red = self._make_tree_led_icon("#dc2626", "#7f1d1d")
        self._img_led_off = self._make_tree_led_icon("#64748b", "#334155")

        tree_box = ttk.Frame(tab_tree)
        tree_box.pack(fill="both", expand=True, padx=10, pady=(2, 6))

        self.chain_tree = ttk.Treeview(
            tree_box,
            columns=("state", "flow"),
            show="tree headings",
            selectmode="browse",
            height=14,
        )
        self.chain_tree.heading("#0", text="Stadio / Funzione (Albero Dipendenze)", anchor="w")
        self.chain_tree.heading("state", text="Stato Live", anchor="center")
        self.chain_tree.heading("flow", text="Sorgenti, Elaborazione & Destinazione", anchor="w")

        self.chain_tree.column("#0", width=360, minwidth=260, stretch=False)
        self.chain_tree.column("state", width=130, minwidth=100, anchor="center", stretch=False)
        self.chain_tree.column("flow", width=630, minwidth=320, stretch=True)

        self.chain_tree.tag_configure("active", foreground="#b91c1c", font=("Arial", 9, "bold"))
        self.chain_tree.tag_configure("inactive", foreground="#334155", font=("Arial", 9))

        vsb_tr = ttk.Scrollbar(tree_box, orient="vertical", command=self.chain_tree.yview)
        self.chain_tree.configure(yscrollcommand=vsb_tr.set)
        self.chain_tree.pack(side="left", fill="both", expand=True)
        vsb_tr.pack(side="right", fill="y")

        self.chain_tree.bind("<<TreeviewSelect>>", self._on_chain_tree_select)

        # --- TAB 5: CLOCK & DISPOSITIVO AUDIO / LOOPBACK ---

        tab_kern = ttk.Frame(self.notebook)
        tab5_title = (
            "Kernel Clock & Loopback (pad)" if HAL.supports_pad_loopback else "Clock & Dispositivo Audio"
        )
        self.notebook.add(tab_kern, text=tab5_title)

        tk.Label(
            tab_kern,
            text=f"Configurazione frequenza di campionamento e sorgente audio ({HAL.os_name})",
            font=("Arial", 10, "bold"),
        ).pack(anchor="w", padx=10, pady=6)

        f_clk = ttk.LabelFrame(tab_kern, text=f"Frequenza & Canali di Cattura ({HAL.default_device})")
        f_clk.pack(fill="x", padx=10, pady=4)

        r_k1 = ttk.Frame(f_clk)
        r_k1.pack(fill="x", padx=10, pady=4)
        ttk.Label(r_k1, text=f"Sample Rate ({HAL.default_device}):", width=34).pack(side="left")
        self.cb_kernel_rate = ttk.Combobox(r_k1, textvariable=self.var_rate, values=["22050", "44100", "48000", "96000"], state="readonly", width=10)
        self.cb_kernel_rate.pack(side="left", padx=5)
        self.cb_kernel_rate.bind("<<ComboboxSelected>>", self._on_kernel_rate_changed)

        ttk.Label(r_k1, text="Canali:", width=8).pack(side="left", padx=(15, 0))
        cb_ch = ttk.Combobox(r_k1, textvariable=self.var_channels, values=["1", "2"], state="readonly", width=5)
        cb_ch.pack(side="left", padx=5)
        cb_ch.bind("<<ComboboxSelected>>", self._on_kernel_channels_changed)

        r_clk_src = ttk.Frame(f_clk)
        r_clk_src.pack(fill="x", padx=10, pady=4)
        ttk.Label(r_clk_src, text="Sorgente Clock Master:", width=34).pack(side="left")
        ttk.Radiobutton(
            r_clk_src,
            text="Scheda Audio (Quarzo Hardware)",
            variable=self.var_clock_source,
            value="audio",
            command=self._on_clock_source_changed,
        ).pack(side="left", padx=(5, 14))
        ttk.Radiobutton(
            r_clk_src,
            text="Sistema (Timer Kernel / Software)",
            variable=self.var_clock_source,
            value="system",
            command=self._on_clock_source_changed,
        ).pack(side="left", padx=(0, 10))
        self.lbl_clock_status = tk.Label(r_clk_src, text="", font=("Arial", 8, "italic"), fg="#0055aa")
        self.lbl_clock_status.pack(side="left", padx=8)

        if HAL.supports_kernel_config:
            r_k2 = ttk.Frame(f_clk)
            r_k2.pack(fill="x", padx=10, pady=4)
            ttk.Label(r_k2, text="Blocco Buffer Kernel / Quantum (record.blk_ms):", width=34).pack(side="left")
            ent_blk = ttk.Entry(r_k2, textvariable=self.var_kernel_blk_ms, width=10)
            ent_blk.pack(side="left", padx=5)
            ent_blk.bind("<FocusIn>", lambda e: self._set_tech_detail("kernel-clock"))
            ttk.Button(r_k2, text="Applica Subito al Kernel (audioctl)", command=self._apply_kernel_now).pack(side="left", padx=12)

        if HAL.supports_pad_loopback:
            f_pad = ttk.LabelFrame(tab_kern, text="Dispositivo Virtuale Loopback NetBSD — pad(4) (10-pad-loopback.conf / .disable)")
            f_pad.pack(fill="x", padx=10, pady=6)

            self.cv_pad, self.led_pad, _ = self._make_led_check(
                f_pad,
                "Abilita profilo Loopback Virtuale pad(4) (10-pad-loopback.conf)",
                self.var_pad_active,
                "pad-loopback",
                cmd=lambda: self._toggle_pad_loopback(self.var_pad_active.get()),
            )

            r_p1 = ttk.Frame(f_pad)
            r_p1.pack(fill="x", padx=10, pady=4)
            ttk.Label(r_p1, text="Device Loopback (es. /dev/pad0):", width=30).pack(side="left")
            ttk.Entry(r_p1, textvariable=self.var_pad_dev, width=16).pack(side="left", padx=5)
            ttk.Button(r_p1, text="Usa come Sorgente Cattura", command=self._use_pad_as_capture).pack(side="left", padx=8)

            self.lbl_pad_path = tk.Label(f_pad, text="", font=("Arial", 9, "italic"))
            self.lbl_pad_path.pack(anchor="w", padx=10, pady=(2, 6))

        # --- TAB 6: JACK AUDIO SERVER (32-BIT FLOAT) & ASCOLTO LOCALE ---
        tab_jack = ttk.Frame(self.notebook)
        self.notebook.add(tab_jack, text="JACK & Ascolto Locale")

        tk.Label(
            tab_jack,
            text="Catena Studio 32-bit Float (f32le) -> DSP 64-bit e Routing Ascolto Locale (Strawberry / Casse / Cuffie)",
            font=("Arial", 10, "bold"),
        ).pack(anchor="w", padx=10, pady=6)

        f_jb = ttk.LabelFrame(tab_jack, text="Selezione Backend di Cattura Audio")
        f_jb.pack(fill="x", padx=10, pady=4)

        r_jb1 = ttk.Frame(f_jb)
        r_jb1.pack(fill="x", padx=10, pady=4)
        if not HAL.uses_system_jack_daemon():
            self.cv_backend_native = tk.Canvas(r_jb1, width=14, height=14, highlightthickness=0)
            self.cv_backend_native.pack(side="left", padx=(0, 6))
            self.led_backend_native = self.cv_backend_native.create_oval(2, 2, 12, 12, fill="#555555", outline="#333333")

            ttk.Radiobutton(
                r_jb1,
                text=HAL.backend_label,
                variable=self.var_capture_backend,
                value="netbsd",
                command=lambda: [self._refresh_leds_and_ui(), self._set_tech_detail("kernel-clock")],
            ).pack(side="left", padx=(0, 16))

        self.cv_backend_jack = tk.Canvas(r_jb1, width=14, height=14, highlightthickness=0)
        self.cv_backend_jack.pack(side="left", padx=(0, 6))
        self.led_backend_jack = self.cv_backend_jack.create_oval(2, 2, 12, 12, fill="#555555", outline="#333333")

        jack_radio_label = (
            "PipeWire / JACK Nativo [32-bit Float f32le — SonoBeam_Hub]"
            if HAL.uses_system_jack_daemon()
            else "JACK Audio Server [32-bit Float f32le]"
        )

        ttk.Radiobutton(
            r_jb1,
            text=jack_radio_label,
            variable=self.var_capture_backend,
            value="jack",
            command=lambda: [self._refresh_leds_and_ui(), self._set_tech_detail("jack-32bit")],
        ).pack(side="left", padx=(0, 12))

        from sonobeam_jack import get_c_helper_error, is_native_libjack_available
        c_nat_ok = is_native_libjack_available()
        c_err = get_c_helper_error()
        if c_nat_ok:
            badge_txt = "[Motore C Hub & libjack 32-bit OK]"
        elif c_err:
            badge_txt = "[ERRORE Compilazione C — Richiesto cc/gcc]"
        else:
            badge_txt = "[libjack non rilevato]"

        lbl_c_badge = tk.Label(
            r_jb1,
            text=badge_txt,
            font=("Arial", 8, "bold"),
            fg="#007700" if c_nat_ok else "#cc0000",
            cursor="hand2" if c_err else "",
        )
        lbl_c_badge.pack(side="right")
        if c_err:
            lbl_c_badge.bind("<Button-1>", lambda _e, msg=c_err: messagebox.showwarning("Errore Compilazione Motore C", msg))

        if not HAL.uses_system_jack_daemon():
            f_js = ttk.LabelFrame(tab_jack, text=f"Controllo Demone Server JACK (jackd su {HAL.os_name})")
            f_js.pack(fill="x", padx=10, pady=4)

            r_js1 = ttk.Frame(f_js)
            r_js1.pack(fill="x", padx=10, pady=4)
            self.cv_jack_srv = tk.Canvas(r_js1, width=14, height=14, highlightthickness=0)
            self.cv_jack_srv.pack(side="left", padx=(0, 6))
            self.led_jack_srv = self.cv_jack_srv.create_oval(2, 2, 12, 12, fill="#555555", outline="#333333")

            ttk.Label(r_js1, text="Driver:").pack(side="left")
            ttk.Combobox(r_js1, textvariable=self.var_jack_driver, values=HAL.jack_drivers, state="readonly", width=8).pack(side="left", padx=(4, 12))
            ttk.Label(r_js1, text=f"Device ({HAL.jack_drivers[0]}):").pack(side="left")
            ttk.Entry(r_js1, textvariable=self.var_jack_device, width=13).pack(side="left", padx=(4, 12))
            ttk.Label(r_js1, text="Period:").pack(side="left")
            ttk.Combobox(r_js1, textvariable=self.var_jack_period, values=["256", "512", "1024", "2048", "4096"], state="readonly", width=6).pack(side="left", padx=(4, 12))
            ttk.Label(r_js1, text="Nperiods:").pack(side="left")
            ttk.Combobox(r_js1, textvariable=self.var_jack_nperiods, values=["2", "3", "4"], state="readonly", width=4).pack(side="left", padx=(4, 12))
            ttk.Label(r_js1, text="Client:").pack(side="left")
            ttk.Entry(r_js1, textvariable=self.var_jack_client, width=18).pack(side="left", padx=4)

            r_js2 = ttk.Frame(f_js)
            r_js2.pack(fill="x", padx=10, pady=(2, 6))
            ttk.Checkbutton(
                r_js2,
                text="Real-Time (-R)",
                variable=self.var_jack_realtime,
                command=lambda: self._set_tech_detail("jack-32bit"),
            ).pack(side="left", padx=(0, 8))
            ttk.Button(r_js2, text="Avvia Server JACK", command=self._start_jack_ui).pack(side="left", padx=(0, 6))
            ttk.Button(r_js2, text="Ferma Server JACK", command=self._stop_jack_ui).pack(side="left", padx=6)
            ttk.Button(r_js2, text="Ispeziona Porte (jack_lsp -c)", command=self._inspect_jack_live).pack(side="left", padx=6)
            self.lbl_jack_state = tk.Label(r_js2, text="Stato jackd: verifica...", font=("Arial", 9, "italic"), fg="#444444")
            self.lbl_jack_state.pack(side="left", padx=12)
        else:
            f_pw = ttk.LabelFrame(tab_jack, text="Grafo Nativo PipeWire / Patchbay SonoBeam_Hub (pw-link)")
            f_pw.pack(fill="x", padx=10, pady=4)

            r_pw1 = ttk.Frame(f_pw)
            r_pw1.pack(fill="x", padx=10, pady=6)
            self.cv_jack_srv = tk.Canvas(r_pw1, width=14, height=14, highlightthickness=0)
            self.cv_jack_srv.pack(side="left", padx=(0, 6))
            self.led_jack_srv = self.cv_jack_srv.create_oval(2, 2, 12, 12, fill="#00FF00", outline="#333333")
            ttk.Button(r_pw1, text="Ispeziona Porte PipeWire (pw-link -iol)", command=self._inspect_jack_live).pack(side="left", padx=(0, 10))
            self.lbl_jack_state = tk.Label(
                r_pw1,
                text="Server PipeWire nativo attivo (usa backend 'PipeWire / PulseAudio Nativo' per cattura senza errori)",
                font=("Arial", 9, "italic"),
                fg="#007700",
            )
            self.lbl_jack_state.pack(side="left")

        f_jr = ttk.LabelFrame(tab_jack, text="Router Audio: Cattura Broadcast 32-bit & Ascolto Locale Simultaneo")
        f_jr.pack(fill="x", padx=10, pady=4)

        self.cv_jack_src, self.led_jack_src, _ = self._make_led_check(
            f_jr,
            "Auto-connetti Sorgente (Player Selezionato) -> SonoBeam_Capture (32-bit float)",
            self.var_jack_auto_src,
            "jack-32bit",
        )
        r_jr1 = ttk.Frame(f_jr)
        r_jr1.pack(fill="x", padx=28, pady=(0, 4))
        ttk.Label(r_jr1, text="Player in Uso:", width=14).pack(side="left")
        self.cb_player_sel = ttk.Combobox(
            r_jr1,
            textvariable=self.var_selected_player,
            values=list(PLAYER_PROFILES.keys()),
            state="readonly",
            width=22,
        )
        self.cb_player_sel.pack(side="left", padx=(0, 12))
        self.cb_player_sel.bind("<<ComboboxSelected>>", self._on_player_selected)
        ttk.Label(r_jr1, text="Filtro Regex Porte:", width=18).pack(side="left")
        ttk.Entry(r_jr1, textvariable=self.var_jack_src_pattern, width=28).pack(side="left", padx=4)

        self.cv_jack_mon, self.led_jack_mon, self.chk_jack_local_mon = self._make_led_check(
            f_jr,
            "Ascolto Locale Simultaneo: instrada Sorgente -> Uscita Hardware (Casse / Cuffie)",
            self.var_jack_local_mon,
            "jack-32bit",
            cmd=self._sync_jack_monitor_to_disk,
        )

        r_jr2 = ttk.Frame(f_jr)
        r_jr2.pack(fill="x", padx=28, pady=(0, 6))
        ttk.Label(r_jr2, text="Prefisso Porte Ascolto Locale:", width=26).pack(side="left")
        self.ent_jack_mon_target = ttk.Entry(r_jr2, textvariable=self.var_jack_mon_target, width=26)
        self.ent_jack_mon_target.pack(side="left", padx=(4, 12))
        self.btn_jack_post_master = tk.Button(
            r_jr2,
            text="Ascolto Master",
            command=self._toggle_jack_post_master,
            bg="#334155",
            fg="#ffffff",
            font=("Arial", 8, "bold"),
            padx=10,
            pady=2,
        )
        self.btn_jack_post_master.pack(side="left", padx=(0, 10))
        ttk.Button(r_jr2, text="Applica Connessioni JACK Ora", command=self._apply_jack_routing_now).pack(side="left")

        f_jmods = ttk.LabelFrame(tab_jack, text="Moduli Studio Esterni (Patchbay SonoBeam_Hub — 0.0 ms)")
        f_jmods.pack(fill="x", padx=10, pady=(4, 6))

        r_jr_tools = ttk.Frame(f_jmods)
        r_jr_tools.pack(fill="x", padx=10, pady=(8, 4))

        mod_btn_specs = [
            ("voice", "APRI REGIA VOCE (4 MIC / MIX-MINUS)", self._launch_voice_panel),
            ("eq", "APRI EQUALIZZATORE / DSP (32 BANDE)", self._launch_eq_panel),
            ("jingle", "APRI JINGLE PAD (12 CARTUCCE)", self._launch_jingle_panel),
        ]
        for idx_m, (m_key, m_txt, m_cmd) in enumerate(mod_btn_specs):
            btn_m = tk.Button(
                r_jr_tools,
                text=m_txt,
                command=m_cmd,
                bg="#14171c",
                fg="#f59e0b",
                activebackground="#d97706",
                activeforeground="#ffffff",
                highlightbackground="#d97706",
                highlightthickness=1,
                bd=1,
                relief="raised",
                font=("Arial", 9, "bold"),
                padx=14,
                pady=6,
                cursor="hand2",
            )
            btn_m.pack(side="left", fill="x", expand=True, padx=(0 if idx_m == 0 else 8, 0))
            if m_key == "voice":
                self.btn_open_voice = btn_m

        r_eq_leds = ttk.Frame(f_jmods)
        r_eq_leds.pack(fill="x", padx=10, pady=(2, 8))
        tk.Label(
            r_eq_leds,
            text="Stato EQ:",
            font=("Arial", 8, "bold"),
            fg="#334155",
        ).pack(side="left", padx=(4, 10))

        self.eq_status_leds: dict[int, tuple[tk.Canvas, int]] = {}
        eq_led_specs = [
            (0, "Musica"),
            (3, "Jingle"),
            (1, "Mic 1"),
            (2, "Mic 2"),
            (4, "Mic 3"),
            (5, "Mic 4"),
        ]
        for bank_idx, bank_lbl in eq_led_specs:
            cell = ttk.Frame(r_eq_leds)
            cell.pack(side="left", expand=True)
            cv_e = tk.Canvas(cell, width=18, height=16, highlightthickness=0)
            cv_e.pack(side="top")
            oval_e = cv_e.create_oval(3, 2, 15, 14, fill="#0284c7", outline="#1e293b")
            tk.Label(
                cell,
                text=bank_lbl,
                font=("Arial", 8, "bold"),
                fg="#1e293b",
            ).pack(side="top")
            self.eq_status_leds[bank_idx] = (cv_e, oval_e)

        tk.Label(
            r_eq_leds,
            text="Azzurro: Spento  |  Rosso: Attivo",
            font=("Arial", 8, "italic"),
            fg="#475569",
        ).pack(side="right", padx=(8, 4))

        # --- TAB 7: SALVATAGGIO, CARTELLE & DIAGNOSTICA ---
        tab_ctrl = ttk.Frame(self.notebook)
        self.notebook.add(tab_ctrl, text="Salvataggio & Diagnostica")

        tk.Label(
            tab_ctrl,
            text="Gestione cartella ~/.config/sonobeam/ (sonobeam.conf, .bak, presets.d/) e diagnostica kernel live",
            font=("Arial", 10, "bold"),
        ).pack(anchor="center", pady=10)

        f_btns1 = ttk.Frame(tab_ctrl)
        f_btns1.pack(anchor="center", pady=4)

        ttk.Button(f_btns1, text="Salva & Sincronizza Configurazione", command=self._save_all_config).pack(side="left", padx=6)
        ttk.Button(f_btns1, text="Salva come Backup (.bak)", command=self._save_as_backup).pack(side="left", padx=6)
        ttk.Button(f_btns1, text="Ripristina da Backup (.bak)", command=self._restore_backup).pack(side="left", padx=6)
        ttk.Button(f_btns1, text="Rimuovi Configurazione Attiva", command=self._remove_active_config).pack(side="left", padx=6)

        f_btns2 = ttk.Frame(tab_ctrl)
        f_btns2.pack(anchor="center", pady=6)

        ttk.Button(f_btns2, text="Salva Preset in presets.d/...", command=self.save_preset).pack(side="left", padx=6)
        ttk.Button(f_btns2, text="Carica Preset da presets.d/...", command=self.load_preset).pack(side="left", padx=6)
        ttk.Button(f_btns2, text=HAL.diag_button_label, command=self._inspect_kernel_live).pack(side="left", padx=6)

        self.lbl_files_info = tk.Label(tab_ctrl, text="", font=("Arial", 9, "italic"), fg="#444444", justify="left")
        self.lbl_files_info.pack(anchor="center", pady=8)

        # --- RIQUADRO FISSO CONDIVISO IN STILE AGGRO FORTEZZA ---
        frame_exp = ttk.LabelFrame(self.root, text=f"Dettaglio Tecnico & Diagnostica Live ({HAL.os_name} / DSP / Codec)")
        frame_exp.pack(fill="both", expand=True, padx=10, pady=(0, 6))

        self.txt_exp = tk.Text(frame_exp, wrap="word", height=4, bg="#f4f4f4", font=("Arial", 9))
        self.txt_exp.pack(fill="both", expand=True, padx=6, pady=4)
        from sonobeam_jack import get_c_helper_error
        c_warn = get_c_helper_error()
        welcome_txt = (
            f"Benvenuto in SonoBeam Fortezza — Audio Control Center ({HAL.os_name}).\n"
            "Gerarchia attiva: 1. Opus -> 2. Ogg Vorbis -> 3. AAC -> 4. MP3 -> 5. FLAC -> 6. WAV.\n"
        )
        if c_warn:
            welcome_txt += f"[AVVISO MOTORE C] {c_warn} (installa gcc/clang per latenza 0.0 ms).\n"
        else:
            welcome_txt += "Seleziona un preset TX, un codec o un parametro DSP/Audio per visualizzare i dettagli tecnici."
        self.txt_exp.insert("1.0", welcome_txt)
        self.txt_exp.config(state="disabled")

    def _expected_channels_for_codec(self, codec_name: str) -> str:
        c = codec_name.lower()
        if c == "opus":
            return "1" if self.var_opus_ch.get() == "1" else "2"
        if c == "vorbis":
            return "1" if self.var_vorbis_ch.get() == "1" else "2"
        if c == "aac":
            return "1" if self.var_aac_stereo.get() == "mono" else "2"
        if c == "mp3":
            return "1" if self.var_mp3_stereo.get() == "mono" else "2"
        if c == "flac":
            return "1" if self.var_flac_ch.get() == "1" else "2"
        if c == "wav":
            return "1" if self.var_wav_ch.get() == "1" else "2"
        return self.var_channels.get() or "2"

    def _bind_manual_codec_traces(self):
        manual_vars = [
            self.var_opus_mode,
            self.var_opus_bitrate,
            self.var_opus_frame,
            self.var_opus_comp,
            self.var_vorbis_mode,
            self.var_vorbis_q,
            self.var_vorbis_bitrate,
            self.var_aac_profile,
            self.var_aac_bitrate,
            self.var_aac_rate_mode,
            self.var_aac_vbr_q,
            self.var_mp3_mode,
            self.var_mp3_bitrate,
            self.var_mp3_vbr_q,
            self.var_mp3_enc_q,
            self.var_flac_level,
            self.var_wav_fmt,
        ]

        def _on_manual_param(*_args):
            if self._suppress_manual_tier_reset:
                return
            if self.var_active_tier.get() != "custom":
                self.var_active_tier.set("custom")
                self._refresh_leds_and_ui()

        for v in manual_vars:
            v.trace_add("write", _on_manual_param)

        def _sync_codec_channels(target_codec: str):
            def _cb(*_args):
                if self._suppress_manual_tier_reset:
                    return
                if self.var_codec.get().lower() == target_codec:
                    self.var_channels.set(self._expected_channels_for_codec(target_codec))
                    self._sync_kernel_and_pad_silent()
                self._refresh_leds_and_ui()

            return _cb

        def _sync_aac_profile(*_args):
            if self.var_aac_profile.get() == "he_aac_v2" and self.var_aac_stereo.get() == "mono":
                self.var_aac_stereo.set("stereo")

        self.var_aac_profile.trace_add("write", _sync_aac_profile)
        self.var_opus_ch.trace_add("write", _sync_codec_channels("opus"))
        self.var_vorbis_ch.trace_add("write", _sync_codec_channels("vorbis"))
        self.var_aac_stereo.trace_add("write", _sync_codec_channels("aac"))
        self.var_mp3_stereo.trace_add("write", _sync_codec_channels("mp3"))
        self.var_flac_ch.trace_add("write", _sync_codec_channels("flac"))
        self.var_wav_ch.trace_add("write", _sync_codec_channels("wav"))

        def _sync_codec_rate(var_rate_codec: tk.StringVar, target_codec: str):
            def _cb(*_args):
                if self._suppress_manual_tier_reset:
                    return
                if self.var_codec.get().lower() == target_codec:
                    self.var_rate.set(var_rate_codec.get())
                    self._sync_kernel_and_pad_silent()
                self._refresh_leds_and_ui()

            return _cb

        self.var_flac_rate.trace_add("write", _sync_codec_rate(self.var_flac_rate, "flac"))
        self.var_wav_rate.trace_add("write", _sync_codec_rate(self.var_wav_rate, "wav"))

    def _on_clock_source_changed(self):
        src = (self.var_clock_source.get() or "audio").strip().lower()
        rate = _safe_int(self.var_rate.get(), 48000, 8000, 192000)
        with self.state_lock:
            self.live_clock_source = src

        if not HAL.uses_system_jack_daemon():
            target_drv = "dummy" if src == "system" else HAL.jack_drivers[0]
            self.var_jack_driver.set(target_drv)
            if src == "system":
                self.var_capture_backend.set("jack")

            jack_was_active = (self.jack_server_proc is not None and self.jack_server_proc.poll() is None) or is_pid_lock_alive(
                JACK_PID_PATH
            )

            if jack_was_active or (src == "system" and not is_jack_running()):
                if jack_was_active:
                    stop_jack_server(self.jack_server_proc)
                    self.jack_server_proc = None
                dev = self.var_jack_device.get().strip() or HAL.default_device
                per = _safe_int(self.var_jack_period.get(), 1024, 64, 8192)
                nper = _safe_int(self.var_jack_nperiods.get(), 2, 2, 8)
                rt_mode = bool(self.var_jack_realtime.get())
                proc, _ = start_jack_server(
                    driver=target_drv,
                    sample_rate=rate,
                    period=per,
                    nperiods=nper,
                    device=dev,
                    realtime=rt_mode,
                )
                if proc is not None:
                    self.jack_server_proc = proc
                from sonobeam_jack import ensure_persistent_jack_hub, stop_persistent_jack_hub
                stop_persistent_jack_hub()
                ensure_persistent_jack_hub("SonoBeam_Hub")

        ok, msg = HAL.apply_clock_source(src, rate)

        def _delayed_graph_sync():
            if is_jack_running():
                sync_jack_routing(self._build_broadcast_config(), force=True)
            self._probe_jack_async(force=True)
            self._refresh_leds_and_ui()

        try:
            self.root.after(250, _delayed_graph_sync)
        except RuntimeError:
            pass

        try:
            loaded = load_full_config(CONFIG_PATH)
            if loaded is not None:
                srv_disk, cfg_disk = loaded
            else:
                srv_disk = self._build_server_config()
                cfg_disk = self._build_broadcast_config()
            cfg_disk.clock_source = src
            save_full_config(srv_disk, cfg_disk, CONFIG_PATH)
            self._last_conf_mtime = os.path.getmtime(CONFIG_PATH)
        except OSError:
            pass

        if src == "system":
            self.var_jack_mon_post_master.set(False)
            voice_proc = getattr(self, "voice_panel_proc", None)

            if voice_proc is not None and voice_proc.poll() is None:
                try:
                    voice_proc.terminate()
                    voice_proc.wait(timeout=1.5)
                except (subprocess.TimeoutExpired, OSError):
                    try:
                        voice_proc.kill()
                    except OSError:
                        pass
                self.voice_panel_proc = None
            try:
                from SonoBeam_voice import reset_voice_defaults_and_push
                reset_voice_defaults_and_push()
            except Exception:
                pass
            try:
                from sonobeam_jack import ensure_persistent_jack_hub, update_hub_voice_ctrl
                ensure_persistent_jack_hub("SonoBeam_Hub")
                update_hub_voice_ctrl(
                    mic_actives=[False, False, False, False],
                    mic_off_airs=[False, False, False, False],
                    mic_is_minus=[False, False, False, False],
                    mic_gains_lin=[1.0, 1.0, 1.0, 1.0],
                    global_off_air=True,
                    duck_enable=False,
                    duck_thresh_lin=0.03981,
                    duck_range_lin=0.25119,
                    duck_att_coeff=0.001,
                    duck_rel_coeff=0.00005,
                    monitor_enable=False,
                    monitor_exclude_voice=True,
                )
            except Exception:
                pass
        broadcast_sonobeam_event("CLOCK_CHANGED")

        if hasattr(self, "lbl_clock_status"):
            self.lbl_clock_status.config(text=msg, fg="#007700" if ok else "#885500")

        self._probe_jack_async(force=True)
        self._refresh_leds_and_ui()
        self._set_tech_detail("kernel-clock")

    def _on_kernel_rate_changed(self, event=None):
        r_val = self.var_rate.get()
        if r_val in ("44100", "48000", "96000"):
            self._suppress_manual_tier_reset = True
            try:
                self.var_flac_rate.set(r_val)
                self.var_wav_rate.set(r_val)
            finally:
                self._suppress_manual_tier_reset = False
        if (self.var_clock_source.get() or "audio").strip().lower() == "system":
            HAL.apply_clock_source("system", _safe_int(r_val, 48000, 8000, 192000))
        self._sync_kernel_and_pad_silent()
        self._refresh_leds_and_ui()
        self._set_tech_detail("kernel-clock")

    def _on_kernel_channels_changed(self, event=None):
        ch = "1" if self.var_channels.get() == "1" else "2"

        c = self.var_codec.get().lower()
        self._suppress_manual_tier_reset = True
        try:
            if c == "opus":
                self.var_opus_ch.set(ch)
            elif c == "vorbis":
                self.var_vorbis_ch.set(ch)
            elif c == "aac":
                if ch == "1":
                    if self.var_aac_profile.get() == "he_aac_v2":
                        self.var_aac_profile.set("aac_lc")
                    self.var_aac_stereo.set("mono")
                elif self.var_aac_stereo.get() == "mono":
                    self.var_aac_stereo.set("stereo")
            elif c == "mp3":
                if ch == "1":
                    self.var_mp3_stereo.set("mono")
                elif self.var_mp3_stereo.get() == "mono":
                    self.var_mp3_stereo.set("joint_stereo")
            elif c == "flac":
                self.var_flac_ch.set(ch)
            elif c == "wav":
                self.var_wav_ch.set(ch)
        finally:
            self._suppress_manual_tier_reset = False

        self._sync_kernel_and_pad_silent()
        self._refresh_leds_and_ui()
        self._set_tech_detail("kernel-clock")

    def _on_codec_changed(self, event=None):
        c = self.var_codec.get().lower()
        tier = self.var_active_tier.get()
        self._suppress_manual_tier_reset = True
        try:
            if tier != "custom":
                tmp_cfg = self._build_broadcast_config()
                tmp_cfg.codec = c
                adapt_codec_to_tier(tmp_cfg, tier)
                self._apply_broadcast_config_to_vars(tmp_cfg)

            if c == "opus":
                self.var_rate.set("48000")
            elif c == "aac" and self.var_rate.get() not in ("44100", "48000"):
                self.var_rate.set("48000")
            elif c == "vorbis" and self.var_rate.get() not in ("22050", "44100", "48000"):
                self.var_rate.set("48000")
            elif c == "mp3":
                self.var_rate.set("44100")
            elif c == "flac":
                self.var_rate.set(self.var_flac_rate.get())
            elif c == "wav":
                self.var_rate.set(self.var_wav_rate.get())

            if c == "aac" and self.var_aac_profile.get() == "he_aac_v2":
                if self.var_channels.get() == "1" or self.var_aac_stereo.get() == "mono":
                    self.var_aac_profile.set("aac_lc")
                else:
                    self.var_aac_stereo.set("stereo")
            self.var_channels.set(self._expected_channels_for_codec(c))

        finally:
            self._suppress_manual_tier_reset = False

        self._sync_kernel_and_pad_silent()

        ext_map = {
            "opus": ".opus",
            "vorbis": ".ogg",
            "aac": ".aac",
            "mp3": ".mp3",
            "flac": ".flac",
            "wav": ".wav",
        }
        ext = ext_map.get(c, ".opus")
        mount = self.var_mount.get()
        if mount.startswith("/live."):
            self.var_mount.set(f"/live{ext}")
        rec_p = self.var_rec_path.get().strip()
        if rec_p:
            folder, fname = os.path.split(rec_p)
            stem, _ = os.path.splitext(fname)
            if stem:
                self.var_rec_path.set(os.path.join(folder, f"{stem}{ext}"))

        self._refresh_leds_and_ui()
        self._set_tech_detail("codec-hierarchy")

    def _sync_kernel_and_pad_silent(self) -> bool:
        dev = self.var_dev.get().strip() or HAL.default_device
        rate = _safe_int(self.var_rate.get(), 48000, 8000, 192000)
        ch = _safe_int(self.var_channels.get(), 2, 1, 2)
        blk = _safe_int(self.var_kernel_blk_ms.get(), 20, 5, 200)
        ok = configure_netbsd_audio(dev, rate, ch, blk_ms=blk)
        if is_pad_loopback_active():
            set_pad_loopback_state(
                True,
                pad_dev=self.var_pad_dev.get().strip() or HAL.default_loopback,
                sample_rate=rate,
                channels=ch,
            )

        return ok

    def _apply_tx_preset(self, preset_id: str, tier: str, codec_name: str, rate_hz: str, prec_bits: int, phase_mode: str, tech_key: str, label: str):
        self._suppress_manual_tier_reset = True

        try:
            self.var_active_tx_preset_id.set(preset_id)
            self.var_active_tier.set(tier)
            self.var_rate.set(rate_hz)
            self.var_res_bypass.set(True)
            self.var_res_precision.set(str(prec_bits))
            self.var_res_phase.set(phase_mode)
            self.var_res_cutoff.set("0.00")
            self.var_dither_method.set("none")
            self.var_codec.set(codec_name)

        finally:
            self._suppress_manual_tier_reset = False
        self._on_codec_changed()
        kern_ok = self._sync_kernel_and_pad_silent()
        if hasattr(self, "lbl_tx_status"):
            kern_note = f" | Kernel audioctl: {rate_hz} Hz OK" if kern_ok else ""
            self.lbl_tx_status.config(
                text=f"Profilo attivo: {label} (adattivo su {tier}){kern_note}",
                fg="#007700",
            )
        self._set_tech_detail(tech_key)

    def _toggle_ebur128_test(self):
        new_eco = not bool(self.var_eco_mode.get())
        self.var_eco_mode.set(new_eco)
        self._refresh_leds_and_ui()
        if self.streaming:
            messagebox.showinfo(
                "Riavvio Stream Richiesto",
                "Impostazione EBU R128 aggiornata.\n\n"
                "Per rendere effettiva la modifica sul motore audio occorre fermare e riavviare lo stream intero.",
            )

    def _push_limiter_to_hub(self) -> bool:
        from sonobeam_jack import ensure_persistent_jack_hub, update_hub_limiter
        try:
            ensure_persistent_jack_hub("SonoBeam_Hub")
            return update_hub_limiter(
                enable=bool(self.var_lim_enable.get()),
                route_music=bool(self.var_lim_route_music.get()),
                route_jingle=bool(self.var_lim_route_jingle.get()),
                route_voice=bool(self.var_lim_route_voice.get()),
                drive_db=_safe_float(self.var_lim_drive.get(), 0.0, -12.0, 18.0),
                thresh_db=_safe_float(self.var_lim_thresh.get(), -1.5, -30.0, 0.0),
                ceiling_db=_safe_float(self.var_lim_ceiling.get(), -1.0, -12.0, -0.1),
                lookahead_ms=_safe_float(self.var_lim_lookahead.get(), 2.0, 0.1, 10.0),
                hold_ms=_safe_float(self.var_lim_hold.get(), 18.0, 0.0, 100.0),
                release_ms=_safe_float(self.var_lim_release.get(), 65.0, 5.0, 1000.0),
                soft_clip=bool(self.var_lim_soft_clip.get()),
            )
        except Exception:
            return False

    def _on_limiter_param_changed(self):
        self._refresh_leds_and_ui()
        self._set_tech_detail("limiter-dynamic")
        self._push_limiter_to_hub()
        try:
            loaded = load_full_config(CONFIG_PATH)
            srv_disk = loaded[0] if loaded is not None else self._build_server_config()
            cfg_disk = self._build_broadcast_config()
            save_full_config(srv_disk, cfg_disk, CONFIG_PATH)
        except OSError:
            pass

    def _apply_selected_limiter_preset(self):
        name = (self.var_lim_preset_sel.get() or "").strip()
        if "Parlato Radio" in name:
            self.var_lim_enable.set(True)
            self.var_lim_route_music.set(False)
            self.var_lim_route_jingle.set(True)
            self.var_lim_route_voice.set(True)
            self.var_lim_drive.set("2.5")
            self.var_lim_thresh.set("-4.0")
            self.var_lim_ceiling.set("-1.0")
            self.var_lim_lookahead.set("2.0")
            self.var_lim_hold.set("20")
            self.var_lim_release.set("55")
            self.var_lim_soft_clip.set(True)
        elif "Master Protection" in name:
            self.var_lim_enable.set(True)
            self.var_lim_route_music.set(True)
            self.var_lim_route_jingle.set(True)
            self.var_lim_route_voice.set(True)
            self.var_lim_drive.set("0.0")
            self.var_lim_thresh.set("-2.0")
            self.var_lim_ceiling.set("-1.0")
            self.var_lim_lookahead.set("2.5")
            self.var_lim_hold.set("15")
            self.var_lim_release.set("80")
            self.var_lim_soft_clip.set(True)
        elif "Bypass Totale" in name:
            self.var_lim_enable.set(False)
        else:
            # Solo Voce Trasparente (Default)
            self.var_lim_enable.set(True)
            self.var_lim_route_music.set(False)
            self.var_lim_route_jingle.set(False)
            self.var_lim_route_voice.set(True)
            self.var_lim_drive.set("0.0")
            self.var_lim_thresh.set("-1.5")
            self.var_lim_ceiling.set("-1.0")
            self.var_lim_lookahead.set("2.0")
            self.var_lim_hold.set("18")
            self.var_lim_release.set("65")
            self.var_lim_soft_clip.set(True)
        self._on_limiter_param_changed()

    def _save_limiter_preset_file(self):
        os.makedirs(LIMITER_PRESETS_DIR, mode=0o700, exist_ok=True)
        path = filedialog.asksaveasfilename(
            title="Salva Preset Limiter",
            initialdir=LIMITER_PRESETS_DIR,
            defaultextension=".json",
            initialfile="limiter_preset.json",
            filetypes=[("JSON", "*.json"), ("Tutti i file", "*.*")],
        )
        if not path:
            return
        payload = {
            "lim_enable": bool(self.var_lim_enable.get()),
            "lim_route_music": bool(self.var_lim_route_music.get()),
            "lim_route_jingle": bool(self.var_lim_route_jingle.get()),
            "lim_route_voice": bool(self.var_lim_route_voice.get()),
            "lim_drive_db": _safe_float(self.var_lim_drive.get(), 0.0, -12.0, 18.0),
            "lim_threshold_db": _safe_float(self.var_lim_thresh.get(), -1.5, -30.0, 0.0),
            "lim_ceiling_db": _safe_float(self.var_lim_ceiling.get(), -1.0, -12.0, -0.1),
            "lim_lookahead_ms": _safe_float(self.var_lim_lookahead.get(), 2.0, 0.1, 10.0),
            "lim_hold_ms": _safe_float(self.var_lim_hold.get(), 18.0, 0.0, 100.0),
            "lim_release_ms": _safe_float(self.var_lim_release.get(), 65.0, 5.0, 1000.0),
            "lim_soft_clip": bool(self.var_lim_soft_clip.get()),
        }
        try:
            with config_file_lock():
                atomic_write_json(path, payload, mode=0o600)
            messagebox.showinfo("Preset Limiter Salvato", f"Preset salvato in:\n{path}")
        except OSError as exc:
            messagebox.showerror("Errore Salvataggio", f"Impossibile salvare il preset limiter:\n{exc}")

    def _load_limiter_preset_file(self):
        import json as _json
        os.makedirs(LIMITER_PRESETS_DIR, mode=0o700, exist_ok=True)
        path = filedialog.askopenfilename(
            title="Carica Preset Limiter",
            initialdir=LIMITER_PRESETS_DIR,
            filetypes=[("JSON", "*.json"), ("Tutti i file", "*.*")],
        )
        if not path or not os.path.exists(path):
            return
        try:
            with config_file_lock():
                with open(path, "r", encoding="utf-8") as fp:
                    raw = _json.load(fp)
            if not isinstance(raw, dict):
                raise ValueError("Formato non valido")
            self.var_lim_enable.set(bool(raw.get("lim_enable", True)))
            self.var_lim_route_music.set(bool(raw.get("lim_route_music", False)))
            self.var_lim_route_jingle.set(bool(raw.get("lim_route_jingle", False)))
            self.var_lim_route_voice.set(bool(raw.get("lim_route_voice", True)))
            self.var_lim_drive.set(f"{_safe_float(raw.get('lim_drive_db', 0.0), 0.0, -12.0, 18.0):.1f}")
            self.var_lim_thresh.set(f"{_safe_float(raw.get('lim_threshold_db', -1.5), -1.5, -30.0, 0.0):.1f}")
            self.var_lim_ceiling.set(f"{_safe_float(raw.get('lim_ceiling_db', -1.0), -1.0, -12.0, -0.1):.1f}")
            self.var_lim_lookahead.set(f"{_safe_float(raw.get('lim_lookahead_ms', 2.0), 2.0, 0.1, 10.0):.1f}")
            self.var_lim_hold.set(f"{_safe_float(raw.get('lim_hold_ms', 18.0), 18.0, 0.0, 100.0):.0f}")
            self.var_lim_release.set(f"{_safe_float(raw.get('lim_release_ms', 65.0), 65.0, 5.0, 1000.0):.0f}")
            self.var_lim_soft_clip.set(bool(raw.get("lim_soft_clip", True)))
            self._on_limiter_param_changed()
        except Exception as exc:
            messagebox.showerror("Errore Caricamento", f"Impossibile caricare il preset limiter:\n{exc}")

    def _make_tree_led_icon(self, fill_hex: str, border_hex: str) -> tk.PhotoImage:
        img = tk.PhotoImage(width=12, height=12)
        cx, cy = 5.5, 5.5
        for y in range(12):
            for x in range(12):
                d2 = (x - cx) ** 2 + (y - cy) ** 2
                if d2 <= 14.0:
                    img.put(fill_hex, (x, y))
                elif d2 <= 21.0:
                    img.put(border_hex, (x, y))
        return img

    def _set_tree_expand_all(self, expand: bool):
        if not hasattr(self, "chain_tree"):
            return
        def _walk(item_id: str):
            self.chain_tree.item(item_id, open=expand)
            for child in self.chain_tree.get_children(item_id):
                _walk(child)
        for root_id in self.chain_tree.get_children(""):
            _walk(root_id)

    def _on_chain_tree_select(self, _event=None):
        if not hasattr(self, "chain_tree") or not hasattr(self, "txt_exp"):
            return
        sel = self.chain_tree.selection()
        if not sel:
            return
        iid = sel[0]
        label = self.chain_tree.item(iid, "text")
        vals = self.chain_tree.item(iid, "values") or ("", "")
        self.txt_exp.config(state="normal")
        self.txt_exp.delete("1.0", tk.END)
        self.txt_exp.insert(
            "1.0",
            f"• Nodo Catena Audio: {label}\n"
            f"- Stato attuale: {vals[0]}\n"
            f"- Flusso & Dipendenze: {vals[1]}",
        )
        self.txt_exp.config(state="disabled")

    def _refresh_audio_chain_tree(self):
        if not hasattr(self, "chain_tree"):
            return
        try:
            open_states = {}
            def _save_open(item_id: str):
                open_states[item_id] = bool(self.chain_tree.item(item_id, "open"))
                for c in self.chain_tree.get_children(item_id):
                    _save_open(c)
            for r_id in self.chain_tree.get_children(""):
                _save_open(r_id)

            from sonobeam_jack import get_hub_eq_states
            is_jack_be = (self.var_capture_backend.get().strip().lower() == "jack")
            eq_st = get_hub_eq_states() if is_jack_be else [False] * 6
            voice_up = is_voice_lock_alive() and is_jack_be
            jingle_up = bool(is_jack_be and getattr(self, "jingle_panel_proc", None) is not None and self.jingle_panel_proc.poll() is None)
            hub_up = is_jack_running() and is_jack_be

            lim_on = bool(self.var_lim_enable.get()) and is_jack_be
            r_mus = bool(self.var_lim_route_music.get())
            r_jng = bool(self.var_lim_route_jingle.get())
            r_voc = bool(self.var_lim_route_voice.get())
            mon_on = bool(self.var_jack_local_mon.get()) and is_jack_be and ((self.var_clock_source.get() or "audio") != "system")
            pl_name = self.var_selected_player.get().strip() or "Strawberry"
            codec_u = (self.var_codec.get() or "opus").upper()
            dev_bsd = self.var_dev.get().strip() or HAL.default_device
            v_slots = []
            try:
                from SonoBeam_voice import load_voice_config, _get_mic_slot_attrs
                v_cfg = load_voice_config()
                for idx_m in range(1, 5):
                    v_slots.append(_get_mic_slot_attrs(v_cfg, idx_m))
            except Exception:
                v_slots = [(False, False, False, False, "telegram", "", 1, 0.0)] * 4

            for item in self.chain_tree.get_children(""):
                self.chain_tree.delete(item)

            def _add(parent: str, iid: str, title: str, active: bool, state_txt: str, flow_txt: str, default_open: bool = True):
                is_open = open_states.get(iid, default_open)
                img = self._img_led_red if active else self._img_led_off
                tag = "active" if active else "inactive"
                self.chain_tree.insert(
                    parent, "end", iid=iid, text=f" {title}", image=img,
                    values=(state_txt, flow_txt), open=is_open, tags=(tag,),
                )

            if not is_jack_be:
                _add("", "s1", f"1. Sorgente Diretta Kernel ({dev_bsd})", True, "ATTIVO (16-BIT)", f"Cattura diretta {HAL.os_name} da {dev_bsd} (s16le) -> Bypass SonoBeam_Hub (EQ, Limiter e Voce richiedono backend JACK)")
            else:
                _add("", "s1", "1. Sorgenti Ingresso Audio", hub_up, "ATTIVO" if hub_up else "STANDBY", "Ingresso patchbay centralizzato SonoBeam_Hub (32-bit float)")
            _add("s1", "s1_mus", f"Player Musica ({pl_name})", bool(self.var_jack_auto_src.get()) if is_jack_be else True, ("ATTIVO" if self.var_jack_auto_src.get() else "MANUALE") if is_jack_be else "DIRETTO DEV", f"Sorgente '{pl_name}' -> SonoBeam_Hub:music_in_1/2" if is_jack_be else f"Riproduzione indirizzata verso {dev_bsd}")
            _add("s1", "s1_jng", "Cartucciera Jingle Pad (F1–F12)", jingle_up, "ATTIVO" if jingle_up else ("STANDBY" if is_jack_be else "SOLO JACK"), "SonoBeam_Jingle -> SonoBeam_Hub:jingle_in_1/2")
            _add("s1", "s1_voc", "Regia Voce 4 Canali", voice_up, "ATTIVO" if voice_up else ("STANDBY" if is_jack_be else "SOLO JACK"), "SonoBeam_voice -> SonoBeam_Hub:mic1..4_in", default_open=False)

            for m_i in range(1, 5):
                en, mt, off_a, is_min, v_app, dev, ch, g_db = v_slots[m_i - 1]
                ch_on = bool(voice_up and en and not mt)
                mode_s = f"Mix-Minus ({v_app})" if is_min else f"Mic Puro ({dev or 'JACK'}, {ch}ch)"
                air_s = "FUORI ONDA" if off_a else ("MUTED" if mt else ("ATTIVO" if ch_on else "SPENTO"))
                _add("s1_voc", f"s1_mic{m_i}", f"Canale Microfono {m_i}", ch_on, air_s, f"Dipende da: {mode_s} | Gain {g_db:+.1f} dB -> mic{m_i}_in_1/2", default_open=False)

            any_eq = any(eq_st)
            _add("", "s2", "2. Elaborazione EQ 32 Bande (64-bit Float)", any_eq, "ATTIVO" if any_eq else "BYPASS", "Filtri biquad RBJ a 0.0 ms latenza aggiunta dentro SonoBeam_Hub")
            _add("s2", "s2_eq_mus", "EQ 32 Bande — Musica", bool(eq_st[0]), "ATTIVO" if eq_st[0] else "BYPASS", "Dipende da: music_in_1/2 -> Bus Musica post-EQ")
            _add("s2", "s2_eq_jng", "EQ 32 Bande — Jingle", bool(eq_st[3]), "ATTIVO" if eq_st[3] else "BYPASS", "Dipende da: jingle_in_1/2 -> Bus Jingle post-EQ")
            for m_i, b_idx in ((1, 1), (2, 2), (3, 4), (4, 5)):
                eq_m_on = bool(eq_st[b_idx])
                _add("s2", f"s2_eq_m{m_i}", f"EQ 32 Bande — Mic {m_i}", eq_m_on, "ATTIVO" if eq_m_on else "BYPASS", f"Dipende da: mic{m_i}_in_1/2 -> Canale Voce {m_i}", default_open=False)

            _add("", "s3", "3. Dinamica: Auto-Ducking & Limiter Selettivo", lim_on or voice_up, "ATTIVO" if (lim_on or voice_up) else "BYPASS", "Sidechain compressore sulla musica + Limiter Lookahead selettivo")
            _add("s3", "s3_duck", "Auto-Ducking Sidechain (HPF 85 Hz)", voice_up, "ATTIVO" if voice_up else "STANDBY", "Pilotato da: Voce In Onda -> Attenua automaticamente Musica + Jingle")
            _add("s3", "s3_lim", "Router Selettivo Limiter Lookahead", lim_on, "ATTIVO" if lim_on else "BYPASS", f"Drive {self.var_lim_drive.get()} dB | Thresh {self.var_lim_thresh.get()} dBFS | Ceiling {self.var_lim_ceiling.get()} dBFS | LA {self.var_lim_lookahead.get()} ms")

            lim_in_list = []
            byp_list = []
            (lim_in_list if (lim_on and r_mus) else byp_list).append("Musica")
            (lim_in_list if (lim_on and r_jng) else byp_list).append("Jingle")
            (lim_in_list if (lim_on and r_voc) else byp_list).append("Voce (Mic 1–4)")

            _add("s3_lim", "s3_lim_in", "Ramo Agganciato al Limiter (Limitato)", bool(lim_on and lim_in_list), "ATTIVO" if (lim_on and lim_in_list) else "VUOTO", f"Sorgenti processate dal Limiter: {', '.join(lim_in_list) if lim_in_list else 'Nessuna'}")
            _add("s3_lim", "s3_lim_byp", "Ramo Bypass Bit-Transparent (Intatto)", bool(byp_list), "DIRETTO" if byp_list else "NESSUNO", f"Sorgenti che saltano il Limiter senza compressione: {', '.join(byp_list) if byp_list else 'Nessuna'}")

            _add("", "s4", "4. Bus di Uscita Multi-Bus (SonoBeam_Hub)", hub_up, "ATTIVO" if hub_up else "STANDBY", "Sommatore finale in memoria condivisa C a 64-bit")
            pm_tree = bool(self.var_jack_mon_post_master.get()) and mon_on
            mon_flow_desc = (
                f"Destinazione: {self.var_jack_mon_target.get()} [ASCOLTO MASTER POST-LIMITER — Identico a broadcast_out]"
                if pm_tree
                else f"Destinazione: {self.var_jack_mon_target.get()} (Monitor Regia: Musica + Voce Fuori Onda / Ospiti)"
            )
            _add("s4", "s4_brd", "Bus Broadcast Master (broadcast_out_1/2)", hub_up, "ATTIVO" if hub_up else "STANDBY", "Somma: Ramo Limiter + Ramo Bypass -> Invio all'Encoder")
            _add("s4", "s4_mon", "Bus Monitor Cuffie (monitor_out_1/2)", mon_on, "MASTER ON" if pm_tree else ("ATTIVO" if mon_on else "SPENTO"), mon_flow_desc)

            _add("s4", "s4_mm", "Matrice Mix-Minus VoIP (mixminus_1..4_out)", voice_up, "ATTIVO" if voice_up else "STANDBY", "Ogni ospite VoIP riceve Musica + Altri Microfoni escludendo sé stesso", default_open=False)

            _add("", "s5", "5. Encoding & Trasmissione Finale", self.streaming, "ON AIR" if self.streaming else "STANDBY", f"Cattura 32-bit -> Codec {codec_u} -> Server {self.var_proto.get().upper()}")
            _add("s5", "s5_soxr", "Resampler SoXR & Dithering", not bool(self.var_res_bypass.get()), "ATTIVO" if not self.var_res_bypass.get() else "BYPASS", f"Precisione {self.var_res_precision.get()} bit | Fase {self.var_res_phase.get()} | Dither {self.var_dither_method.get()}")
            _add("s5", "s5_tx", f"Encoder {codec_u} & Server TX", self.streaming, "ON AIR" if self.streaming else "ATTESA", f"{self.var_host.get()}:{self.var_port.get()}{self.var_mount.get()} | REC Locale: {'ATTIVO' if self.var_record.get() else 'OFF'}")
        except tk.TclError:
            pass

    def _refresh_leds_and_ui(self):

        active_c = self.var_codec.get().lower()
        for k, (cv, led) in self.codec_leds.items():
            cv.itemconfig(led, fill="#00FF00" if k == active_c else "#555555")

        if hasattr(self, "cb_aac_vbr_q"):
            has_fdk = self.available_encoders.get("fdk_aac", False)
            aac_vbr_enabled = has_fdk and (self.var_aac_rate_mode.get() == "vbr")
            self.cb_aac_vbr_q.config(state="readonly" if aac_vbr_enabled else "disabled")

        res_bypass = self.var_res_bypass.get()

        if hasattr(self, "cv_res_bypass"):
            self.cv_res_bypass.itemconfig(self.led_res_bypass, fill="#00FF00" if res_bypass else "#555555")
            st_dsp = "disabled" if res_bypass else "readonly"
            self.cb_res_prec.config(state=st_dsp)
            self.cb_res_phase.config(state=st_dsp)
            self.ent_res_cut.config(state="disabled" if res_bypass else "normal")

        if hasattr(self, "cb_dith"):
            is_jack_be = (self.var_capture_backend.get().lower() == "jack")
            in_r = str(self.jack_sample_rate_cached or self.var_rate.get()) if is_jack_be else self.var_rate.get()
            out_r = self.var_flac_rate.get() if active_c == "flac" else (self.var_wav_rate.get() if active_c == "wav" else in_r)
            is_s24 = (active_c == "wav" and self.var_wav_fmt.get() == "pcm_s24le") or (active_c == "flac" and is_jack_be)
            is_int_lossless = (active_c == "flac") or (
                active_c == "wav" and self.var_wav_fmt.get() != "pcm_f32le"
            )
            dith_eligible = is_int_lossless and (is_jack_be or not is_s24) and ((in_r != out_r) or is_jack_be)
            if not dith_eligible and self.var_dither_method.get() != "none":
                self.var_dither_method.set("none")
            self.cb_dith.config(state="readonly" if dith_eligible else "disabled")


        if hasattr(self, "btn_ebu_toggle"):
            if self.var_eco_mode.get():
                self.btn_ebu_toggle.configure(
                    text="ECO: PEAK METER C (Attiva EBU R128)",
                    bg="#0284c7",
                    activebackground="#0369a1",
                )
            else:
                self.btn_ebu_toggle.configure(
                    text="EBU R128 ATTIVO (Torna Peak Meter Eco)",
                    bg="#d97706",
                    activebackground="#b45309",
                )

        if hasattr(self, "cv_lim_en"):
            lim_on = bool(self.var_lim_enable.get())
            self.cv_lim_en.itemconfig(self.led_lim_en, fill="#00FF00" if lim_on else "#555555")
            self.cv_lim_mus.itemconfig(self.led_lim_mus, fill="#0284c7" if (lim_on and self.var_lim_route_music.get()) else "#555555")
            self.cv_lim_jng.itemconfig(self.led_lim_jng, fill="#0284c7" if (lim_on and self.var_lim_route_jingle.get()) else "#555555")
            self.cv_lim_voc.itemconfig(self.led_lim_voc, fill="#0284c7" if (lim_on and self.var_lim_route_voice.get()) else "#555555")

        if hasattr(self, "chain_tree"):
            self._refresh_audio_chain_tree()

        if hasattr(self, "chk_ssl_verify"):

            self.chk_ssl_verify.config(state="normal" if self.var_use_ssl.get() else "disabled")
        if hasattr(self, "cv_dbus"):
            self.cv_dbus.itemconfig(self.led_dbus, fill="#00FF00" if self.var_auto_dbus.get() else "#555555")
        if hasattr(self, "cv_rec"):
            self.cv_rec.itemconfig(self.led_rec, fill="#00FF00" if self.var_record.get() else "#555555")

        pad_on = is_pad_loopback_active()
        self.var_pad_active.set(pad_on)

        if hasattr(self, "cv_pad"):
            self.cv_pad.itemconfig(self.led_pad, fill="#00FF00" if pad_on else "#555555")
            self.lbl_pad_path.config(
                text=f"File attivo: {PAD_ACTIVE_PATH}" if pad_on else f"File disattivato: {PAD_DISABLED_PATH}",
                fg="#007700" if pad_on else "#666666",
            )

        is_jack_mode = (self.var_capture_backend.get().lower() == "jack")
        if hasattr(self, "cv_backend_native"):
            self.cv_backend_native.itemconfig(self.led_backend_native, fill="#00FF00" if not is_jack_mode else "#555555")
        if hasattr(self, "cv_backend_jack"):
            self.cv_backend_jack.itemconfig(self.led_backend_jack, fill="#00FF00" if is_jack_mode else "#555555")
        no_soundcard = ((self.var_clock_source.get() or "audio").strip().lower() == "system")
        if hasattr(self, "cv_jack_src"):
            self.cv_jack_src.itemconfig(self.led_jack_src, fill="#00FF00" if self.var_jack_auto_src.get() else "#555555")
        if hasattr(self, "cv_jack_mon"):
            mon_visual_on = bool(self.var_jack_local_mon.get()) and not no_soundcard
            self.cv_jack_mon.itemconfig(self.led_jack_mon, fill="#00FF00" if mon_visual_on else "#555555")
        if hasattr(self, "chk_jack_local_mon"):
            self.chk_jack_local_mon.config(state="disabled" if no_soundcard else "normal")
        if hasattr(self, "ent_jack_mon_target"):
            self.ent_jack_mon_target.config(state="disabled" if no_soundcard else "normal")
        if hasattr(self, "btn_jack_post_master"):
            pm_gui_on = bool(self.var_jack_mon_post_master.get()) and not no_soundcard
            self.btn_jack_post_master.configure(
                text="ASCOLTO MASTER: ON" if pm_gui_on else "Ascolto Master",
                bg="#d97706" if pm_gui_on else "#334155",
                activebackground="#b45309" if pm_gui_on else "#475569",
                fg="#ffffff",
                state="disabled" if no_soundcard else "normal",
            )

        if hasattr(self, "btn_open_voice"):
            self.btn_open_voice.config(
                state="disabled" if no_soundcard else "normal",
                bg="#334155" if no_soundcard else "#14171c",
                fg="#94a3b8" if no_soundcard else "#f59e0b",
            )
        if hasattr(self, "cv_jack_srv"):



            jack_up = self.jack_running_cached
            self.cv_jack_srv.itemconfig(self.led_jack_srv, fill="#00FF00" if jack_up else "#555555")
            self.lbl_jack_state.config(
                text="Stato jackd: ATTIVO (32-bit float pronto)" if jack_up else "Stato jackd: FERMO",
                fg="#007700" if jack_up else "#666666",
            )
            self._probe_jack_async()

        tier = self.var_active_tier.get()
        if tier == "custom":
            active_preset_key = ""
        else:
            candidate_key = f"{tier}_{active_c}"
            active_preset_key = candidate_key if candidate_key in self.tx_preset_leds else ""
        self.var_active_tx_preset_id.set(active_preset_key)

        for p_id, (cv, led) in self.tx_preset_leds.items():
            cv.itemconfig(led, fill="#00FF00" if p_id == active_preset_key else "#555555")

        if hasattr(self, "lbl_tier_badge"):
            self.lbl_tier_badge.config(text=f"Profilo TX: {tier.upper() if tier != 'custom' else 'Personalizzato'}")

        if hasattr(self, "lbl_active_codec_summary"):
            try:
                srv_snap = self._build_server_config()
                cfg_snap = self._build_broadcast_config()
                out_r, out_c, _ = effective_output_params(cfg_snap)
                qual_txt = effective_quality_summary(srv_snap, cfg_snap)
                tier_tag = f" | Profilo {tier.upper()}" if tier != "custom" else ""
                self.lbl_active_codec_summary.config(
                    text=f"Settaggio Trasmissione: {qual_txt} @ {out_r} Hz ({out_c} ch) — [{srv_snap.proto.upper()}]{tier_tag}"
                )
            except Exception:
                pass

        if hasattr(self, "lbl_tx_status"):

            if tier == "custom":
                self.lbl_tx_status.config(
                    text="Profilo attivo: Personalizzato (seleziona un preset TX per l'adattamento automatico tra codec).",
                    fg="#444444",
                )
            else:
                self.lbl_tx_status.config(
                    text=f"Profilo attivo: {tier.upper()} — codec corrente: {active_c.upper()} (adattivo al cambio codec)",
                    fg="#007700",
                )

        if hasattr(self, "lbl_files_info"):
            s_cfg = "ATTIVO" if os.path.exists(CONFIG_PATH) else "ASSENTE"
            s_bak = "PRESENTE" if os.path.exists(BACKUP_PATH) else "ASSENTE"
            s_pad = "ATTIVO (.conf)" if pad_on else "DISATTIVO (.disable)"
            self.lbl_files_info.config(
                text=(
                    f"Stato cartella {BASE_CONFIG_DIR}:\n"
                    f"• Configurazione ({s_cfg}): {CONFIG_PATH}\n"
                    f"• Backup Sicurezza ({s_bak}): {BACKUP_PATH}\n"
                    f"• Loopback pad(4) ({s_pad})\n"
                    f"• Cartella Preset Utente: {PRESETS_DIR}"
                )
            )

    def _choose_rec_file(self):
        path = filedialog.asksaveasfilename(
            title="Salva registrazione broadcast",
            initialfile=self.var_rec_path.get(),
        )
        if path:
            self.var_rec_path.set(path)

    def _toggle_pad_loopback(self, active: bool):
        rate_v = _safe_int(self.var_rate.get(), 48000, 8000, 192000)
        ch_v = _safe_int(self.var_channels.get(), 2, 1, 2)
        set_pad_loopback_state(
            active,
            pad_dev=self.var_pad_dev.get().strip() or HAL.default_loopback,
            sample_rate=rate_v,
            channels=ch_v,
        )
        self._refresh_leds_and_ui()

    def _use_pad_as_capture(self):
        dev = self.var_pad_dev.get().strip() or HAL.default_loopback

        self.var_dev.set(dev)
        if not is_pad_loopback_active():
            self._toggle_pad_loopback(True)
        messagebox.showinfo("Sorgente Loopback", f"Sorgente di cattura impostata su {dev}.")

    def _apply_kernel_now(self):
        dev = self.var_dev.get().strip() or HAL.default_device

        rate = _safe_int(self.var_rate.get(), 48000, 8000, 192000)
        ch = _safe_int(self.var_channels.get(), 2, 1, 2)
        blk = _safe_int(self.var_kernel_blk_ms.get(), 20, 5, 200)
        ok = configure_netbsd_audio(dev, rate, ch, blk_ms=blk)

        self._set_tech_detail("kernel-clock")
        if ok:
            messagebox.showinfo("Kernel Audio", f"Parametri applicati su {dev} ({rate} Hz, {ch} ch, {blk} ms).")
        else:
            messagebox.showwarning("Avviso Kernel", f"Impossibile applicare via audioctl su {dev}.")

    def _inspect_kernel_live(self):
        dev = self.var_dev.get().strip() or HAL.default_device
        info = read_netbsd_audio_status(dev)
        self._set_tech_detail("kernel-clock")
        self.txt_exp.config(state="normal")
        self.txt_exp.delete("1.0", tk.END)
        self.txt_exp.insert("1.0", f"• Snapshot live kernel ({HAL.os_name} — {dev}):\n{info}")
        self.txt_exp.config(state="disabled")

    def _probe_jack_async(self, force: bool = False):
        from sonobeam_jack import get_native_jack_graph_epoch
        cur_ep = get_native_jack_graph_epoch()
        if self._jack_probe_busy:
            return
        if not force and cur_ep > 1 and cur_ep == getattr(self, "_last_jack_probe_epoch", -1):
            return
        self._jack_probe_busy = True
        self._last_jack_probe_epoch = cur_ep

        def _worker():
            running = is_jack_running()
            sr = get_jack_sample_rate() if running else None
            def _apply():
                self._jack_probe_busy = False
                self.jack_sample_rate_cached = sr
                is_jack_be = (self.var_capture_backend.get().lower() == "jack")
                if hasattr(self, "cb_kernel_rate"):
                    if running and is_jack_be and sr is not None:
                        sr_str = str(sr)
                        if self.var_rate.get() != sr_str:
                            self.var_rate.set(sr_str)
                        if sr_str in ("44100", "48000", "96000"):
                            self._suppress_manual_tier_reset = True
                            try:
                                if self.var_flac_rate.get() != sr_str:
                                    self.var_flac_rate.set(sr_str)
                                if self.var_wav_rate.get() != sr_str:
                                    self.var_wav_rate.set(sr_str)
                            finally:
                                self._suppress_manual_tier_reset = False
                        self.cb_kernel_rate.config(state="disabled")
                    else:
                        self.cb_kernel_rate.config(state="readonly")

                if self.jack_running_cached != running:
                    self.jack_running_cached = running
                    if hasattr(self, "cv_jack_srv"):
                        self.cv_jack_srv.itemconfig(self.led_jack_srv, fill="#00FF00" if running else "#555555")
                        self.lbl_jack_state.config(
                            text="Stato jackd: ATTIVO (32-bit float pronto)" if running else "Stato jackd: FERMO",
                            fg="#007700" if running else "#666666",
                        )
            try:
                self.root.after(0, _apply)
            except RuntimeError:
                self._jack_probe_busy = False

        threading.Thread(target=_worker, daemon=True).start()

    def _start_jack_ui(self):
        drv = self.var_jack_driver.get().strip() or HAL.jack_drivers[0]
        dev = self.var_jack_device.get().strip() or HAL.default_device
        rate = _safe_int(self.var_rate.get(), 48000, 8000, 192000)

        per = _safe_int(self.var_jack_period.get(), 1024, 64, 8192)
        nper = _safe_int(self.var_jack_nperiods.get(), 2, 2, 8)
        rt_mode = bool(self.var_jack_realtime.get())
        proc, msg = start_jack_server(driver=drv, sample_rate=rate, period=per, nperiods=nper, device=dev, realtime=rt_mode)

        if proc is not None:
            self.jack_server_proc = proc
        jack_up = is_jack_running()
        self.jack_running_cached = jack_up
        if jack_up:
            sync_jack_routing(self._build_broadcast_config())
        self._refresh_leds_and_ui()
        self._set_tech_detail("jack-32bit")
        self.lbl_jack_state.config(text=msg, fg="#007700" if jack_up else "#885500")

    def _stop_jack_ui(self):
        msg = stop_jack_server(self.jack_server_proc)
        self.jack_server_proc = None
        self.jack_running_cached = False
        self._refresh_leds_and_ui()
        self.lbl_jack_state.config(text=msg, fg="#444444")

    def _on_player_selected(self, _event=None):
        pl_name = self.var_selected_player.get().strip() or "Strawberry"
        pat, _ = PLAYER_PROFILES.get(pl_name, ("strawberry|gst-launch|jackaudiosink", ""))
        self.var_jack_src_pattern.set(pat)

        with self.state_lock:
            self.live_selected_player = pl_name
            self.live_jack_src_pattern = pat
            self._reset_dbus_baseline = True
        try:
            loaded = load_full_config(CONFIG_PATH)
            if loaded is not None:
                srv_disk, cfg_disk = loaded
            else:
                srv_disk = self._build_server_config()
                cfg_disk = self._build_broadcast_config()
            cfg_disk.selected_player = pl_name
            cfg_disk.jack_source_pattern = pat
            save_full_config(srv_disk, cfg_disk, CONFIG_PATH)
            broadcast_sonobeam_event("PLAYER_CHANGED")
        except OSError:
            pass
        if is_jack_running():
            sync_jack_routing(self._build_broadcast_config(), force=True)

    def _toggle_jack_post_master(self):
        if (self.var_clock_source.get() or "audio").strip().lower() == "system":
            return
        new_state = not bool(self.var_jack_mon_post_master.get())
        self.var_jack_mon_post_master.set(new_state)
        if new_state and not bool(self.var_jack_local_mon.get()):
            self.var_jack_local_mon.set(True)
        self._sync_jack_monitor_to_disk()
        self._refresh_leds_and_ui()

    def _sync_jack_monitor_to_disk(self):
        mon_on = bool(self.var_jack_local_mon.get())
        if not mon_on and bool(self.var_jack_mon_post_master.get()):
            self.var_jack_mon_post_master.set(False)
        pm_on = bool(self.var_jack_mon_post_master.get()) and mon_on
        try:
            from sonobeam_jack import ensure_persistent_jack_hub, update_hub_voice_ctrl
            ensure_persistent_jack_hub("SonoBeam_Hub")
            if not is_voice_lock_alive():
                update_hub_voice_ctrl(
                    mic_actives=[False, False, False, False],
                    mic_off_airs=[False, False, False, False],
                    mic_is_minus=[False, False, False, False],
                    mic_gains_lin=[1.0, 1.0, 1.0, 1.0],
                    global_off_air=False,
                    duck_enable=False,
                    duck_thresh_lin=0.03981,
                    duck_range_lin=0.25119,
                    duck_att_coeff=0.001,
                    duck_rel_coeff=0.00005,
                    monitor_enable=mon_on,
                    monitor_exclude_voice=True,
                    monitor_post_master=pm_on,
                )

        except Exception:
            pass
        try:
            loaded = load_full_config(CONFIG_PATH)
            if loaded is not None:
                srv_disk, cfg_disk = loaded
            else:
                srv_disk = self._build_server_config()
                cfg_disk = self._build_broadcast_config()
            cfg_disk.jack_local_monitor = mon_on
            cfg_disk.jack_monitor_post_master = pm_on
            save_full_config(srv_disk, cfg_disk, CONFIG_PATH)
            broadcast_sonobeam_event("MON_CHANGED")
        except OSError:
            pass
        if is_jack_running():
            sync_jack_routing(self._build_broadcast_config(), force=True)

    def _apply_jack_routing_now(self):

        if not is_jack_running():
            messagebox.showwarning("Server JACK Fermo", "Avvia prima il server JACK per applicare il routing audio.")
            return
        cap_n, mon_n = sync_jack_routing(self._build_broadcast_config(), force=True)
        self._refresh_leds_and_ui()
        self._inspect_jack_live()
        self.lbl_jack_state.config(
            text=f"Routing aggiornato: {cap_n} porte Cattura, {mon_n} porte Ascolto Locale.",
            fg="#007700",
        )

    def _inspect_jack_live(self):
        info = read_jack_status()
        self._refresh_leds_and_ui()
        self.txt_exp.config(state="normal")
        self.txt_exp.delete("1.0", tk.END)
        self.txt_exp.insert("1.0", f"• Snapshot Porte & Connessioni JACK (jack_lsp -c):\n{info}")
        self.txt_exp.config(state="disabled")

    def _launch_voice_panel(self):
        if (self.var_clock_source.get() or "audio").strip().lower() == "system":
            messagebox.showwarning(
                "Regia Voce Disabilitata",
                "Con il Clock di Sistema (Software) la Regia Voce e i mixer microfonici sono disabilitati.\n\n"
                "Seleziona 'Scheda Audio (Quarzo Hardware)' per abilitarli.",
            )
            return
        existing = getattr(self, "voice_panel_proc", None)
        if existing is not None and existing.poll() is None:

            messagebox.showinfo("Regia Voce Già Attiva", "Il pannello SonoBeam Voice è già aperto.")
            return
        script_dir = os.path.dirname(os.path.abspath(__file__))
        voice_script = os.path.join(script_dir, "SonoBeam_voice.py")
        if not os.path.exists(voice_script):
            messagebox.showerror(
                "Regia Voce Non Trovata",
                f"File non trovato:\n{voice_script}\n\nAssicurati che SonoBeam_voice.py sia nella stessa cartella di SonoBeam_gui.py.",
            )
            return
        try:
            save_full_config(self._build_server_config(), self._build_broadcast_config(), CONFIG_PATH)
        except OSError:
            pass
        try:
            self.voice_panel_proc = subprocess.Popen([sys.executable, voice_script, "--autostart"])
        except OSError as exc:
            messagebox.showerror("Errore Avvio Regia Voce", f"Impossibile avviare SonoBeam_voice.py:\n{exc}")

    def _launch_eq_panel(self):
        existing = getattr(self, "eq_panel_proc", None)
        if existing is not None and existing.poll() is None:
            messagebox.showinfo("Equalizzatore Già Attivo", "Il pannello SonoBeam EQ è già aperto.")
            return
        script_dir = os.path.dirname(os.path.abspath(__file__))
        eq_script = os.path.join(script_dir, "SonoBeam_eq.py")
        if not os.path.exists(eq_script):
            messagebox.showerror(
                "Equalizzatore Non Trovato",
                f"File non trovato:\n{eq_script}\n\nAssicurati che SonoBeam_eq.py sia nella stessa cartella di SonoBeam_gui.py.",
            )
            return
        try:
            self.eq_panel_proc = subprocess.Popen([sys.executable, eq_script])
        except OSError as exc:
            messagebox.showerror("Errore Avvio Equalizzatore", f"Impossibile avviare SonoBeam_eq.py:\n{exc}")

    def _launch_jingle_panel(self):
        existing = getattr(self, "jingle_panel_proc", None)
        if existing is not None and existing.poll() is None:
            messagebox.showinfo("Jingle Pad Già Attivo", "La cartucciera SonoBeam Jingle Pad è già aperta.")
            return
        script_dir = os.path.dirname(os.path.abspath(__file__))
        jingle_script = os.path.join(script_dir, "SonoBeam_jingle.py")
        if not os.path.exists(jingle_script):
            messagebox.showerror(
                "Jingle Pad Non Trovato",
                f"File non trovato:\n{jingle_script}\n\nAssicurati che SonoBeam_jingle.py sia nella stessa cartella di SonoBeam_gui.py.",
            )
            return
        try:
            self.jingle_panel_proc = subprocess.Popen([sys.executable, jingle_script])
        except OSError as exc:
            messagebox.showerror("Errore Avvio Jingle Pad", f"Impossibile avviare SonoBeam_jingle.py:\n{exc}")

    def _build_server_config(self) -> ServerConfig:
        codec = self.var_codec.get().lower()
        if codec == "opus":
            br = _safe_int(self.var_opus_bitrate.get(), 128, 16, 510)
            use_vbr = self.var_opus_mode.get() != "cbr"
            vbr_q = 5.0
        elif codec == "vorbis":
            br = _safe_int(self.var_vorbis_bitrate.get(), 160, 32, 500)
            use_vbr = self.var_vorbis_mode.get() == "vbr"
            vbr_q = _safe_float(self.var_vorbis_q.get(), 5.0, -1.0, 10.0)
        elif codec == "mp3":
            br = _safe_int(self.var_mp3_bitrate.get(), 192, 32, 320)
            use_vbr = self.var_mp3_mode.get() == "vbr"
            vbr_q = _safe_float(self.var_mp3_vbr_q.get(), 2.0, 0.0, 9.0)
        elif codec == "flac":
            f_rate = _safe_int(self.var_flac_rate.get(), 48000, 8000, 192000)
            f_ch = _safe_int(self.var_flac_ch.get(), 2, 1, 2)
            br = max(1, (f_rate * f_ch * 16) // 2000)
            use_vbr = True
            vbr_q = float(_safe_int(self.var_flac_level.get(), 5, 0, 8))
        elif codec == "wav":
            w_rate = _safe_int(self.var_wav_rate.get(), 48000, 8000, 192000)
            w_ch = _safe_int(self.var_wav_ch.get(), 2, 1, 2)
            w_fmt = self.var_wav_fmt.get()
            bits = 32 if w_fmt == "pcm_f32le" else (24 if w_fmt == "pcm_s24le" else 16)
            br = max(1, (w_rate * w_ch * bits) // 1000)
            use_vbr = False
            vbr_q = 0.0
        else:
            br = _safe_int(self.var_aac_bitrate.get(), 128, 32, 512)
            use_vbr = self.var_aac_rate_mode.get() == "vbr"
            vbr_q = _safe_float(self.var_aac_vbr_q.get(), 3.0, 1.0, 5.0)

        q_cfg = ProtocolQualityConfig(
            icecast_bitrate_kbps=br,
            icecast_vbr_quality=vbr_q,
            icecast_use_vbr=use_vbr,
            shoutcast_bitrate_kbps=br,
            shoutcast_vbr_quality=vbr_q,
            shoutcast_use_vbr=use_vbr,
        )
        srv_name = self.var_srv_name.get().replace("\r", "").replace("\n", "").strip() or "NetBSD Strawberry Radio"
        srv_desc = self.var_srv_desc.get().replace("\r", "").replace("\n", "").strip() or "SonoBeam Broadcast Stream"
        srv_genre = self.var_srv_genre.get().replace("\r", "").replace("\n", "").strip() or "Live"
        srv_url = self.var_srv_url.get().replace("\r", "").replace("\n", "").strip() or "https://netbsd.org"
        raw_mount = self.var_mount.get().strip() or "/live.opus"
        norm_mount = raw_mount if raw_mount.startswith("/") else f"/{raw_mount}"
        if norm_mount != self.var_mount.get():
            self.var_mount.set(norm_mount)

        return ServerConfig(
            name=srv_name,
            description=srv_desc,
            genre=srv_genre,
            url=srv_url,
            proto=self.var_proto.get(),
            host=self.var_host.get().strip() or "127.0.0.1",
            port=_safe_int(self.var_port.get(), 8000, 1, 65535),
            mount=norm_mount,
            user=self.var_user.get().strip() or "source",
            password=self.var_pass.get(),
            use_ssl=bool(self.var_use_ssl.get()),
            ssl_verify=bool(self.var_ssl_verify.get()),
            quality=q_cfg,
        )

    def _build_broadcast_config(self) -> BroadcastConfig:
        codec = self.var_codec.get().lower()
        opus_br = _safe_int(self.var_opus_bitrate.get(), 128, 16, 510)
        vorbis_br = _safe_int(self.var_vorbis_bitrate.get(), 160, 32, 500)
        aac_br = _safe_int(self.var_aac_bitrate.get(), 128, 32, 512)
        mp3_br = _safe_int(self.var_mp3_bitrate.get(), 192, 32, 320)
        br_map = {
            "opus": opus_br,
            "vorbis": vorbis_br,
            "aac": aac_br,
            "mp3": mp3_br,
        }
        cut_val = _safe_float(self.var_res_cutoff.get(), 0.0, 0.0, 0.99)
        auto_dbus = bool(self.var_auto_dbus.get())
        with self.state_lock:
            self.live_auto_dbus = auto_dbus

        cfg_obj = BroadcastConfig(
            audio_dev=self.var_dev.get().strip() or HAL.default_device,

            sample_rate=_safe_int(self.var_rate.get(), 48000, 8000, 192000),
            channels=_safe_int(self.var_channels.get(), 2, 1, 2),
            codec=codec,
            bitrate_kbps=br_map.get(codec, 128),
            opus_mode=self.var_opus_mode.get(),
            opus_bitrate_kbps=opus_br,
            opus_frame_ms=self.var_opus_frame.get(),
            opus_complexity=_safe_int(self.var_opus_comp.get(), 10, 0, 10),
            opus_channels=_safe_int(self.var_opus_ch.get(), 2, 1, 2),
            vorbis_mode=self.var_vorbis_mode.get(),
            vorbis_q=_safe_float(self.var_vorbis_q.get(), 5.0, -1.0, 10.0),
            vorbis_bitrate_kbps=vorbis_br,
            vorbis_channels=_safe_int(self.var_vorbis_ch.get(), 2, 1, 2),
            aac_profile=self.var_aac_profile.get(),
            aac_rate_mode=self.var_aac_rate_mode.get(),
            aac_bitrate_kbps=aac_br,
            aac_vbr_q=_safe_int(self.var_aac_vbr_q.get(), 3, 1, 5),
            aac_stereo_mode=self.var_aac_stereo.get(),
            mp3_mode=self.var_mp3_mode.get(),
            mp3_bitrate_kbps=mp3_br,
            mp3_vbr_q=_safe_int(self.var_mp3_vbr_q.get(), 2, 0, 9),
            mp3_stereo_mode=self.var_mp3_stereo.get(),
            mp3_enc_quality=self.var_mp3_enc_q.get(),
            flac_level=_safe_int(self.var_flac_level.get(), 5, 0, 8),
            flac_rate=_safe_int(self.var_flac_rate.get(), 48000, 8000, 192000),
            flac_channels=_safe_int(self.var_flac_ch.get(), 2, 1, 2),
            wav_sample_fmt=self.var_wav_fmt.get(),
            wav_rate=_safe_int(self.var_wav_rate.get(), 48000, 8000, 192000),
            wav_channels=_safe_int(self.var_wav_ch.get(), 2, 1, 2),
            resample_disable=bool(self.var_res_bypass.get()),
            resample_precision=_safe_int(self.var_res_precision.get(), 20, 16, 28),
            resample_phase=self.var_res_phase.get(),
            resample_cutoff=cut_val,
            dither_method=self.var_dither_method.get(),
            kernel_blk_ms=_safe_int(self.var_kernel_blk_ms.get(), 20, 5, 200),
            pad_device=self.var_pad_dev.get().strip() or HAL.default_loopback,
            capture_backend="jack" if HAL.uses_system_jack_daemon() else (self.var_capture_backend.get().strip() or "netbsd"),
            clock_source=self.var_clock_source.get().strip() or "audio",
            jack_client_name=self.var_jack_client.get().strip() or "SonoBeam_Capture",
            jack_driver=self.var_jack_driver.get().strip() or HAL.jack_drivers[0],
            jack_device=self.var_jack_device.get().strip() or HAL.default_device,
            jack_period=_safe_int(self.var_jack_period.get(), 1024, 64, 8192),
            jack_nperiods=_safe_int(self.var_jack_nperiods.get(), 2, 2, 8),
            jack_realtime=bool(self.var_jack_realtime.get()),
            jack_auto_connect_source=bool(self.var_jack_auto_src.get()),
            selected_player=self.var_selected_player.get().strip() or "Strawberry",
            jack_source_pattern=self.var_jack_src_pattern.get().strip() or "strawberry|gst-launch|jackaudiosink",
            jack_local_monitor=bool(self.var_jack_local_mon.get()),
            jack_monitor_post_master=bool(self.var_jack_mon_post_master.get()),
            jack_monitor_target=self.var_jack_mon_target.get().strip() or "system:playback",
            active_tx_tier=self.var_active_tier.get(),
            lim_enable=bool(self.var_lim_enable.get()),
            lim_route_music=bool(self.var_lim_route_music.get()),
            lim_route_jingle=bool(self.var_lim_route_jingle.get()),
            lim_route_voice=bool(self.var_lim_route_voice.get()),
            lim_drive_db=_safe_float(self.var_lim_drive.get(), 0.0, -12.0, 18.0),
            lim_threshold_db=_safe_float(self.var_lim_thresh.get(), -1.5, -30.0, 0.0),
            lim_ceiling_db=_safe_float(self.var_lim_ceiling.get(), -1.0, -12.0, -0.1),
            lim_lookahead_ms=_safe_float(self.var_lim_lookahead.get(), 2.0, 0.1, 10.0),
            lim_hold_ms=_safe_float(self.var_lim_hold.get(), 18.0, 0.0, 100.0),
            lim_release_ms=_safe_float(self.var_lim_release.get(), 65.0, 5.0, 1000.0),
            lim_soft_clip=bool(self.var_lim_soft_clip.get()),
            auto_dbus=auto_dbus,
            record_local=bool(self.var_record.get()),
            record_path=self.var_rec_path.get().strip() or "broadcast_netbsd.opus",
            song_title=self.var_title.get().strip() or "Artista - Titolo Brano",
            eco_low_cpu=bool(self.var_eco_mode.get()),
        )

        _, _, eff_br = effective_output_params(cfg_obj)
        cfg_obj.bitrate_kbps = eff_br
        return cfg_obj

    def _apply_broadcast_config_to_vars(self, cfg: BroadcastConfig):

        self._suppress_manual_tier_reset = True
        try:
            self.var_dev.set(cfg.audio_dev)
            self.var_rate.set(str(cfg.sample_rate))
            self.var_channels.set(str(cfg.channels))
            self.var_codec.set(cfg.codec)
            self.var_active_tier.set(cfg.active_tx_tier)
            self.var_opus_mode.set(cfg.opus_mode)
            self.var_opus_bitrate.set(str(cfg.opus_bitrate_kbps))
            self.var_opus_frame.set(str(cfg.opus_frame_ms))
            self.var_opus_comp.set(str(cfg.opus_complexity))
            self.var_opus_ch.set(str(cfg.opus_channels))
            self.var_vorbis_mode.set(cfg.vorbis_mode)
            self.var_vorbis_q.set(f"{cfg.vorbis_q:.1f}")
            self.var_vorbis_bitrate.set(str(cfg.vorbis_bitrate_kbps))
            self.var_vorbis_ch.set(str(cfg.vorbis_channels))
            self.var_aac_profile.set(cfg.aac_profile)
            self.var_aac_rate_mode.set(cfg.aac_rate_mode)
            self.var_aac_bitrate.set(str(getattr(cfg, "aac_bitrate_kbps", cfg.bitrate_kbps)))
            self.var_aac_vbr_q.set(str(cfg.aac_vbr_q))
            self.var_aac_stereo.set(cfg.aac_stereo_mode)
            self.var_mp3_mode.set(cfg.mp3_mode)
            self.var_mp3_bitrate.set(str(cfg.mp3_bitrate_kbps))
            self.var_mp3_vbr_q.set(str(cfg.mp3_vbr_q))
            self.var_mp3_stereo.set(cfg.mp3_stereo_mode)
            self.var_mp3_enc_q.set(cfg.mp3_enc_quality)
            self.var_flac_level.set(str(cfg.flac_level))
            self.var_flac_rate.set(str(cfg.flac_rate))
            self.var_flac_ch.set(str(cfg.flac_channels))
            self.var_wav_fmt.set(cfg.wav_sample_fmt)
            self.var_wav_rate.set(str(cfg.wav_rate))
            self.var_wav_ch.set(str(cfg.wav_channels))
            self.var_res_bypass.set(cfg.resample_disable)
            self.var_res_precision.set(str(cfg.resample_precision))
            self.var_res_phase.set(cfg.resample_phase)
            self.var_res_cutoff.set(f"{cfg.resample_cutoff:.2f}")
            self.var_dither_method.set(cfg.dither_method)
            self.var_kernel_blk_ms.set(str(cfg.kernel_blk_ms))
            self.var_pad_dev.set(cfg.pad_device)
            self.var_capture_backend.set("jack" if HAL.uses_system_jack_daemon() else cfg.capture_backend)
            self.var_clock_source.set(getattr(cfg, "clock_source", "audio"))
            self.var_jack_client.set(cfg.jack_client_name)
            self.var_jack_driver.set(cfg.jack_driver)
            self.var_jack_device.set(cfg.jack_device)
            self.var_jack_period.set(str(cfg.jack_period))
            self.var_jack_nperiods.set(str(cfg.jack_nperiods))
            self.var_jack_realtime.set(cfg.jack_realtime)
            self.var_jack_auto_src.set(cfg.jack_auto_connect_source)
            sel_pl = getattr(cfg, "selected_player", "Strawberry")
            self.var_selected_player.set(sel_pl if sel_pl in PLAYER_PROFILES else "Strawberry")
            self.var_jack_src_pattern.set(cfg.jack_source_pattern)
            self.var_jack_local_mon.set(cfg.jack_local_monitor)
            self.var_jack_mon_post_master.set(False)
            self.var_jack_mon_target.set(cfg.jack_monitor_target)
            self.var_lim_enable.set(bool(getattr(cfg, "lim_enable", True)))
            self.var_lim_route_music.set(bool(getattr(cfg, "lim_route_music", False)))
            self.var_lim_route_jingle.set(bool(getattr(cfg, "lim_route_jingle", False)))
            self.var_lim_route_voice.set(bool(getattr(cfg, "lim_route_voice", True)))
            self.var_lim_drive.set(f"{float(getattr(cfg, 'lim_drive_db', 0.0)):.1f}")
            self.var_lim_thresh.set(f"{float(getattr(cfg, 'lim_threshold_db', -1.5)):.1f}")
            self.var_lim_ceiling.set(f"{float(getattr(cfg, 'lim_ceiling_db', -1.0)):.1f}")
            self.var_lim_lookahead.set(f"{float(getattr(cfg, 'lim_lookahead_ms', 2.0)):.1f}")
            self.var_lim_hold.set(f"{float(getattr(cfg, 'lim_hold_ms', 18.0)):.0f}")
            self.var_lim_release.set(f"{float(getattr(cfg, 'lim_release_ms', 65.0)):.0f}")
            self.var_lim_soft_clip.set(bool(getattr(cfg, "lim_soft_clip", True)))
            self.var_auto_dbus.set(cfg.auto_dbus)
            self.var_record.set(cfg.record_local)
            self.var_rec_path.set(cfg.record_path)
            self.var_title.set(cfg.song_title)
            self.var_eco_mode.set(getattr(cfg, "eco_low_cpu", True))
        finally:

            self._suppress_manual_tier_reset = False

    def _on_ssl_toggled(self):
        ssl_on = bool(self.var_use_ssl.get())
        cur_p = self.var_port.get().strip()
        if ssl_on and cur_p == "8000":
            self.var_port.set("8443")
        elif not ssl_on and cur_p == "8443":
            self.var_port.set("8000")
        if hasattr(self, "chk_ssl_verify"):
            self.chk_ssl_verify.config(state="normal" if ssl_on else "disabled")

    def _apply_server_config_to_vars(self, srv: ServerConfig):
        self.var_proto.set(srv.proto)
        self.var_host.set(srv.host)
        self.var_port.set(str(srv.port))
        self.var_mount.set(srv.mount)
        self.var_user.set(srv.user)
        self.var_pass.set(srv.password)
        self.var_srv_name.set(srv.name)
        self.var_srv_desc.set(getattr(srv, "description", "SonoBeam Broadcast Stream"))
        self.var_srv_genre.set(srv.genre)
        self.var_srv_url.set(srv.url or "https://netbsd.org")
        self.var_use_ssl.set(bool(getattr(srv, "use_ssl", False)))
        self.var_ssl_verify.set(bool(getattr(srv, "ssl_verify", True)))
        if hasattr(self, "chk_ssl_verify"):
            self.chk_ssl_verify.config(state="normal" if self.var_use_ssl.get() else "disabled")

    def _load_saved_startup_config(self):
        loaded = load_full_config(CONFIG_PATH)
        if loaded is not None:
            srv, cfg = loaded
            self._apply_server_config_to_vars(srv)
            self._apply_broadcast_config_to_vars(cfg)
            clk_src = getattr(cfg, "clock_source", "audio")
            sr_snap = int(cfg.sample_rate)
            if clk_src == "system" and not HAL.uses_system_jack_daemon():
                self.var_jack_driver.set("dummy")
                self.var_capture_backend.set("jack")
                if not is_jack_running():
                    per = _safe_int(self.var_jack_period.get(), 1024, 64, 8192)
                    nper = _safe_int(self.var_jack_nperiods.get(), 2, 2, 8)
                    rt_mode = bool(self.var_jack_realtime.get())
                    proc, _ = start_jack_server(
                        driver="dummy",
                        sample_rate=sr_snap,
                        period=per,
                        nperiods=nper,
                        device=HAL.default_device,
                        realtime=rt_mode,
                    )
                    if proc is not None:
                        self.jack_server_proc = proc
                    from sonobeam_jack import ensure_persistent_jack_hub
                    ensure_persistent_jack_hub("SonoBeam_Hub")

            ok, msg = HAL.apply_clock_source(clk_src, sr_snap)
            if hasattr(self, "lbl_clock_status"):
                self.lbl_clock_status.config(text=msg, fg="#007700" if ok else "#885500")
            if clk_src == "system":
                def _reassert_system_clock():
                    if (self.var_clock_source.get() or "audio").strip().lower() == "system":
                        if HAL.uses_system_jack_daemon():
                            HAL.apply_clock_source("system", sr_snap)
                        if is_jack_running():
                            sync_jack_routing(self._build_broadcast_config(), force=True)
                        self._probe_jack_async(force=True)
                        self._refresh_leds_and_ui()

                try:
                    self.root.after(350, _reassert_system_clock)
                except RuntimeError:
                    pass

        try:
            if not is_voice_lock_alive():
                from sonobeam_jack import update_hub_voice_ctrl
                no_hw_clock = ((self.var_clock_source.get() or "audio").strip().lower() == "system")
                update_hub_voice_ctrl(
                    mic_actives=[False, False, False, False],
                    mic_off_airs=[False, False, False, False],
                    mic_is_minus=[False, False, False, False],
                    mic_gains_lin=[1.0, 1.0, 1.0, 1.0],
                    global_off_air=no_hw_clock,
                    duck_enable=False,
                    duck_thresh_lin=0.03981,
                    duck_range_lin=0.25119,
                    duck_att_coeff=0.001,
                    duck_rel_coeff=0.00005,
                    monitor_enable=bool(self.var_jack_local_mon.get()) and not no_hw_clock,
                    monitor_exclude_voice=True,
                )
        except Exception:
            pass


        self._push_limiter_to_hub()
        if is_jack_running():
            sync_jack_routing(self._build_broadcast_config(), force=True)

    def _save_all_config(self):
        try:
            srv = self._build_server_config()
            cfg = self._build_broadcast_config()
            save_full_config(srv, cfg, CONFIG_PATH)
            self._refresh_leds_and_ui()
            messagebox.showinfo("Salvataggio Completato", f"Configurazione sincronizzata in:\n{CONFIG_PATH}")
        except Exception as exc:
            messagebox.showerror("Errore Salvataggio", f"Impossibile salvare la configurazione:\n{exc}")

    def _save_as_backup(self):
        try:
            srv = self._build_server_config()
            cfg = self._build_broadcast_config()
            save_full_config(srv, cfg, BACKUP_PATH)
            self._refresh_leds_and_ui()
            messagebox.showinfo("Backup Aggiornato", f"Configurazione salvata come backup in:\n{BACKUP_PATH}")
        except Exception as exc:
            messagebox.showerror("Errore Backup", f"Impossibile aggiornare il backup:\n{exc}")

    def _restore_backup(self):
        try:
            srv, cfg, found = restore_config_from_backup()
            self._apply_server_config_to_vars(srv)
            self._apply_broadcast_config_to_vars(cfg)
            self._refresh_leds_and_ui()
            if found:
                messagebox.showinfo("Ripristino", "Configurazione ripristinata dal backup (.bak)!")
            else:
                messagebox.showwarning("Avviso", "Backup non trovato. Rigenerata configurazione pulita Opus 48 kHz.")
        except Exception as exc:
            messagebox.showerror("Errore Ripristino", f"Impossibile ripristinare:\n{exc}")

    def _remove_active_config(self):
        if not messagebox.askyesno("Conferma Rimozione", f"Vuoi eliminare {CONFIG_PATH}?"):
            return
        remove_if_exists(CONFIG_PATH)
        self._refresh_leds_and_ui()
        messagebox.showinfo("Rimozione", "File sonobeam.conf attivo rimosso.")

    def save_preset(self):
        os.makedirs(PRESETS_DIR, exist_ok=True)
        path = filedialog.asksaveasfilename(
            title="Salva preset SonoBeam",
            initialdir=PRESETS_DIR,
            defaultextension=".json",
            initialfile="sonobeam_preset.json",
            filetypes=[("JSON", "*.json"), ("Tutti i file", "*.*")],
        )
        if not path:
            return
        try:
            save_full_config(self._build_server_config(), self._build_broadcast_config(), path)
            with self.state_lock:
                self.status_text = f"Preset salvato: {os.path.basename(path)}"
        except OSError as exc:
            with self.state_lock:
                self.status_text = f"Errore salvataggio preset: {exc}"

    def load_preset(self):
        os.makedirs(PRESETS_DIR, exist_ok=True)
        path = filedialog.askopenfilename(
            title="Carica preset SonoBeam",
            initialdir=PRESETS_DIR,
            filetypes=[("JSON", "*.json"), ("Tutti i file", "*.*")],
        )
        if not path:
            return
        loaded = load_full_config(path)
        if loaded is not None:
            srv, cfg = loaded
            self._apply_server_config_to_vars(srv)
            self._apply_broadcast_config_to_vars(cfg)
            self._refresh_leds_and_ui()
            with self.state_lock:
                self.status_text = f"Preset caricato: {os.path.basename(path)}"
        else:
            with self.state_lock:
                self.status_text = "Errore caricamento preset"

    def send_title_now(self):
        new_title = self.var_title.get().strip()
        if not new_title:
            return
        with self.state_lock:
            self._manual_title_gen = getattr(self, "_manual_title_gen", 0) + 1
            self._manual_override_active = True
            self._reset_dbus_baseline = True
            if self.active_sender is not None:
                self.pending_title = new_title

    def _validate_server_fields(self) -> bool:
        host_sel = self.var_host.get().strip()
        if not host_sel:
            messagebox.showerror("Parametro Mancante", "Inserisci l'indirizzo Host o IP del server di streaming.")
            return False
        try:
            port_val = int(self.var_port.get().strip())
            if not (1 <= port_val <= 65535):
                raise ValueError
        except ValueError:
            messagebox.showerror("Porta Non Valida", "La porta del server deve essere un numero compreso tra 1 e 65535.")
            return False

        proto_sel = self.var_proto.get().strip().lower()
        codec_sel = self.var_codec.get().strip().lower()
        if proto_sel == "shoutcast" and codec_sel != "mp3":
            messagebox.showerror(
                "Combinazione Non Supportata",
                f"Il protocollo Shoutcast ICY supporta solo il codec MP3 (rilevato: {codec_sel.upper()}).\n\n"
                "Seleziona Icecast per trasmettere in Opus/Vorbis/AAC/FLAC/WAV oppure imposta MP3.",
            )
            return False
        return True

    def toggle_server_connection(self):
        if not self.server_connected:
            if not self._validate_server_fields():
                return
            self.btn_connect_srv.configure(state="disabled", text="CONNESSIONE...")
            with self.state_lock:
                self.conn_detail_text = "Connessione..."
            srv = self._build_server_config()
            cfg = self._build_broadcast_config()

            def _connect_worker():
                sender = BroadcastSender(srv, cfg)
                ok = sender.ensure_connected(force=True)
                err = sender.last_conn_error or "Connessione rifiutata o timeout"

                def _finish():
                    self.btn_connect_srv.configure(state="normal")
                    if not ok:
                        sender.close()
                        self.server_connected = False
                        self.btn_connect_srv.configure(text="CONNETTI", bg="#0055aa")
                        with self.state_lock:
                            self.connected_flag = False
                            self.conn_detail_text = f"Errore: {err}"
                            self.status_text = f"ERRORE SERVER: {err}"
                        messagebox.showerror("Connessione Server Fallita", f"Impossibile collegarsi al server:\n\n{err}")
                        return

                    with self.state_lock:
                        old_s = self.active_sender
                        self.active_sender = sender
                        self.connected_flag = True
                        self.conn_detail_text = "Connesso in attesa"
                        self.status_text = f"CONNESSO IN ATTESA [{srv.proto.upper()}] {srv.host}:{srv.port}{srv.mount}"
                    if old_s is not None and old_s is not sender:
                        old_s.close()

                    self.server_connected = True
                    self.btn_connect_srv.configure(text="DISCONNETTI", bg="#b45309")
                    self._start_keepalive_worker(sender)

                try:
                    self.root.after(0, _finish)
                except RuntimeError:
                    sender.close()

            threading.Thread(target=_connect_worker, daemon=True).start()
        else:
            if self.streaming:
                self.toggle_stream()
            self.conn_stop_event.set()
            self.server_connected = False
            with self.state_lock:
                cur_sender = self.active_sender
                self.active_sender = None
                self.connected_flag = False
                self.conn_detail_text = "Disconnesso"
                self.status_text = "Disconnesso (Standby)"
            if cur_sender is not None:
                cur_sender.close()
            self.btn_connect_srv.configure(text="CONNETTI", bg="#0055aa")

    def _start_keepalive_worker(self, sender: BroadcastSender):
        self.conn_stop_event.set()
        self.conn_stop_event = threading.Event()
        ev = self.conn_stop_event
        self.conn_worker_thread = threading.Thread(
            target=self._keepalive_loop, args=(sender, ev), daemon=True
        )
        self.conn_worker_thread.start()

    def _keepalive_loop(self, sender: BroadcastSender, stop_ev: threading.Event):
        sil_proc = build_silence_keepalive_pipeline(sender.cfg)
        q_bytes = 0
        last_ping = time.monotonic()
        try:
            while not stop_ev.is_set() and not self.streaming:
                if sil_proc is not None and sil_proc.poll() is not None:
                    stop_encoder_process(sil_proc, timeout=0.5)
                    sil_proc = build_silence_keepalive_pipeline(sender.cfg)

                watch_fds = [sil_proc.stdout] if (sil_proc is not None and sil_proc.stdout is not None) else []
                if watch_fds:
                    rlist, _, _ = select.select(watch_fds, [], [], 0.25)
                    if self.streaming or stop_ev.is_set():
                        break
                    if sil_proc is not None and sil_proc.stdout in rlist:
                        try:
                            chunk = os.read(sil_proc.stdout.fileno(), 8192)
                        except (BlockingIOError, OSError):
                            chunk = b""
                        if chunk:
                            alive, q_bytes = sender.send_buffered(chunk)
                        else:
                            alive = sender.is_connected()
                    else:
                        alive = sender.is_connected()
                        if q_bytes > 0:
                            alive, q_bytes = sender.flush()
                else:
                    if stop_ev.wait(timeout=1.0):
                        break
                    alive = sender.send_keepalive()

                now = time.monotonic()
                if alive and (now - last_ping >= 2.0):
                    last_ping = now
                    alive = sender.send_keepalive()

                if not alive or sender.is_encoder_restart_pending():
                    err_txt = sender.last_conn_error or "Connessione caduta"
                    with self.state_lock:
                        if self.active_sender is sender:
                            self.active_sender = None
                        self.connected_flag = False
                        self.conn_detail_text = f"Caduta: {err_txt}"
                        self.status_text = f"DISCONNESSO: {err_txt}"

                    def _on_drop():
                        if not self.streaming:
                            self.server_connected = False
                            self.btn_connect_srv.configure(text="CONNETTI", bg="#0055aa")

                    try:
                        self.root.after(0, _on_drop)
                    except RuntimeError:
                        pass
                    break

                with self.state_lock:
                    if not self.streaming:
                        self.connected_flag = True
                        self.conn_detail_text = "Connesso in attesa (Silenzio TX attivo)"
        finally:
            if sil_proc is not None:
                stop_encoder_process(sil_proc, timeout=0.5)

    def toggle_stream(self):
        if not self.streaming:
            if not self._validate_server_fields():
                return

            prev_thread = self.worker_thread
            if prev_thread is not None and prev_thread.is_alive():
                self.stop_event.set()
                with self.state_lock:
                    old_enc = self.active_enc_proc
                if old_enc is not None:
                    stop_encoder_process(old_enc, timeout=0.5)
                with self.state_lock:
                    self.status_text = "Chiusura sessione precedente..."
                self.root.after(150, self.toggle_stream)
                return

            self.conn_stop_event.set()
            self.stop_event = threading.Event()
            ev = self.stop_event
            self.streaming = True
            self.btn_toggle.configure(text="FERMA STREAM", bg="#cc0000")
            self.worker_thread = threading.Thread(target=self._stream_loop, args=(ev,), daemon=True)
            self.worker_thread.start()
        else:
            self.stop_event.set()
            with self.state_lock:
                cur_sender = self.active_sender
                cur_enc = self.active_enc_proc
            if cur_enc is not None:
                threading.Thread(
                    target=stop_encoder_process, args=(cur_enc, 0.5), daemon=True
                ).start()
            self.streaming = False
            self.btn_toggle.configure(text="AVVIA STREAM", bg="#007700")
            if self.server_connected and cur_sender is not None and cur_sender.is_connected():
                with self.state_lock:
                    self.connected_flag = True
                    self.conn_detail_text = "Connesso in attesa"
                    self.status_text = "Stream fermato — Server connesso in attesa"
                self._start_keepalive_worker(cur_sender)
            else:
                if cur_sender is not None:
                    threading.Thread(target=cur_sender.close, daemon=True).start()
                self.server_connected = False
                with self.state_lock:
                    self.active_sender = None
                    self.connected_flag = False
                    self.conn_detail_text = "Disconnesso"
                    self.status_text = "Fermato (Standby)"
                self.btn_connect_srv.configure(text="CONNETTI", bg="#0055aa")

    def _stream_loop(self, stop_ev: threading.Event):
        srv = self._build_server_config()
        cfg = self._build_broadcast_config()

        with self.state_lock:
            existing_sender = self.active_sender if (self.server_connected and self.active_sender is not None) else None

        if existing_sender is not None:
            sender = existing_sender
            sender.srv = srv
            sender.cfg = cfg
            connected = sender.prepare_for_stream_start()
        else:
            sender = BroadcastSender(srv, cfg)
            with self.state_lock:
                self.active_sender = sender
            connected = sender.ensure_connected(force=True)

        if connected and not self.server_connected:
            self.server_connected = True
            try:
                self.root.after(0, lambda: self.btn_connect_srv.configure(text="DISCONNETTI", bg="#b45309"))
            except RuntimeError:
                pass

        def _open_rec_segment(base_path: str, part_idx: int):
            if not cfg.record_local or not base_path:
                return None
            stem, ext = os.path.splitext(base_path)
            target = base_path if (part_idx == 0 and not os.path.exists(base_path)) else f"{stem}_{time.strftime('%Y%m%d_%H%M%S')}_part{part_idx}{ext}"

            try:
                return open(target, "wb")
            except OSError:
                return None

        use_jack = (cfg.capture_backend.lower() == "jack")
        rec_part = 0
        rec_fp = _open_rec_segment(cfg.record_path, rec_part)
        enc_proc, src_tag = build_ffmpeg_pipeline(srv, cfg)
        with self.state_lock:
            self.active_enc_proc = enc_proc
        if use_jack and enc_proc is not None:
            time.sleep(0.15)
            sync_jack_routing(cfg)

        local_vu = VuMeterState()
        q_bytes = 0
        stderr_buf = ""
        last_ffmpeg_err = ""
        enc_backoff_sec = 0.25
        next_enc_retry = 0.0
        enc_produced_data = False
        qual_desc = effective_quality_summary(srv, cfg)
        last_dbus_poll = 0.0
        last_strawberry_song = ""
        with self.state_lock:
            self._latest_dbus_song = ""
            if not getattr(self, "_manual_override_active", False):
                self._manual_override_active = False
        last_jack_route = time.monotonic()
        last_fallback_probe = time.monotonic()
        self._voice_was_active = is_voice_lock_alive()
        stream_event_bus = SonoBeamEventBus("gui_stream")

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
            while not stop_ev.is_set():
                now = time.monotonic()
                if enc_proc is not None and "[TEST 440Hz" in src_tag and (now - last_fallback_probe >= 2.0):
                    last_fallback_probe = now
                    source_ready = False
                    if use_jack:
                        source_ready = is_jack_running()
                        if source_ready and get_jack_sample_rate() is not None:
                            cfg.sample_rate = get_jack_sample_rate()
                    else:
                        source_ready = HAL.is_device_available(cfg.audio_dev)

                    if source_ready:
                        stop_encoder_process(enc_proc)
                        enc_proc = None
                        with self.state_lock:
                            self.active_enc_proc = None
                        stderr_buf = ""
                        next_enc_retry = 0.0
                        _rotate_rec_segment()

                if use_jack and "[TEST 440Hz" not in src_tag:
                    ev_list = stream_event_bus.drain_events()
                    if ev_list:
                        voice_alive = is_voice_lock_alive()
                        if getattr(self, "_voice_was_active", False) and not voice_alive:
                            reloaded = load_full_config(CONFIG_PATH)
                            if reloaded is not None:
                                mon_disk = bool(reloaded[1].jack_local_monitor)
                                with self.state_lock:
                                    self.live_jack_local_mon = mon_disk
                                cfg.jack_local_monitor = mon_disk
                        self._voice_was_active = voice_alive
                        with self.state_lock:
                            cfg.clock_source = self.live_clock_source
                            cfg.jack_auto_connect_source = self.live_jack_auto_src
                            cfg.jack_source_pattern = self.live_jack_src_pattern or cfg.jack_source_pattern
                            cfg.jack_local_monitor = self.live_jack_local_mon
                            cfg.jack_monitor_target = self.live_jack_mon_target or cfg.jack_monitor_target
                        sync_jack_routing(cfg, force=True)
                    else:
                        from sonobeam_jack import get_native_jack_graph_epoch
                        cur_ep = get_native_jack_graph_epoch()
                        if (
                            cur_ep > 0
                            and cur_ep != getattr(self, "_last_stream_jack_epoch", -1)
                            and (now - getattr(self, "_last_stream_jack_route_at", 0.0) >= 0.40)
                        ):
                            self._last_stream_jack_epoch = cur_ep
                            self._last_stream_jack_route_at = now
                            with self.state_lock:
                                cfg.clock_source = self.live_clock_source
                                cfg.jack_auto_connect_source = self.live_jack_auto_src
                                cfg.jack_source_pattern = self.live_jack_src_pattern or cfg.jack_source_pattern
                                cfg.jack_local_monitor = self.live_jack_local_mon
                                cfg.jack_monitor_target = self.live_jack_mon_target or cfg.jack_monitor_target
                            sync_jack_routing(cfg, force=True)

                if sender.consume_encoder_restart():
                    if enc_proc is not None:
                        stop_encoder_process(enc_proc)
                        enc_proc = None
                        with self.state_lock:
                            self.active_enc_proc = None
                    stderr_buf = ""
                    next_enc_retry = 0.0
                    _rotate_rec_segment()

                if enc_proc is not None and enc_proc.poll() is not None:
                    stop_encoder_process(enc_proc)
                    if enc_proc.stderr is not None:

                        try:
                            rem_err = os.read(enc_proc.stderr.fileno(), 16384)
                            if rem_err:
                                stderr_buf += rem_err.decode("utf-8", errors="ignore")
                                for ln in re.split(r"[\r\n]+", stderr_buf):
                                    if not parse_ebur128_stderr_line(local_vu, ln):
                                        err_msg = extract_ffmpeg_error_line(ln)
                                        if err_msg:
                                            last_ffmpeg_err = err_msg[:80]
                                stderr_buf = ""
                        except (BlockingIOError, OSError):
                            pass
                    if not enc_produced_data:
                        next_enc_retry = now + enc_backoff_sec
                        enc_backoff_sec = min(4.0, enc_backoff_sec * 1.5)
                    else:
                        _rotate_rec_segment()
                    enc_proc = None
                    with self.state_lock:
                        self.active_enc_proc = None

                if enc_proc is None and now >= next_enc_retry:
                    if sender.requires_stream_header() and not sender.ensure_connected():
                        time.sleep(0.05)
                        continue
                    enc_proc, src_tag = build_ffmpeg_pipeline(srv, cfg)
                    with self.state_lock:
                        self.active_enc_proc = enc_proc
                    stderr_buf = ""
                    enc_produced_data = False
                    if enc_proc is None:
                        last_ffmpeg_err = "Binario ffmpeg6/ffmpeg assente"
                        next_enc_retry = now + enc_backoff_sec
                        enc_backoff_sec = min(4.0, enc_backoff_sec * 1.5)
                    elif use_jack:
                        time.sleep(0.15)
                        sync_jack_routing(cfg)

                with self.state_lock:
                    auto_dbus = self.live_auto_dbus
                    if getattr(self, "_reset_dbus_baseline", False):
                        last_strawberry_song = ""
                        self._reset_dbus_baseline = False

                can_poll_dbus = False
                with self.state_lock:
                    if auto_dbus and (now - last_dbus_poll >= 1.5) and not getattr(self, "_dbus_busy", False):
                        last_dbus_poll = now
                        self._dbus_busy = True
                        can_poll_dbus = True
                        prev_track_snapshot = last_strawberry_song
                        gen_snapshot = getattr(self, "_manual_title_gen", 0)

                if can_poll_dbus:
                    with self.state_lock:
                        sel_pl_snap = self.live_selected_player

                    def _bg_dbus(prev=prev_track_snapshot, gen_at_start=gen_snapshot, session_stop=stop_ev, sel_pl=sel_pl_snap):
                        try:
                            song = poll_strawberry_dbus(prev, sel_pl)
                            if song and not session_stop.is_set():
                                with self.state_lock:
                                    if session_stop.is_set():
                                        return
                                    self._latest_dbus_song = song
                                    cur_gen = getattr(self, "_manual_title_gen", 0)
                                    if cur_gen != gen_at_start or (self._manual_override_active and not prev):
                                        self._sync_baseline_only = song
                                    else:
                                        self._manual_override_active = False
                                        self.pending_title = song
                                        try:
                                            self.root.after(0, lambda t=song: self.var_title.set(t))
                                        except RuntimeError:
                                            pass
                        finally:
                            with self.state_lock:
                                self._dbus_busy = False
                    threading.Thread(target=_bg_dbus, daemon=True).start()

                title_to_push = None
                with self.state_lock:
                    baseline = getattr(self, "_sync_baseline_only", "")
                    if baseline:
                        last_strawberry_song = baseline
                        self._sync_baseline_only = ""
                    if self.pending_title:
                        title_to_push = self.pending_title
                        if getattr(self, "_latest_dbus_song", "") == title_to_push:
                            last_strawberry_song = title_to_push
                        self.pending_title = None

                if title_to_push and sender.is_connected():
                    sender.update_song_title(title_to_push)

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
                                    if not parse_ebur128_stderr_line(local_vu, ln):
                                        err_msg = extract_ffmpeg_error_line(ln)
                                        if err_msg:
                                            last_ffmpeg_err = err_msg[:80]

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

                connected = sender.is_connected()
                with self.state_lock:
                    self.vu.rms_db = list(local_vu.rms_db)
                    self.vu.peak_db = list(local_vu.peak_db)
                    self.vu.peak_hold_db = list(local_vu.peak_hold_db)
                    self.vu.hold_until = list(local_vu.hold_until)
                    self.vu.momentary_lufs = local_vu.momentary_lufs
                    self.vu.integrated_lufs = local_vu.integrated_lufs
                    self.connected_flag = connected and not bool(last_ffmpeg_err)
                    buf_info = f" [Buf {q_bytes // 1024}KB]" if q_bytes > 0 else ""
                    rec_info = f" [REC part {rec_part}]" if (rec_fp is not None and rec_part > 0) else ""
                    if last_ffmpeg_err:
                        self.status_text = f"ERRORE ENCODER: {last_ffmpeg_err}"
                    elif sender.last_conn_error:
                        self.status_text = f"ERRORE SERVER: {sender.last_conn_error}"
                    else:
                        self.status_text = (
                            f"ON AIR [{srv.proto.upper()}] {srv.name} — {qual_desc}{src_tag}{rec_info}{buf_info}"
                            if connected
                            else f"RECONNECTING [{srv.proto.upper()}] {srv.name} — {qual_desc}{src_tag}{rec_info}{buf_info}"
                        )

        finally:
            stream_event_bus.close()
            if enc_proc:
                stop_encoder_process(enc_proc)
                enc_proc = None

            if rec_fp:
                try:
                    rec_fp.close()
                except OSError:
                    pass
            keep_alive_after = bool(self.server_connected) and sender.is_connected()
            with self.state_lock:
                self.active_enc_proc = None
                if keep_alive_after:
                    self.connected_flag = True
                    self.conn_detail_text = "Connesso in attesa"
                    self.status_text = "Stream fermato — Server connesso in attesa"
                else:
                    if self.active_sender is sender:
                        self.active_sender = None
                    self.connected_flag = False
                    self.conn_detail_text = "Disconnesso"
                    self.status_text = "Fermato (Standby)"
            if not keep_alive_after:
                sender.close()

    def _poll_ui(self):
        auto_dbus = bool(self.var_auto_dbus.get())
        j_auto_src = bool(self.var_jack_auto_src.get())
        j_src_pat = self.var_jack_src_pattern.get().strip()
        j_mon_tgt = self.var_jack_mon_target.get().strip()

        ui_events = self._ui_event_bus.drain_events()
        if ui_events and not getattr(self, "_ui_reload_busy", False):
            self._ui_reload_busy = True

            def _reload_mon_bg():
                try:
                    disk_mon = None
                    disk_pm = None
                    if os.path.exists(CONFIG_PATH):
                        with config_file_lock():
                            with open(CONFIG_PATH, "r", encoding="utf-8") as fp:
                                brd_disk = json.load(fp).get("broadcast", {})
                        if isinstance(brd_disk, dict):
                            disk_mon = bool(brd_disk.get("jack_local_monitor", False))
                            disk_pm = bool(brd_disk.get("jack_monitor_post_master", False))

                    if disk_mon is not None and disk_pm is not None:
                        def _apply_mon(m_val=disk_mon, pm_val=disk_pm):
                            changed = False
                            if bool(self.var_jack_local_mon.get()) != m_val:
                                self.var_jack_local_mon.set(m_val)
                                changed = True
                            if bool(self.var_jack_mon_post_master.get()) != pm_val:
                                self.var_jack_mon_post_master.set(pm_val)
                                changed = True
                            if changed:
                                self._refresh_leds_and_ui()

                        try:
                            self.root.after(0, _apply_mon)
                        except RuntimeError:
                            pass
                except Exception:
                    pass
                finally:
                    self._ui_reload_busy = False

            threading.Thread(target=_reload_mon_bg, daemon=True).start()

        j_local_mon = bool(self.var_jack_local_mon.get())

        with self.state_lock:
            self.live_auto_dbus = auto_dbus
            self.live_selected_player = self.var_selected_player.get().strip() or "Strawberry"
            self.live_clock_source = (self.var_clock_source.get() or "audio").strip().lower()
            self.live_jack_auto_src = j_auto_src
            self.live_jack_src_pattern = j_src_pat
            self.live_jack_local_mon = j_local_mon
            self.live_jack_mon_target = j_mon_tgt

            rms_l, rms_r = self.vu.rms_db[0], self.vu.rms_db[1]
            pk_l, pk_r = self.vu.peak_hold_db[0], self.vu.peak_hold_db[1]
            m_lufs = self.vu.momentary_lufs
            i_lufs = self.vu.integrated_lufs
            st_txt = self.status_text
            conn = self.connected_flag

        eco_on = bool(self.var_eco_mode.get())
        is_mono = (self.var_channels.get() == "1")
        is_jack_be = (self.var_capture_backend.get().lower() == "jack")
        if is_jack_be and not self.streaming and not getattr(self, "_idle_route_busy", False):
            from sonobeam_jack import ensure_persistent_jack_hub, get_native_jack_graph_epoch, query_native_jack_graph
            now_idle = time.monotonic()
            need_ensure = (now_idle - getattr(self, "_last_idle_hub_ensure", 0.0) >= 1.5)
            cur_ep = get_native_jack_graph_epoch()
            need_route = (cur_ep > 0 and cur_ep != getattr(self, "_last_idle_jack_epoch", -1))
            if need_ensure or need_route:
                self._idle_route_busy = True
                if need_ensure:
                    self._last_idle_hub_ensure = now_idle
                if need_route:
                    self._last_idle_jack_epoch = cur_ep
                cli_snap = self.var_jack_client.get().strip() or "SonoBeam_Capture"
                clk_snap = (self.var_clock_source.get() or "audio").strip().lower()

                def _idle_jack_worker(
                    do_ens=need_ensure,
                    do_rt=need_route,
                    auto_s=j_auto_src,
                    pat=j_src_pat,
                    mon_t=j_mon_tgt,
                    cli=cli_snap,
                    allow_hw=(clk_snap != "system"),
                ):
                    try:
                        if do_ens:
                            ensure_persistent_jack_hub("SonoBeam_Hub")
                            query_native_jack_graph()
                        if do_rt and auto_s:
                            bus_b = get_active_voice_bus_name()
                            excl = (f"{cli}:", f"{bus_b}_In:", f"{bus_b}_Out:", f"{bus_b}_Mon:", "SonoBeam_EQ_", "SonoBeam_Hub:", "SonoBeam_Virtual_Out", "SonoBeam_VoIP_", "SonoBeam_MicFeed_", "system:")
                            attach_players_to_hub_only(pat, excl, mon_t, allow_hw_monitor=allow_hw)

                    finally:

                        self._idle_route_busy = False

                threading.Thread(target=_idle_jack_worker, daemon=True).start()

        if hasattr(self, "eq_status_leds"):
            from sonobeam_jack import get_hub_eq_states
            eq_states = get_hub_eq_states()
            if eq_states != getattr(self, "_last_eq_led_states", None):
                self._last_eq_led_states = list(eq_states)
                for b_idx, (cv_e, oval_e) in self.eq_status_leds.items():
                    is_on = (0 <= b_idx < len(eq_states)) and eq_states[b_idx]
                    cv_e.itemconfig(oval_e, fill="#cc0000" if is_on else "#0284c7")

        if hasattr(self, "cv_lim_gr") and self.cv_lim_gr.winfo_exists():
            try:
                from sonobeam_jack import get_hub_limiter_gr_db
                gr_db = get_hub_limiter_gr_db() if self.var_lim_enable.get() else 0.0
                w_gr = max(120, self.cv_lim_gr.winfo_width())
                h_gr = max(16, self.cv_lim_gr.winfo_height())
                self.cv_lim_gr.delete("all")
                max_gr = 24.0
                clamped = max(-max_gr, min(0.0, gr_db))
                bar_w = int((abs(clamped) / max_gr) * w_gr)
                if bar_w > 0:
                    fill_col = "#ef4444" if clamped <= -6.0 else ("#f59e0b" if clamped <= -2.0 else "#0284c7")
                    self.cv_lim_gr.create_rectangle(w_gr - bar_w, 1, w_gr, h_gr - 1, fill=fill_col, outline="")
                for step_db in (3, 6, 12, 18):
                    tx = w_gr - int((step_db / max_gr) * w_gr)
                    self.cv_lim_gr.create_line(tx, 0, tx, h_gr, fill="#334155")
                    self.cv_lim_gr.create_text(tx - 4, h_gr // 2, text=f"-{step_db}", fill="#94a3b8", font=("Arial", 7), anchor="e")
                if not self.var_lim_enable.get():
                    self.lbl_lim_gr_info.config(
                        text="Gain Reduction: 0.0 dB (Limiter disattivato — Bypass bit-transparent)",
                        fg="#64748b",
                    )
                elif gr_db < -0.05:
                    self.lbl_lim_gr_info.config(
                        text=f"Gain Reduction: {gr_db:.1f} dB (Attenuazione attiva sulle sorgenti agganciate)",
                        fg="#d97706" if gr_db > -6.0 else "#dc2626",
                    )
                else:
                    self.lbl_lim_gr_info.config(
                        text="Gain Reduction: 0.0 dB (Nessuna riduzione attiva — segnale entro la soglia)",
                        fg="#0284c7",
                    )
            except (tk.TclError, Exception):
                pass

        if eco_on and is_jack_be:

            from sonobeam_jack import get_hub_peaks_db
            hub_ml, hub_mr, _ = get_hub_peaks_db()
            self.vu_left.draw(hub_ml, hub_ml, eco_mode=True)
            self.vu_right.draw(-96.0 if is_mono else hub_mr, -96.0 if is_mono else hub_mr, eco_mode=True)

        elif eco_on:
            self.vu_left.draw(-96.0, -96.0, eco_mode=True)
            self.vu_right.draw(-96.0, -96.0, eco_mode=True)
        else:
            self.vu_left.draw(rms_l, pk_l, eco_mode=False)
            self.vu_right.draw(-96.0 if is_mono else rms_r, -96.0 if is_mono else pk_r, eco_mode=False)

        if hasattr(self, "lbl_ebur128"):
            if eco_on and is_jack_be:
                self.lbl_ebur128.configure(
                    text="Peak Meter C Hub (0% CPU): Attivo | EBU R128 (ffmpeg): Standby",
                    fg="#0284c7",
                )
            elif eco_on:
                self.lbl_ebur128.configure(
                    text="EBU R128 (ffmpeg): Disattivato — Modalità Eco / Low-CPU attiva",
                    fg="#0284c7",
                )
            else:
                c_act = self.var_codec.get().lower()
                is_jack_be = (self.var_capture_backend.get().lower() == "jack")
                in_r = str(self.jack_sample_rate_cached or self.var_rate.get()) if is_jack_be else self.var_rate.get()
                out_r = "48000" if c_act == "opus" else (self.var_flac_rate.get() if c_act == "flac" else (self.var_wav_rate.get() if c_act == "wav" else in_r))
                rate_diff = (in_r != out_r)
                soxr_active = rate_diff or (not self.var_res_bypass.get())
                is_s24 = (c_act == "wav" and self.var_wav_fmt.get() == "pcm_s24le") or (c_act == "flac" and is_jack_be)
                is_int_lossless = (c_act == "flac") or (c_act == "wav" and self.var_wav_fmt.get() != "pcm_f32le")
                reduces_bits = is_jack_be and is_int_lossless
                dith_active = (
                    (self.var_dither_method.get() != "none")
                    and is_int_lossless
                    and (is_jack_be or not is_s24)
                    and (rate_diff or reduces_bits)
                )
                if soxr_active and dith_active:
                    path_tag = "DSP SoXR + Dither Active"
                elif soxr_active:
                    path_tag = "DSP SoXR Active" if not rate_diff else "DSP SoXR Resample"
                elif dith_active:
                    path_tag = "Bit-Depth Dither Active"
                elif reduces_bits:
                    path_tag = "Bit-Depth Convert (24-bit)" if is_s24 else "Bit-Depth Convert (16-bit)"
                else:
                    path_tag = "Bit-Transparent Bypass"

                self.lbl_ebur128.configure(
                    text=f"EBU R128 (ffmpeg): Momentary {m_lufs:5.1f} LUFS | Integrated {i_lufs:5.1f} LUFS | {path_tag}",
                    fg="#d97706",
                )

        with self.state_lock:
            cur_s = self.active_sender
            c_det = self.conn_detail_text
        real_sock_up = bool(cur_s is not None and cur_s.is_connected())

        if hasattr(self, "cv_conn_leds"):
            if self.streaming and real_sock_up and conn:
                # VERDE: Connesso e ON AIR
                self.cv_conn_leds.itemconfig(self.led_conn_red, fill="#444444")
                self.cv_conn_leds.itemconfig(self.led_conn_yellow, fill="#444444")
                self.cv_conn_leds.itemconfig(self.led_conn_green, fill="#00e640")
                if hasattr(self, "lbl_conn_detail"):
                    self.lbl_conn_detail.configure(text="[ON AIR]", fg="#007700")
            elif real_sock_up:
                # GIALLO: Connesso in attesa (Keep-Alive)
                self.cv_conn_leds.itemconfig(self.led_conn_red, fill="#444444")
                self.cv_conn_leds.itemconfig(self.led_conn_yellow, fill="#ffcc00")
                self.cv_conn_leds.itemconfig(self.led_conn_green, fill="#444444")
                if hasattr(self, "lbl_conn_detail"):
                    self.lbl_conn_detail.configure(text=f"[{c_det}]", fg="#b45309")
            else:
                # ROSSO: Disconnesso
                self.cv_conn_leds.itemconfig(self.led_conn_red, fill="#ff3333")
                self.cv_conn_leds.itemconfig(self.led_conn_yellow, fill="#444444")
                self.cv_conn_leds.itemconfig(self.led_conn_green, fill="#444444")
                if hasattr(self, "lbl_conn_detail"):
                    self.lbl_conn_detail.configure(text=f"[{c_det}]", fg="#cc0000")

        self.lbl_status.configure(
            text=f"Stato: {st_txt}",
            fg="#007700" if (self.streaming and real_sock_up and conn) else ("#b45309" if real_sock_up else "#885500"),
        )


        if hasattr(self, "lbl_listeners"):
            now_t = time.monotonic()
            if not self.streaming:
                self.listeners_text = "Standby"
            elif (now_t - self._last_listeners_poll >= 4.0) and not self._listeners_busy:
                self._last_listeners_poll = now_t
                self._listeners_busy = True
                srv_snap = self._build_server_config()

                def _poll_listeners_bg(srv_obj: ServerConfig):
                    res_txt = "N/D"
                    try:
                        stats = fetch_server_listeners(srv_obj)
                        if stats is not None:
                            cur_l, peak_l = stats
                            res_txt = f"{cur_l} (Peak: {peak_l})" if peak_l is not None else f"{cur_l}"
                    finally:
                        def _apply_lst():
                            self.listeners_text = res_txt
                            self._listeners_busy = False
                        try:
                            self.root.after(0, _apply_lst)
                        except RuntimeError:
                            self._listeners_busy = False

                threading.Thread(target=_poll_listeners_bg, args=(srv_snap,), daemon=True).start()

            self.lbl_listeners.configure(
                text=f"Ascoltatori: {self.listeners_text}",
                fg="#2ea043" if self.streaming and self.listeners_text not in ("Standby", "N/D") else "#8b949e",
            )

        poll_ms = 100 if self.streaming else (150 if (eco_on and is_jack_be) else 300)
        self.root.after(poll_ms, self._poll_ui)

    def on_close(self):
        self._ui_event_bus.close()
        self.conn_stop_event.set()
        self.server_connected = False

        self.stop_event.set()

        with self.state_lock:
            sender = self.active_sender
            enc = self.active_enc_proc
        if sender is not None:
            sender.close()
        if enc is not None:
            stop_encoder_process(enc, timeout=1.0)
        if self.worker_thread and self.worker_thread.is_alive():
            self.worker_thread.join(timeout=1.5)
        with self.state_lock:
            enc_left = self.active_enc_proc
        if enc_left is not None:
            stop_encoder_process(enc_left, timeout=0.5)

        voice_proc = getattr(self, "voice_panel_proc", None)
        if voice_proc is not None and voice_proc.poll() is None:
            try:
                voice_proc.terminate()
                voice_proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                voice_proc.kill()
                try:
                    voice_proc.wait(timeout=0.5)
                except (subprocess.TimeoutExpired, OSError):
                    pass
            except OSError:
                pass
        self.voice_panel_proc = None

        eq_proc = getattr(self, "eq_panel_proc", None)
        if eq_proc is not None and eq_proc.poll() is None:
            try:
                eq_proc.terminate()
                eq_proc.wait(timeout=6.0)
            except subprocess.TimeoutExpired:
                eq_proc.kill()
                try:
                    eq_proc.wait(timeout=0.5)
                except (subprocess.TimeoutExpired, OSError):
                    pass
            except OSError:
                pass
        self.eq_panel_proc = None

        jingle_proc = getattr(self, "jingle_panel_proc", None)
        if jingle_proc is not None and jingle_proc.poll() is None:
            try:
                jingle_proc.terminate()
                jingle_proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                jingle_proc.kill()
                try:
                    jingle_proc.wait(timeout=0.5)
                except (subprocess.TimeoutExpired, OSError):
                    pass
            except OSError:
                pass
        self.jingle_panel_proc = None

        try:
            from SonoBeam_voice import reset_voice_defaults_and_push
            reset_voice_defaults_and_push()
        except Exception:
            pass

        from sonobeam_jack import close_native_jack_probe, stop_persistent_jack_hub

        stop_persistent_jack_hub()
        close_native_jack_probe()

        if not is_voice_lock_alive():
            stop_jack_server(self.jack_server_proc)
            self.jack_server_proc = None

        try:
            HAL.apply_clock_source("audio", _safe_int(self.var_rate.get(), 48000, 8000, 192000))
        except Exception:
            pass

        self.root.destroy()

def main():
    root = tk.Tk()
    app = SonoBeamTkApp(root)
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

