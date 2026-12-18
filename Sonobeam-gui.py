#!/usr/bin/env python3
"""
SonoBeam_gui.py - Interfaccia grafica Tkinter per SonoBeam.py su NetBSD 11.1
Tutte le opzioni di qualità e codifica sono ordinate per formato audio e ben visibili,
con connessione rinforzata (backoff, buffer limitato e riavvio sicuro encoder).
"""

import math
import os
import re
import select
import struct
import subprocess
import threading
import time
import tkinter as tk
from tkinter import filedialog, ttk

from Sonobeam import (
    BroadcastConfig,
    BroadcastSender,
    ProtocolQualityConfig,
    ServerConfig,
    VuMeterState,
    apply_gain_pcm16,
    build_ffmpeg_encoder,
    effective_quality_summary,
    update_vu_meter,
)


class StrawberryDbusReader:
    """Interroga Strawberry via D-Bus (MPRIS) per estrarre 'Artista - Titolo'."""

    DEST = "org.mpris.MediaPlayer2.strawberry"
    PATH = "/org/mpris/MediaPlayer2"
    IFACE_PROP = "org.freedesktop.DBus.Properties"
    IFACE_PLAYER = "org.mpris.MediaPlayer2.Player"

    def __init__(self):
        self._last_track = ""

    def poll_track(self) -> str | None:
        try:
            out = subprocess.check_output(
                [
                    "dbus-send",
                    "--session",
                    "--print-reply",
                    f"--dest={self.DEST}",
                    self.PATH,
                    f"{self.IFACE_PROP}.Get",
                    f"string:{self.IFACE_PLAYER}",
                    "string:Metadata",
                ],
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=1.5,
            )
        except (OSError, subprocess.SubprocessError):
            return None

        title_m = re.search(r'string "xesam:title"\s+variant\s+string "([^"]*)"', out)
        artist_m = re.search(
            r'string "xesam:artist"\s+variant\s+array\s*\[\s*string "([^"]*)"', out
        )

        title = title_m.group(1).strip() if title_m else ""
        artist = artist_m.group(1).strip() if artist_m else ""

        if artist and title:
            track = f"{artist} - {title}"
        else:
            track = title or artist

        if track and track != self._last_track:
            self._last_track = track
            return track
        return None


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
        self.draw(-96.0, -96.0)

    def draw(self, rms_db: float, peak_hold_db: float):
        self.delete("all")

        norm = min(1.0, max(0.0, (rms_db + 60.0) / 60.0))
        fill_x = int(round(norm * self.bar_w))

        green_end = int(self.bar_w * 0.70)
        yellow_end = int(self.bar_w * 0.88)

        if fill_x > 0:
            g_w = min(fill_x, green_end)
            if g_w > 0:
                self.create_rectangle(0, 2, g_w, self.bar_h - 2, fill="#2ea043", outline="")

            if fill_x > green_end:
                y_w = min(fill_x, yellow_end)
                self.create_rectangle(green_end, 2, y_w, self.bar_h - 2, fill="#d29922", outline="")

            if fill_x > yellow_end:
                self.create_rectangle(yellow_end, 2, fill_x, self.bar_h - 2, fill="#f85149", outline="")

        if peak_hold_db > -59.0:
            hold_norm = min(1.0, max(0.0, (peak_hold_db + 60.0) / 60.0))
            hold_x = int(round(hold_norm * (self.bar_w - 2)))
            self.create_line(hold_x, 1, hold_x, self.bar_h - 1, fill="#ffffff", width=2)

        txt = f"{self.label}: RMS {rms_db:5.1f} dB | PK {peak_hold_db:5.1f} dB"
        self.create_text(
            8,
            self.bar_h // 2,
            text=txt,
            anchor="w",
            fill="#f0f6fc",
            font=("TkFixedFont", 8, "bold"),
        )


class SonoBeamTkApp:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title("SonoBeam — Broadcast Studio (NetBSD 11.1)")
        self.root.configure(bg="#0d1117")
        self.root.resizable(False, False)

        self.streaming = False
        self.stop_event = threading.Event()
        self.worker_thread = None

        self.state_lock = threading.Lock()
        self.vu = VuMeterState()
        self.status_text = "Pronto (Standby)"
        self.connected_flag = False
        self.pending_title: str | None = None
        self.active_sender: BroadcastSender | None = None
        self.dbus_reader = StrawberryDbusReader()

        # Ingresso & Formato attivo
        self.var_dev = tk.StringVar(value="/dev/audio")
        self.var_codec = tk.StringVar(value="aac")
        self.var_rate = tk.StringVar(value="44100")
        self.var_channels = tk.StringVar(value="2")

        # AAC opzioni dettagliate
        self.var_aac_profile = tk.StringVar(value="aac_lc")
        self.var_aac_bitrate = tk.StringVar(value="128")
        self.var_aac_rate_mode = tk.StringVar(value="cbr")
        self.var_aac_vbr_q = tk.StringVar(value="3")
        self.var_aac_stereo = tk.StringVar(value="stereo")

        # MP3 opzioni dettagliate
        self.var_mp3_mode = tk.StringVar(value="cbr")
        self.var_mp3_bitrate = tk.StringVar(value="192")
        self.var_mp3_vbr_q = tk.StringVar(value="2")
        self.var_mp3_stereo = tk.StringVar(value="joint_stereo")
        self.var_mp3_enc_q = tk.StringVar(value="standard")

        # Vorbis opzioni dettagliate
        self.var_vorbis_mode = tk.StringVar(value="vbr")
        self.var_vorbis_q = tk.StringVar(value="5.0")
        self.var_vorbis_bitrate = tk.StringVar(value="160")
        self.var_vorbis_ch = tk.StringVar(value="2")

        # Opus opzioni dettagliate
        self.var_opus_mode = tk.StringVar(value="vbr")
        self.var_opus_bitrate = tk.StringVar(value="128")
        self.var_opus_frame = tk.StringVar(value="20")
        self.var_opus_comp = tk.StringVar(value="10")
        self.var_opus_ch = tk.StringVar(value="2")

        # FLAC opzioni dettagliate
        self.var_flac_level = tk.StringVar(value="5")
        self.var_flac_rate = tk.StringVar(value="44100")
        self.var_flac_ch = tk.StringVar(value="2")

        # WAV opzioni dettagliate
        self.var_wav_fmt = tk.StringVar(value="pcm_s16le")
        self.var_wav_rate = tk.StringVar(value="44100")
        self.var_wav_ch = tk.StringVar(value="2")

        # Server & Protocollo
        self.var_proto = tk.StringVar(value="icecast")
        self.var_host = tk.StringVar(value="127.0.0.1")
        self.var_port = tk.StringVar(value="8000")
        self.var_mount = tk.StringVar(value="/live.aac")
        self.var_user = tk.StringVar(value="source")
        self.var_pass = tk.StringVar(value="hackme")
        self.var_srv_name = tk.StringVar(value="NetBSD Strawberry Radio")
        self.var_srv_genre = tk.StringVar(value="Live")

        # Guadagni
        self.var_gain_in = tk.DoubleVar(value=0.0)
        self.var_gain_out = tk.DoubleVar(value=0.0)

        # Metadati
        self.var_title = tk.StringVar(value="Artista - Titolo Brano")
        self.var_auto_dbus = tk.BooleanVar(value=True)

        # Registrazione locale
        self.var_record = tk.BooleanVar(value=False)
        self.var_rec_path = tk.StringVar(value="broadcast_netbsd.aac")

        self._build_ui()
        self._poll_ui()

    def _build_ui(self):
        style = ttk.Style()
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass

        main_grid = tk.Frame(self.root, bg="#0d1117")
        main_grid.pack(fill="both", expand=True, padx=8, pady=(6, 4))

        left_col = tk.Frame(main_grid, bg="#0d1117")
        left_col.grid(row=0, column=0, sticky="nsew", padx=(0, 5))

        right_col = tk.Frame(main_grid, bg="#0d1117")
        right_col.grid(row=0, column=1, sticky="nsew", padx=(5, 0))

        # =====================================================================
        # COLONNA SINISTRA: Metering, Guadagni, Metadati, Server, Registrazione
        # =====================================================================

        vu_frame = tk.LabelFrame(
            left_col,
            text=" VU Meter (dBFS) ",
            bg="#161b22",
            fg="#c9d1d9",
            font=("TkDefaultFont", 9, "bold"),
            padx=8,
            pady=4,
        )
        vu_frame.pack(fill="x", pady=(0, 5))

        self.vu_left = VuMeterCanvas(vu_frame, "L", width=435, height=20)
        self.vu_left.pack(pady=(0, 3))
        self.vu_right = VuMeterCanvas(vu_frame, "R", width=435, height=20)
        self.vu_right.pack()

        gain_frame = tk.LabelFrame(
            left_col,
            text=" Guadagni Audio (dB) ",
            bg="#161b22",
            fg="#c9d1d9",
            font=("TkDefaultFont", 9, "bold"),
            padx=8,
            pady=4,
        )
        gain_frame.pack(fill="x", pady=(0, 5))

        tk.Label(gain_frame, text="Input:", bg="#161b22", fg="#8b949e", width=7, anchor="w").grid(
            row=0, column=0, sticky="w"
        )
        tk.Scale(
            gain_frame,
            from_=-24.0,
            to=24.0,
            resolution=0.5,
            orient="horizontal",
            variable=self.var_gain_in,
            bg="#161b22",
            fg="#f0f6fc",
            highlightthickness=0,
            troughcolor="#21262d",
            length=275,
        ).grid(row=0, column=1, padx=4)
        self.lbl_gain_in = tk.Label(
            gain_frame, text="+0.0 dB", bg="#161b22", fg="#58a6ff", font=("TkFixedFont", 8), width=9
        )
        self.lbl_gain_in.grid(row=0, column=2)

        tk.Label(gain_frame, text="Output:", bg="#161b22", fg="#8b949e", width=7, anchor="w").grid(
            row=1, column=0, sticky="w"
        )
        tk.Scale(
            gain_frame,
            from_=-24.0,
            to=24.0,
            resolution=0.5,
            orient="horizontal",
            variable=self.var_gain_out,
            bg="#161b22",
            fg="#f0f6fc",
            highlightthickness=0,
            troughcolor="#21262d",
            length=275,
        ).grid(row=1, column=1, padx=4)
        self.lbl_gain_out = tk.Label(
            gain_frame, text="+0.0 dB", bg="#161b22", fg="#58a6ff", font=("TkFixedFont", 8), width=9
        )
        self.lbl_gain_out.grid(row=1, column=2)

        meta_frame = tk.LabelFrame(
            left_col,
            text=" Metadati Brano — D-Bus (Strawberry) & ICY ",
            bg="#161b22",
            fg="#c9d1d9",
            font=("TkDefaultFont", 9, "bold"),
            padx=8,
            pady=4,
        )
        meta_frame.pack(fill="x", pady=(0, 5))

        tk.Label(meta_frame, text="Titolo:", bg="#161b22", fg="#8b949e").grid(row=0, column=0, sticky="w")
        ent_title = tk.Entry(
            meta_frame,
            textvariable=self.var_title,
            bg="#0d1117",
            fg="#f0f6fc",
            insertbackground="#f0f6fc",
            width=33,
        )
        ent_title.grid(row=0, column=1, padx=6, sticky="w")
        ent_title.bind("<Return>", lambda e: self.send_title_now())

        tk.Button(
            meta_frame,
            text="Invia Titolo",
            command=self.send_title_now,
            bg="#1f6feb",
            fg="#ffffff",
            relief="flat",
            padx=10,
        ).grid(row=0, column=2, padx=4)

        tk.Checkbutton(
            meta_frame,
            text="Auto da Strawberry (D-Bus MPRIS)",
            variable=self.var_auto_dbus,
            bg="#161b22",
            fg="#3fb950",
            selectcolor="#0d1117",
            activebackground="#161b22",
            activeforeground="#3fb950",
        ).grid(row=1, column=0, columnspan=3, sticky="w", pady=(4, 0))

        srv_frame = tk.LabelFrame(
            left_col,
            text=" Connessione Server ",
            bg="#161b22",
            fg="#c9d1d9",
            font=("TkDefaultFont", 9, "bold"),
            padx=8,
            pady=5,
        )
        srv_frame.pack(fill="x", pady=(0, 5))

        tk.Label(srv_frame, text="Proto:", bg="#161b22", fg="#8b949e").grid(row=0, column=0, sticky="w")
        ttk.Combobox(
            srv_frame,
            textvariable=self.var_proto,
            values=["icecast", "shoutcast"],
            state="readonly",
            width=9,
        ).grid(row=0, column=1, padx=(4, 8), sticky="w")

        tk.Label(srv_frame, text="Host:", bg="#161b22", fg="#8b949e").grid(row=0, column=2, sticky="w")
        tk.Entry(
            srv_frame,
            textvariable=self.var_host,
            bg="#0d1117",
            fg="#f0f6fc",
            insertbackground="#f0f6fc",
            width=14,
        ).grid(row=0, column=3, padx=(4, 8), sticky="w")

        tk.Label(srv_frame, text="Porta:", bg="#161b22", fg="#8b949e").grid(row=0, column=4, sticky="w")
        tk.Entry(
            srv_frame,
            textvariable=self.var_port,
            bg="#0d1117",
            fg="#f0f6fc",
            insertbackground="#f0f6fc",
            width=6,
        ).grid(row=0, column=5, padx=4, sticky="w")

        tk.Label(srv_frame, text="Mount:", bg="#161b22", fg="#8b949e").grid(row=1, column=0, sticky="w", pady=(5, 0))
        tk.Entry(
            srv_frame,
            textvariable=self.var_mount,
            bg="#0d1117",
            fg="#f0f6fc",
            insertbackground="#f0f6fc",
            width=11,
        ).grid(row=1, column=1, padx=(4, 8), pady=(5, 0), sticky="w")

        tk.Label(srv_frame, text="User:", bg="#161b22", fg="#8b949e").grid(row=1, column=2, sticky="w", pady=(5, 0))
        tk.Entry(
            srv_frame,
            textvariable=self.var_user,
            bg="#0d1117",
            fg="#f0f6fc",
            insertbackground="#f0f6fc",
            width=10,
        ).grid(row=1, column=3, padx=(4, 8), pady=(5, 0), sticky="w")

        tk.Label(srv_frame, text="Pass:", bg="#161b22", fg="#8b949e").grid(row=1, column=4, sticky="w", pady=(5, 0))
        tk.Entry(
            srv_frame,
            textvariable=self.var_pass,
            show="*",
            bg="#0d1117",
            fg="#f0f6fc",
            insertbackground="#f0f6fc",
            width=10,
        ).grid(row=1, column=5, padx=4, pady=(5, 0), sticky="w")

        rec_frame = tk.LabelFrame(
            left_col,
            text=" Registrazione Locale ",
            bg="#161b22",
            fg="#c9d1d9",
            font=("TkDefaultFont", 9, "bold"),
            padx=8,
            pady=4,
        )
        rec_frame.pack(fill="x")

        tk.Checkbutton(
            rec_frame,
            text="Registra",
            variable=self.var_record,
            bg="#161b22",
            fg="#f0f6fc",
            selectcolor="#0d1117",
            activebackground="#161b22",
            activeforeground="#f0f6fc",
        ).pack(side="left")

        tk.Entry(
            rec_frame,
            textvariable=self.var_rec_path,
            bg="#0d1117",
            fg="#f0f6fc",
            insertbackground="#f0f6fc",
            width=31,
        ).pack(side="left", padx=6)

        tk.Button(
            rec_frame,
            text="Sfoglia",
            command=self._choose_rec_file,
            bg="#21262d",
            fg="#f0f6fc",
            relief="flat",
            padx=8,
        ).pack(side="left")

        # =====================================================================
        # COLONNA DESTRA: Codec Attivo + Opzioni Dettagliate per Ogni Formato
        # =====================================================================

        top_codec_frame = tk.LabelFrame(
            right_col,
            text=" Codec Attivo & Ingresso PCM (NetBSD /dev/audio) ",
            bg="#161b22",
            fg="#c9d1d9",
            font=("TkDefaultFont", 9, "bold"),
            padx=8,
            pady=4,
        )
        top_codec_frame.pack(fill="x", pady=(0, 4))

        tk.Label(top_codec_frame, text="Codec:", bg="#161b22", fg="#58a6ff", font=("TkDefaultFont", 9, "bold")).grid(
            row=0, column=0, sticky="w"
        )
        cmb_codec = ttk.Combobox(
            top_codec_frame,
            textvariable=self.var_codec,
            values=["aac", "mp3", "vorbis", "opus", "flac", "wav"],
            state="readonly",
            width=9,
        )
        cmb_codec.grid(row=0, column=1, padx=(4, 10), sticky="w")
        cmb_codec.bind("<<ComboboxSelected>>", self._on_codec_changed)

        tk.Label(top_codec_frame, text="Dev:", bg="#161b22", fg="#8b949e").grid(row=0, column=2, sticky="w")
        tk.Entry(
            top_codec_frame,
            textvariable=self.var_dev,
            bg="#0d1117",
            fg="#f0f6fc",
            insertbackground="#f0f6fc",
            width=12,
        ).grid(row=0, column=3, padx=(4, 10), sticky="w")

        tk.Label(top_codec_frame, text="Rate:", bg="#161b22", fg="#8b949e").grid(row=0, column=4, sticky="w")
        ttk.Combobox(
            top_codec_frame,
            textvariable=self.var_rate,
            values=["22050", "44100", "48000"],
            state="readonly",
            width=7,
        ).grid(row=0, column=5, padx=(4, 8), sticky="w")

        tk.Label(top_codec_frame, text="Ch:", bg="#161b22", fg="#8b949e").grid(row=0, column=6, sticky="w")
        ttk.Combobox(
            top_codec_frame,
            textvariable=self.var_channels,
            values=["1", "2"],
            state="readonly",
            width=4,
        ).grid(row=0, column=7, padx=2, sticky="w")

        # --- 1. AAC ---
        f_aac = tk.LabelFrame(
            right_col,
            text=" 1. AAC (Profilo, Bitrate, Modo Rate, VBR Q, Stereo/Canali) ",
            bg="#161b22",
            fg="#79c0ff",
            font=("TkDefaultFont", 8, "bold"),
            padx=8,
            pady=3,
        )
        f_aac.pack(fill="x", pady=(0, 3))

        tk.Label(f_aac, text="Profilo:", bg="#161b22", fg="#f0f6fc", font=("TkDefaultFont", 8)).grid(row=0, column=0, sticky="w")
        ttk.Combobox(
            f_aac, textvariable=self.var_aac_profile, values=["aac_lc", "he_aac", "he_aac_v2"], state="readonly", width=10
        ).grid(row=0, column=1, padx=(2, 8))

        tk.Label(f_aac, text="kbps:", bg="#161b22", fg="#f0f6fc", font=("TkDefaultFont", 8)).grid(row=0, column=2, sticky="w")
        ttk.Combobox(
            f_aac, textvariable=self.var_aac_bitrate, values=["32", "48", "64", "96", "128", "160", "192", "256", "320"], width=5
        ).grid(row=0, column=3, padx=(2, 8))

        tk.Label(f_aac, text="Modo:", bg="#161b22", fg="#f0f6fc", font=("TkDefaultFont", 8)).grid(row=0, column=4, sticky="w")
        ttk.Combobox(
            f_aac, textvariable=self.var_aac_rate_mode, values=["cbr", "vbr", "abr"], state="readonly", width=5
        ).grid(row=0, column=5, padx=(2, 8))

        tk.Label(f_aac, text="VBR Q:", bg="#161b22", fg="#f0f6fc", font=("TkDefaultFont", 8)).grid(row=0, column=6, sticky="w")
        ttk.Combobox(
            f_aac, textvariable=self.var_aac_vbr_q, values=["1", "2", "3", "4", "5"], state="readonly", width=3
        ).grid(row=0, column=7, padx=(2, 8))

        tk.Label(f_aac, text="Stereo:", bg="#161b22", fg="#f0f6fc", font=("TkDefaultFont", 8)).grid(row=0, column=8, sticky="w")
        ttk.Combobox(
            f_aac, textvariable=self.var_aac_stereo, values=["stereo", "joint_stereo", "mono"], state="readonly", width=11
        ).grid(row=0, column=9, padx=2)

        # --- 2. MP3 ---
        f_mp3 = tk.LabelFrame(
            right_col,
            text=" 2. MP3 (Modo CBR/VBR/ABR, Bitrate, VBR Q, Joint Stereo, Qualità Algoritmo) ",
            bg="#161b22",
            fg="#d2a8ff",
            font=("TkDefaultFont", 8, "bold"),
            padx=8,
            pady=3,
        )
        f_mp3.pack(fill="x", pady=(0, 3))

        tk.Label(f_mp3, text="Modo:", bg="#161b22", fg="#f0f6fc", font=("TkDefaultFont", 8)).grid(row=0, column=0, sticky="w")
        ttk.Combobox(
            f_mp3, textvariable=self.var_mp3_mode, values=["cbr", "vbr", "abr"], state="readonly", width=5
        ).grid(row=0, column=1, padx=(2, 8))

        tk.Label(f_mp3, text="kbps:", bg="#161b22", fg="#f0f6fc", font=("TkDefaultFont", 8)).grid(row=0, column=2, sticky="w")
        ttk.Combobox(
            f_mp3, textvariable=self.var_mp3_bitrate, values=["64", "96", "128", "160", "192", "224", "256", "320"], width=5
        ).grid(row=0, column=3, padx=(2, 8))

        tk.Label(f_mp3, text="VBR Q:", bg="#161b22", fg="#f0f6fc", font=("TkDefaultFont", 8)).grid(row=0, column=4, sticky="w")
        ttk.Combobox(
            f_mp3, textvariable=self.var_mp3_vbr_q, values=["0", "1", "2", "3", "4", "5", "6", "7", "8", "9"], state="readonly", width=3
        ).grid(row=0, column=5, padx=(2, 8))

        tk.Label(f_mp3, text="Stereo:", bg="#161b22", fg="#f0f6fc", font=("TkDefaultFont", 8)).grid(row=0, column=6, sticky="w")
        ttk.Combobox(
            f_mp3, textvariable=self.var_mp3_stereo, values=["joint_stereo", "stereo", "mono"], state="readonly", width=11
        ).grid(row=0, column=7, padx=(2, 8))

        tk.Label(f_mp3, text="Qualità:", bg="#161b22", fg="#f0f6fc", font=("TkDefaultFont", 8)).grid(row=0, column=8, sticky="w")
        ttk.Combobox(
            f_mp3, textvariable=self.var_mp3_enc_q, values=["high", "standard", "fast"], state="readonly", width=8
        ).grid(row=0, column=9, padx=2)

        # --- 3. OGG VORBIS ---
        f_vorbis = tk.LabelFrame(
            right_col,
            text=" 3. Ogg Vorbis (Modo VBR/CBR/ABR, Qualità Q, Bitrate, Canali) ",
            bg="#161b22",
            fg="#3fb950",
            font=("TkDefaultFont", 8, "bold"),
            padx=8,
            pady=3,
        )
        f_vorbis.pack(fill="x", pady=(0, 3))

        tk.Label(f_vorbis, text="Modo:", bg="#161b22", fg="#f0f6fc", font=("TkDefaultFont", 8)).grid(row=0, column=0, sticky="w")
        ttk.Combobox(
            f_vorbis, textvariable=self.var_vorbis_mode, values=["vbr", "cbr", "abr"], state="readonly", width=6
        ).grid(row=0, column=1, padx=(2, 10))

        tk.Label(f_vorbis, text="Qualità Q:", bg="#161b22", fg="#f0f6fc", font=("TkDefaultFont", 8)).grid(row=0, column=2, sticky="w")
        ttk.Combobox(
            f_vorbis,
            textvariable=self.var_vorbis_q,
            values=["-1.0", "0.0", "1.0", "2.0", "3.0", "4.0", "5.0", "6.0", "7.0", "8.0", "9.0", "10.0"],
            width=5,
        ).grid(row=0, column=3, padx=(2, 10))

        tk.Label(f_vorbis, text="kbps:", bg="#161b22", fg="#f0f6fc", font=("TkDefaultFont", 8)).grid(row=0, column=4, sticky="w")
        ttk.Combobox(
            f_vorbis, textvariable=self.var_vorbis_bitrate, values=["64", "96", "128", "160", "192", "256", "320"], width=5
        ).grid(row=0, column=5, padx=(2, 10))

        tk.Label(f_vorbis, text="Canali:", bg="#161b22", fg="#f0f6fc", font=("TkDefaultFont", 8)).grid(row=0, column=6, sticky="w")
        ttk.Combobox(
            f_vorbis, textvariable=self.var_vorbis_ch, values=["1", "2"], state="readonly", width=4
        ).grid(row=0, column=7, padx=2)

        # --- 4. OPUS ---
        f_opus = tk.LabelFrame(
            right_col,
            text=" 4. Opus (Modo VBR/CBR/Constrained, Bitrate, Frame ms, Complessità, Canali) ",
            bg="#161b22",
            fg="#a5d6ff",
            font=("TkDefaultFont", 8, "bold"),
            padx=8,
            pady=3,
        )
        f_opus.pack(fill="x", pady=(0, 3))

        tk.Label(f_opus, text="Modo:", bg="#161b22", fg="#f0f6fc", font=("TkDefaultFont", 8)).grid(row=0, column=0, sticky="w")
        ttk.Combobox(
            f_opus, textvariable=self.var_opus_mode, values=["vbr", "cbr", "constrained_vbr"], state="readonly", width=13
        ).grid(row=0, column=1, padx=(2, 8))

        tk.Label(f_opus, text="kbps:", bg="#161b22", fg="#f0f6fc", font=("TkDefaultFont", 8)).grid(row=0, column=2, sticky="w")
        ttk.Combobox(
            f_opus, textvariable=self.var_opus_bitrate, values=["24", "32", "48", "64", "96", "128", "160", "192", "256", "512"], width=5
        ).grid(row=0, column=3, padx=(2, 8))

        tk.Label(f_opus, text="Frame ms:", bg="#161b22", fg="#f0f6fc", font=("TkDefaultFont", 8)).grid(row=0, column=4, sticky="w")
        ttk.Combobox(
            f_opus, textvariable=self.var_opus_frame, values=["2.5", "5", "10", "20", "40", "60"], state="readonly", width=4
        ).grid(row=0, column=5, padx=(2, 8))

        tk.Label(f_opus, text="Comp:", bg="#161b22", fg="#f0f6fc", font=("TkDefaultFont", 8)).grid(row=0, column=6, sticky="w")
        ttk.Combobox(
            f_opus, textvariable=self.var_opus_comp, values=["0", "2", "4", "6", "8", "10"], state="readonly", width=3
        ).grid(row=0, column=7, padx=(2, 8))

        tk.Label(f_opus, text="Ch:", bg="#161b22", fg="#f0f6fc", font=("TkDefaultFont", 8)).grid(row=0, column=8, sticky="w")
        ttk.Combobox(
            f_opus, textvariable=self.var_opus_ch, values=["1", "2"], state="readonly", width=3
        ).grid(row=0, column=9, padx=2)

        # --- 5. FLAC ---
        f_flac = tk.LabelFrame(
            right_col,
            text=" 5. FLAC Lossless (Livello Compressione 0..8, Sample Rate, Canali) ",
            bg="#161b22",
            fg="#ffa657",
            font=("TkDefaultFont", 8, "bold"),
            padx=8,
            pady=3,
        )
        f_flac.pack(fill="x", pady=(0, 3))

        tk.Label(f_flac, text="Compressione:", bg="#161b22", fg="#f0f6fc", font=("TkDefaultFont", 8)).grid(row=0, column=0, sticky="w")
        ttk.Combobox(
            f_flac, textvariable=self.var_flac_level, values=["0", "1", "2", "3", "4", "5", "6", "7", "8"], state="readonly", width=4
        ).grid(row=0, column=1, padx=(2, 12))

        tk.Label(f_flac, text="Sample Rate:", bg="#161b22", fg="#f0f6fc", font=("TkDefaultFont", 8)).grid(row=0, column=2, sticky="w")
        ttk.Combobox(
            f_flac, textvariable=self.var_flac_rate, values=["22050", "44100", "48000", "96000"], state="readonly", width=7
        ).grid(row=0, column=3, padx=(2, 12))

        tk.Label(f_flac, text="Canali:", bg="#161b22", fg="#f0f6fc", font=("TkDefaultFont", 8)).grid(row=0, column=4, sticky="w")
        ttk.Combobox(
            f_flac, textvariable=self.var_flac_ch, values=["1", "2"], state="readonly", width=4
        ).grid(row=0, column=5, padx=2)

        # --- 6. WAV ---
        f_wav = tk.LabelFrame(
            right_col,
            text=" 6. WAV PCM (Formato Campioni, Sample Rate, Canali) ",
            bg="#161b22",
            fg="#f2cc60",
            font=("TkDefaultFont", 8, "bold"),
            padx=8,
            pady=3,
        )
        f_wav.pack(fill="x")

        tk.Label(f_wav, text="Formato PCM:", bg="#161b22", fg="#f0f6fc", font=("TkDefaultFont", 8)).grid(row=0, column=0, sticky="w")
        ttk.Combobox(
            f_wav, textvariable=self.var_wav_fmt, values=["pcm_s16le", "pcm_s24le", "pcm_f32le"], state="readonly", width=11
        ).grid(row=0, column=1, padx=(2, 12))

        tk.Label(f_wav, text="Sample Rate:", bg="#161b22", fg="#f0f6fc", font=("TkDefaultFont", 8)).grid(row=0, column=2, sticky="w")
        ttk.Combobox(
            f_wav, textvariable=self.var_wav_rate, values=["22050", "44100", "48000", "96000"], state="readonly", width=7
        ).grid(row=0, column=3, padx=(2, 12))

        tk.Label(f_wav, text="Canali:", bg="#161b22", fg="#f0f6fc", font=("TkDefaultFont", 8)).grid(row=0, column=4, sticky="w")
        ttk.Combobox(
            f_wav, textvariable=self.var_wav_ch, values=["1", "2"], state="readonly", width=4
        ).grid(row=0, column=5, padx=2)

        # =====================================================================
        # BARRA INFERIORE: Controlli Avvio / Stop & Stato
        # =====================================================================
        ctrl_frame = tk.Frame(self.root, bg="#0d1117")
        ctrl_frame.pack(fill="x", padx=8, pady=(3, 8))

        self.btn_toggle = tk.Button(
            ctrl_frame,
            text="AVVIA STREAM",
            command=self.toggle_stream,
            bg="#238636",
            fg="#ffffff",
            font=("TkDefaultFont", 10, "bold"),
            relief="flat",
            padx=16,
            pady=5,
        )
        self.btn_toggle.pack(side="left")

        self.lbl_status = tk.Label(
            ctrl_frame,
            text="Stato: Pronto (Standby)",
            bg="#0d1117",
            fg="#8b949e",
            font=("TkFixedFont", 9),
        )
        self.lbl_status.pack(side="left", padx=12)

    def _on_codec_changed(self, event=None):
        c = self.var_codec.get()
        mount = self.var_mount.get()
        ext_map = {
            "aac": ".aac",
            "mp3": ".mp3",
            "vorbis": ".ogg",
            "opus": ".opus",
            "flac": ".flac",
            "wav": ".wav",
        }
        ext = ext_map.get(c, ".aac")
        if mount.startswith("/live."):
            self.var_mount.set(f"/live{ext}")
        rec_p = self.var_rec_path.get()
        base, _ = os.path.splitext(rec_p)
        if base:
            self.var_rec_path.set(f"{base}{ext}")

    def _choose_rec_file(self):
        path = filedialog.asksaveasfilename(
            title="Salva registrazione broadcast",
            initialfile=self.var_rec_path.get(),
        )
        if path:
            self.var_rec_path.set(path)

    def send_title_now(self):
        new_title = self.var_title.get().strip()
        if not new_title:
            return
        with self.state_lock:
            self.pending_title = new_title
            sender = self.active_sender
        if sender is not None:
            threading.Thread(
                target=sender.update_song_title,
                kwargs={"title": new_title, "force": True},
                daemon=True,
            ).start()

    def toggle_stream(self):
        if not self.streaming:
            self.stop_event.clear()
            self.streaming = True
            self.btn_toggle.configure(text="FERMA STREAM", bg="#da3633")
            self.worker_thread = threading.Thread(target=self._stream_loop, daemon=True)
            self.worker_thread.start()
        else:
            self.stop_event.set()
            self.streaming = False
            self.btn_toggle.configure(text="AVVIA STREAM", bg="#238636")

    def _stream_loop(self):
        codec = self.var_codec.get().lower()

        if codec == "mp3":
            br = int(self.var_mp3_bitrate.get() or "192")
            use_vbr = self.var_mp3_mode.get() == "vbr"
            vbr_q = float(self.var_mp3_vbr_q.get() or "2")
        elif codec == "vorbis":
            br = int(self.var_vorbis_bitrate.get() or "160")
            use_vbr = self.var_vorbis_mode.get() == "vbr"
            vbr_q = float(self.var_vorbis_q.get() or "5.0")
        elif codec == "opus":
            br = int(self.var_opus_bitrate.get() or "128")
            use_vbr = self.var_opus_mode.get() != "cbr"
            vbr_q = 5.0
        else:
            br = int(self.var_aac_bitrate.get() or "128")
            use_vbr = self.var_aac_rate_mode.get() == "vbr"
            vbr_q = float(self.var_aac_vbr_q.get() or "3")

        q_cfg = ProtocolQualityConfig(
            icecast_bitrate_kbps=br,
            icecast_vbr_quality=vbr_q,
            icecast_use_vbr=use_vbr,
            shoutcast_bitrate_kbps=br,
            shoutcast_vbr_quality=vbr_q,
            shoutcast_use_vbr=use_vbr,
        )

        srv = ServerConfig(
            name=self.var_srv_name.get().strip() or "NetBSD Strawberry Radio",
            genre=self.var_srv_genre.get().strip() or "Live",
            proto=self.var_proto.get(),
            host=self.var_host.get().strip() or "127.0.0.1",
            port=int(self.var_port.get() or "8000"),
            mount=self.var_mount.get().strip() or "/live.aac",
            user=self.var_user.get().strip() or "source",
            password=self.var_pass.get(),
            quality=q_cfg,
        )

        cfg = BroadcastConfig(
            audio_dev=self.var_dev.get().strip() or "/dev/audio",
            sample_rate=int(self.var_rate.get() or "44100"),
            channels=int(self.var_channels.get() or "2"),
            codec=codec,
            bitrate_kbps=br,
            aac_profile=self.var_aac_profile.get(),
            aac_rate_mode=self.var_aac_rate_mode.get(),
            aac_vbr_q=int(self.var_aac_vbr_q.get() or "3"),
            aac_stereo_mode=self.var_aac_stereo.get(),
            mp3_mode=self.var_mp3_mode.get(),
            mp3_bitrate_kbps=int(self.var_mp3_bitrate.get() or "192"),
            mp3_vbr_q=int(self.var_mp3_vbr_q.get() or "2"),
            mp3_stereo_mode=self.var_mp3_stereo.get(),
            mp3_enc_quality=self.var_mp3_enc_q.get(),
            vorbis_mode=self.var_vorbis_mode.get(),
            vorbis_q=float(self.var_vorbis_q.get() or "5.0"),
            vorbis_bitrate_kbps=int(self.var_vorbis_bitrate.get() or "160"),
            vorbis_channels=int(self.var_vorbis_ch.get() or "2"),
            opus_mode=self.var_opus_mode.get(),
            opus_bitrate_kbps=int(self.var_opus_bitrate.get() or "128"),
            opus_frame_ms=self.var_opus_frame.get(),
            opus_complexity=int(self.var_opus_comp.get() or "10"),
            opus_channels=int(self.var_opus_ch.get() or "2"),
            flac_level=int(self.var_flac_level.get() or "5"),
            flac_rate=int(self.var_flac_rate.get() or "44100"),
            flac_channels=int(self.var_flac_ch.get() or "2"),
            wav_sample_fmt=self.var_wav_fmt.get(),
            wav_rate=int(self.var_wav_rate.get() or "44100"),
            wav_channels=int(self.var_wav_ch.get() or "2"),
            input_gain_db=float(self.var_gain_in.get()),
            output_gain_db=float(self.var_gain_out.get()),
            record_local=bool(self.var_record.get()),
            record_path=self.var_rec_path.get().strip() or "broadcast_netbsd.aac",
            song_title=self.var_title.get().strip() or "Artista - Titolo Brano",
        )

        sender = BroadcastSender(srv, cfg)
        with self.state_lock:
            self.active_sender = sender

        connected = sender.ensure_connected(force=True)
        rec_fp = open(cfg.record_path, "wb") if cfg.record_local else None
        enc_proc = build_ffmpeg_encoder(srv, cfg)

        audio_fd = None
        try:
            audio_fd = os.open(cfg.audio_dev, os.O_RDONLY | os.O_NONBLOCK)
        except OSError:
            audio_fd = None

        frames_per_block = 1024
        block_bytes = frames_per_block * cfg.channels * 2
        fps = max(1, cfg.sample_rate // frames_per_block)
        local_vu = VuMeterState()
        phase = 0.0
        pcm_buffer = bytearray()
        q_bytes = 0
        qual_desc = effective_quality_summary(srv, cfg)
        last_dbus_poll = 0.0

        try:
            while not self.stop_event.is_set():
                if enc_proc is None or enc_proc.poll() is not None:
                    enc_proc = build_ffmpeg_encoder(srv, cfg)

                g_in = float(self.var_gain_in.get())
                g_out = float(self.var_gain_out.get())

                now = time.monotonic()
                if self.var_auto_dbus.get() and (now - last_dbus_poll >= 1.5):
                    last_dbus_poll = now
                    dbus_song = self.dbus_reader.poll_track()
                    if dbus_song:
                        with self.state_lock:
                            self.pending_title = dbus_song
                        self.root.after(0, lambda t=dbus_song: self.var_title.set(t))

                title_to_push = None
                with self.state_lock:
                    if self.pending_title:
                        title_to_push = self.pending_title
                        self.pending_title = None

                if title_to_push and sender.is_connected():
                    sender.update_song_title(title_to_push)

                if audio_fd is not None:
                    try:
                        chunk = os.read(audio_fd, block_bytes)
                        if chunk:
                            pcm_buffer.extend(chunk)
                    except BlockingIOError:
                        pass
                    except OSError:
                        audio_fd = None

                if len(pcm_buffer) >= block_bytes:
                    pcm = bytes(pcm_buffer[:block_bytes])
                    del pcm_buffer[:block_bytes]
                elif audio_fd is None:
                    buf = []
                    for _ in range(frames_per_block):
                        val = int(round(0.063 * math.sin(phase) * 32767.0))
                        phase += 2.0 * math.pi * 440.0 / cfg.sample_rate
                        if phase >= 2.0 * math.pi:
                            phase -= 2.0 * math.pi
                        for _ in range(cfg.channels):
                            buf.append(val)
                    pcm = struct.pack(f"<{len(buf)}h", *buf)
                    time.sleep(frames_per_block / cfg.sample_rate)
                else:
                    time.sleep(0.005)
                    continue

                pcm = apply_gain_pcm16(pcm, g_in)
                pcm = apply_gain_pcm16(pcm, g_out)
                update_vu_meter(local_vu, pcm, cfg.channels, fps)

                if enc_proc and enc_proc.stdin and enc_proc.stdout:
                    try:
                        enc_proc.stdin.write(pcm)
                        enc_proc.stdin.flush()
                        while True:
                            rlist, _, _ = select.select([enc_proc.stdout], [], [], 0.0)
                            if not rlist:
                                break
                            encoded = os.read(enc_proc.stdout.fileno(), 16384)
                            if not encoded:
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

                connected = sender.is_connected()
                with self.state_lock:
                    self.vu.rms_db = list(local_vu.rms_db)
                    self.vu.peak_db = list(local_vu.peak_db)
                    self.vu.peak_hold_db = list(local_vu.peak_hold_db)
                    self.vu.hold_frames = list(local_vu.hold_frames)
                    self.connected_flag = connected
                    buf_info = f" [Buf {q_bytes // 1024}KB]" if q_bytes > 0 else ""
                    self.status_text = (
                        f"ON AIR [{srv.proto.upper()}] {qual_desc}{buf_info}"
                        if connected
                        else f"RECONNECTING [{srv.proto.upper()}] {qual_desc}{buf_info}"
                    )
        finally:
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
                except OSError:
                    pass
            if rec_fp:
                try:
                    rec_fp.close()
                except OSError:
                    pass
            with self.state_lock:
                self.active_sender = None
                self.connected_flag = False
                self.status_text = "Fermato (Standby)"
            sender.close()

    def _poll_ui(self):
        g_in = float(self.var_gain_in.get())
        g_out = float(self.var_gain_out.get())
        self.lbl_gain_in.configure(text=f"{g_in:+.1f} dB")
        self.lbl_gain_out.configure(text=f"{g_out:+.1f} dB")

        with self.state_lock:
            rms_l, rms_r = self.vu.rms_db[0], self.vu.rms_db[1]
            pk_l, pk_r = self.vu.peak_hold_db[0], self.vu.peak_hold_db[1]
            st_txt = self.status_text
            conn = self.connected_flag

        self.vu_left.draw(rms_l, pk_l)
        self.vu_right.draw(rms_r, pk_r)
        self.lbl_status.configure(
            text=f"Stato: {st_txt}",
            fg="#3fb950" if conn else "#d29922",
        )

        self.root.after(40, self._poll_ui)

    def on_close(self):
        self.stop_event.set()
        if self.worker_thread and self.worker_thread.is_alive():
            self.worker_thread.join(timeout=1.5)
        self.root.destroy()


def main():
    root = tk.Tk()
    app = SonoBeamTkApp(root)
    root.protocol("WM_DELETE_WINDOW", app.on_close)
    root.mainloop()


if __name__ == "__main__":
    main()
