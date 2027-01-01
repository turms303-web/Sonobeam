#!/usr/bin/env python3
"""
SonoBeam_jingle.py - Cartucciera Broadcast 12 Pad (F1-F12)
Invia i jingle direttamente su SonoBeam_Hub:jingle_in_1/2 con EQ 32 bande dedicato,
Auto-Ducking integrato e compatibilità nativa Linux (PipeWire/JACK) e BSD.
"""

from dataclasses import asdict, dataclass, field
import json
import os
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
    atomic_write_json,
    broadcast_sonobeam_event,
    config_file_lock,
    ensure_secure_config_dir,
    find_ffmpeg_bin,
    get_jack_sample_rate,
    is_jack_running,
    jack_port_sort_key,
    read_jack_graph,
)

from SonoBeam_eq import load_eq_config, push_eq_bank_to_hub
from sonobeam_hal import HAL
from sonobeam_jack import JackDuplexBridge, ensure_persistent_jack_hub, is_native_libjack_available

JINGLE_CONFIG_PATH = os.path.join(BASE_CONFIG_DIR, "jingles.json")
NUM_PADS = 12


@dataclass
class JinglePadSlot:
    label: str = ""
    file_path: str = ""
    gain_db: float = 0.0
    loop: bool = False


@dataclass
class JinglePadConfig:
    master_gain_db: float = 0.0
    fade_out_ms: int = 150
    pads: List[JinglePadSlot] = field(default_factory=list)


def _default_pads() -> List[JinglePadSlot]:
    return [JinglePadSlot(label=f"Pad {i + 1:02d}", file_path="", gain_db=0.0, loop=False) for i in range(NUM_PADS)]


def load_jingle_config(path: str = JINGLE_CONFIG_PATH) -> JinglePadConfig:
    ensure_secure_config_dir()
    cfg = JinglePadConfig(pads=_default_pads())
    if not os.path.exists(path):
        return cfg
    try:
        with config_file_lock():
            with open(path, "r", encoding="utf-8") as fp:
                raw = json.load(fp)
        if isinstance(raw, dict):
            cfg.master_gain_db = max(-36.0, min(12.0, float(raw.get("master_gain_db", 0.0))))
            cfg.fade_out_ms = max(0, min(2000, int(raw.get("fade_out_ms", 150))))
            raw_pads = raw.get("pads", [])
            if isinstance(raw_pads, list):
                slots: List[JinglePadSlot] = []
                for idx in range(NUM_PADS):
                    if idx < len(raw_pads) and isinstance(raw_pads[idx], dict):
                        item = raw_pads[idx]
                        slots.append(
                            JinglePadSlot(
                                label=str(item.get("label", f"Pad {idx + 1:02d}")).strip() or f"Pad {idx + 1:02d}",
                                file_path=str(item.get("file_path", "")).strip(),
                                gain_db=max(-36.0, min(12.0, float(item.get("gain_db", 0.0)))),
                                loop=bool(item.get("loop", False)),
                            )
                        )
                    else:
                        slots.append(JinglePadSlot(label=f"Pad {idx + 1:02d}"))
                cfg.pads = slots
    except (OSError, ValueError, TypeError):
        cfg = JinglePadConfig(pads=_default_pads())
    return cfg


def save_jingle_config(cfg: JinglePadConfig, path: str = JINGLE_CONFIG_PATH) -> None:
    with config_file_lock():
        atomic_write_json(path, asdict(cfg), mode=0o600)


class JinglePlayerInstance:
    """Riproduce un singolo jingle via ffmpeg direttamente su SonoBeam_Hub:jingle_in_1/2."""

    def __init__(
        self,
        slot_idx: int,
        slot: JinglePadSlot,
        master_gain_db: float,
        sample_rate: int,
        on_finished_cb,
    ) -> None:
        self.slot_idx = slot_idx
        self.slot = slot
        self.master_gain_db = master_gain_db
        self.sample_rate = sample_rate
        self.on_finished_cb = on_finished_cb
        self.client_name = f"SonoBeam_Jingle_{slot_idx + 1}"
        self.proc: Optional[subprocess.Popen] = None
        self.bridge: Optional[JackDuplexBridge] = None
        self._stop_ev = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self) -> Tuple[bool, str]:
        ffmpeg_bin = find_ffmpeg_bin()
        if not ffmpeg_bin:
            return False, "Binario ffmpeg non trovato."
        if not is_jack_running():
            return False, "Server JACK / PipeWire non attivo."
        if not self.slot.file_path or not os.path.isfile(self.slot.file_path):
            return False, f"File audio non trovato per {self.slot.label}."

        if not is_native_libjack_available():
            from sonobeam_jack import get_c_helper_error
            c_err = get_c_helper_error() or "Compilatore C (cc/gcc/clang) o libjack non disponibile."
            return False, f"Motore C non disponibile: {c_err}"

        ensure_persistent_jack_hub("SonoBeam_Hub")
        sr = int(get_jack_sample_rate() or self.sample_rate or 48000)
        total_gain_db = max(-48.0, min(18.0, float(self.slot.gain_db) + float(self.master_gain_db)))

        cmd: List[str] = [
            ffmpeg_bin,
            "-hide_banner",
            "-nostats",
            "-loglevel",
            "error",
            "-re",
        ]
        if self.slot.loop:
            cmd += ["-stream_loop", "-1"]
        cmd += ["-i", self.slot.file_path]

        afilters: List[str] = [
            f"aresample={sr}:resampler=soxr:precision=20",
            f"aformat=sample_fmts=fltp:sample_rates={sr}:channel_layouts=stereo",
        ]
        if abs(total_gain_db) >= 0.05:
            afilters.append(f"volume={total_gain_db:.2f}dB")

        cmd += ["-af", ",".join(afilters)]
        cmd += ["-f", "f32le", "-ar", str(sr), "-ac", "2", "-flush_packets", "1", "pipe:1"]

        try:
            self.proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                bufsize=0,
            )
            self.bridge = JackDuplexBridge(
                self.client_name,
                [],
                [("out", 2)],
                self.proc,
            )
        except Exception as exc:

            self.stop(fade_ms=0)
            return False, f"Errore avvio jingle: {exc}"

        self._thread = threading.Thread(target=self._watch_and_route, daemon=True)
        self._thread.start()
        return True, f"In onda: {self.slot.label} ({total_gain_db:+.1f} dB)"

    def _connect_to_hub_jingle_in(self) -> bool:
        graph = read_jack_graph()
        if graph is None:
            return False
        _, out_ports, in_ports, links = graph
        src_ports = sorted(
            [p for p in out_ports if p.startswith(f"{self.client_name}:")],
            key=jack_port_sort_key,
        )
        dst_ports = sorted(
            [p for p in in_ports if p.startswith("SonoBeam_Hub:jingle_in_")],
            key=jack_port_sort_key,
        )
        if not src_ports or not dst_ports:
            return False
        ok_all = True
        for idx, dst in enumerate(dst_ports):
            src = src_ports[idx % len(src_ports)]
            if (src, dst) not in links:
                if not HAL.connect_jack_ports(src, dst):
                    ok_all = False
        return ok_all

    def _watch_and_route(self) -> None:
        routed = False
        for _ in range(25):
            if self._stop_ev.is_set():
                break
            if self.proc is not None and self.proc.poll() is not None:
                break
            if self._connect_to_hub_jingle_in():
                routed = True
                break
            time.sleep(0.03)

        while not self._stop_ev.is_set():
            if self.proc is None or self.proc.poll() is not None:
                break
            if not routed:
                routed = self._connect_to_hub_jingle_in()
            self._stop_ev.wait(timeout=0.10)

        self._cleanup_resources()
        if not self._stop_ev.is_set() and self.on_finished_cb is not None:
            try:
                self.on_finished_cb(self.slot_idx)
            except Exception:
                pass

    def _cleanup_resources(self) -> None:
        if self.bridge is not None:
            try:
                self.bridge.close()
            except Exception:
                pass
            self.bridge = None
        if self.proc is not None:
            if self.proc.poll() is None:
                try:
                    self.proc.terminate()
                    self.proc.wait(timeout=0.8)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                except OSError:
                    pass
            self.proc = None

    def stop(self, fade_ms: int = 0) -> None:
        if fade_ms > 0 and self.proc is not None and self.proc.poll() is None:
            def _fade_and_stop() -> None:
                hub = ensure_persistent_jack_hub("SonoBeam_Hub")
                steps = max(5, min(30, fade_ms // 15))
                dt = (fade_ms / 1000.0) / steps
                for i in range(steps - 1, -1, -1):
                    if self._stop_ev.is_set():
                        break
                    if hub is not None and hasattr(hub, "set_jingle_gain"):
                        hub.set_jingle_gain(i / steps)
                    time.sleep(dt)
                self._stop_ev.set()
                self._cleanup_resources()
                if hub is not None and hasattr(hub, "set_jingle_gain"):
                    hub.set_jingle_gain(1.0)

            threading.Thread(target=_fade_and_stop, daemon=True).start()
        else:
            self._stop_ev.set()
            self._cleanup_resources()

class SonoBeamJingleApp:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.cfg = load_jingle_config()
        self.active_players: Dict[int, JinglePlayerInstance] = {}
        self.eq_proc: Optional[subprocess.Popen] = None

        self.root.title(f"SonoBeam Jingle Pad — 12 Cartucce ({HAL.os_name} | Bus Jingle + EQ Dedicato)")
        self.root.geometry("1160x640")
        self.root.minsize(1060, 580)
        self.root.resizable(True, True)

        style = ttk.Style()
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass

        self.var_master_gain = tk.StringVar(value=f"{self.cfg.master_gain_db:.1f}")
        self.var_fade_ms = tk.StringVar(value=str(self.cfg.fade_out_ms))
        self.status_text = "Pronto — Carica i file sui Pad (F1–F12) e premi per lanciare in onda."

        self.pad_buttons: List[tk.Button] = []
        self.pad_name_vars: List[tk.StringVar] = []
        self.pad_gain_vars: List[tk.StringVar] = []
        self.pad_loop_vars: List[tk.BooleanVar] = []
        self.pad_file_lbls: List[tk.Label] = []

        self._build_ui()
        self._bind_hotkeys()
        self._sync_jingle_eq_on_start()

    def _sync_jingle_eq_on_start(self) -> None:
        def _bg_sync():
            try:
                ensure_persistent_jack_hub("SonoBeam_Hub")
                eq_j = load_eq_config("jingle")
                push_eq_bank_to_hub(eq_j)
                broadcast_sonobeam_event("EQ_CHANGED")
            except Exception:
                pass

        threading.Thread(target=_bg_sync, daemon=True).start()

    def _build_ui(self) -> None:
        top = ttk.Frame(self.root)
        top.pack(fill="x", padx=12, pady=(10, 6))

        tk.Label(
            top,
            text="SonoBeam Jingle Pad (12 Cartucce)",
            font=("Arial", 12, "bold"),
            fg="#007a78",
        ).pack(side="left")

        tk.Button(
            top,
            text="STOP TUTTI (ESC)",
            command=self.stop_all_jingles,
            bg="#b91c1c",
            fg="#ffffff",
            font=("Arial", 9, "bold"),
            padx=12,
            pady=3,
        ).pack(side="right", padx=(8, 0))

        ttk.Button(
            top,
            text="EQ Jingle (32 Bande)",
            command=self._open_jingle_eq,
        ).pack(side="right", padx=6)

        ttk.Label(top, text="Fade Stop (ms):").pack(side="right", padx=(10, 2))
        ent_fade = ttk.Entry(top, textvariable=self.var_fade_ms, width=5)
        ent_fade.pack(side="right", padx=(0, 6))
        ent_fade.bind("<Return>", lambda e: self._persist_ui_settings())
        ent_fade.bind("<FocusOut>", lambda e: self._persist_ui_settings())

        ttk.Label(top, text="Master Jingle (dB):").pack(side="right", padx=(10, 2))
        ent_mg = ttk.Entry(top, textvariable=self.var_master_gain, width=5)
        ent_mg.pack(side="right", padx=(0, 6))
        ent_mg.bind("<Return>", lambda e: self._persist_ui_settings())
        ent_mg.bind("<FocusOut>", lambda e: self._persist_ui_settings())

        grid = ttk.Frame(self.root)
        grid.pack(fill="both", expand=True, padx=10, pady=4)

        for col in range(4):
            grid.columnconfigure(col, weight=1, uniform="padcol")
        for row in range(3):
            grid.rowconfigure(row, weight=1, uniform="padrow")

        for idx in range(NUM_PADS):
            r = idx // 4
            c = idx % 4
            slot = self.cfg.pads[idx]

            box = ttk.LabelFrame(grid, text=f"F{idx + 1}")
            box.grid(row=r, column=c, sticky="nsew", padx=5, pady=5)

            btn_play = tk.Button(
                box,
                text=slot.label,
                command=lambda i=idx: self.toggle_pad(i),
                bg="#1e293b",
                fg="#f8fafc",
                activebackground="#0284c7",
                activeforeground="#ffffff",
                font=("Arial", 10, "bold"),
                height=2,
                wraplength=230,
            )
            btn_play.pack(fill="x", padx=8, pady=(5, 4))
            btn_play.bind("<Button-3>", lambda e, i=idx: self._rename_pad_dialog(i))
            self.pad_buttons.append(btn_play)

            row_file = ttk.Frame(box)
            row_file.pack(fill="x", padx=8, pady=(0, 3))
            fname = os.path.basename(slot.file_path) if slot.file_path else "Nessun file caricato"
            lbl_file = tk.Label(row_file, text=fname, font=("Arial", 8, "italic"), fg="#475569", anchor="w")
            lbl_file.pack(side="left", fill="x", expand=True)
            self.pad_file_lbls.append(lbl_file)
            ttk.Button(row_file, text="Sfoglia...", width=8, command=lambda i=idx: self._browse_pad_file(i)).pack(side="right", padx=(4, 0))

            row_edit = ttk.Frame(box)
            row_edit.pack(fill="x", padx=8, pady=(2, 3))
            ttk.Label(row_edit, text="Tasto:").pack(side="left", padx=(0, 4))
            v_name = tk.StringVar(value=slot.label)
            self.pad_name_vars.append(v_name)
            ent_name = ttk.Entry(row_edit, textvariable=v_name)
            ent_name.pack(side="left", fill="x", expand=True)
            ent_name.bind("<KeyRelease>", lambda e, i=idx: self._sync_pad_label_live(i))
            ent_name.bind("<Return>", lambda e, i=idx: self._on_pad_edited(i))
            ent_name.bind("<FocusOut>", lambda e, i=idx: self._on_pad_edited(i))

            row_ctrl = ttk.Frame(box)
            row_ctrl.pack(fill="x", padx=8, pady=(2, 6))

            ttk.Label(row_ctrl, text="Vol (dB):").pack(side="left")
            v_gain = tk.StringVar(value=f"{slot.gain_db:.1f}")
            self.pad_gain_vars.append(v_gain)
            sp_gain = ttk.Spinbox(
                row_ctrl,
                from_=-36.0,
                to=12.0,
                increment=0.5,
                textvariable=v_gain,
                width=6,
                command=lambda i=idx: self._on_pad_edited(i),
            )
            sp_gain.pack(side="left", padx=(4, 10))
            sp_gain.bind("<Return>", lambda e, i=idx: self._on_pad_edited(i))
            sp_gain.bind("<FocusOut>", lambda e, i=idx: self._on_pad_edited(i))

            v_loop = tk.BooleanVar(value=slot.loop)
            self.pad_loop_vars.append(v_loop)
            ttk.Checkbutton(
                row_ctrl,
                text="Loop",
                variable=v_loop,
                command=lambda i=idx: self._on_pad_edited(i),
            ).pack(side="right")

        self.lbl_status = tk.Label(
            self.root,
            text=self.status_text,
            font=("Arial", 9, "bold"),
            fg="#334155",
            anchor="w",
        )
        self.lbl_status.pack(fill="x", padx=12, pady=(4, 8))
    def _bind_hotkeys(self) -> None:
        for idx in range(NUM_PADS):
            self.root.bind(f"<F{idx + 1}>", lambda e, i=idx: self.toggle_pad(i))
        self.root.bind("<Escape>", lambda e: self.stop_all_jingles())

    def _persist_ui_settings(self) -> None:
        try:
            self.cfg.master_gain_db = max(-36.0, min(12.0, float(self.var_master_gain.get().replace(",", "."))))
        except ValueError:
            pass
        try:
            self.cfg.fade_out_ms = max(0, min(2000, int(self.var_fade_ms.get().strip())))
        except ValueError:
            pass
        self.var_master_gain.set(f"{self.cfg.master_gain_db:.1f}")
        self.var_fade_ms.set(str(self.cfg.fade_out_ms))
        try:
            save_jingle_config(self.cfg)
        except OSError:
            pass

    def _sync_pad_label_live(self, idx: int) -> None:
        txt = self.pad_name_vars[idx].get()
        if txt.strip():
            self.pad_buttons[idx].configure(text=txt.strip())

    def _rename_pad_dialog(self, idx: int) -> None:
        from tkinter import simpledialog
        cur = self.cfg.pads[idx].label
        new_name = simpledialog.askstring(
            f"Rinomina Pad F{idx + 1}",
            f"Nuovo nome per il tasto F{idx + 1}:",
            initialvalue=cur,
            parent=self.root,
        )
        if new_name is not None and new_name.strip():
            self.pad_name_vars[idx].set(new_name.strip())
            self._on_pad_edited(idx)

    def _on_pad_edited(self, idx: int) -> None:
        slot = self.cfg.pads[idx]

        new_lbl = self.pad_name_vars[idx].get().strip() or f"Pad {idx + 1:02d}"
        slot.label = new_lbl
        self.pad_name_vars[idx].set(new_lbl)
        self.pad_buttons[idx].configure(text=new_lbl)
        try:
            slot.gain_db = max(-36.0, min(12.0, float(self.pad_gain_vars[idx].get().replace(",", "."))))
        except ValueError:
            pass
        self.pad_gain_vars[idx].set(f"{slot.gain_db:.1f}")
        slot.loop = bool(self.pad_loop_vars[idx].get())
        self._persist_ui_settings()

    def _browse_pad_file(self, idx: int) -> None:
        path = filedialog.askopenfilename(
            title=f"Seleziona Audio per {self.cfg.pads[idx].label}",
            filetypes=[
                ("Audio", "*.mp3 *.wav *.flac *.ogg *.opus *.m4a *.aac"),
                ("Tutti i file", "*.*"),
            ],
        )
        if not path:
            return
        slot = self.cfg.pads[idx]
        slot.file_path = path
        base = os.path.splitext(os.path.basename(path))[0]
        if slot.label.startswith("Pad ") and base:
            slot.label = base[:24]
            self.pad_name_vars[idx].set(slot.label)
            self.pad_buttons[idx].configure(text=slot.label)
        self.pad_file_lbls[idx].configure(text=os.path.basename(path))
        self._persist_ui_settings()

    def _set_pad_visual(self, idx: int, playing: bool) -> None:
        if playing:
            self.pad_buttons[idx].configure(bg="#0284c7", fg="#ffffff")
        else:
            self.pad_buttons[idx].configure(bg="#1e293b", fg="#f8fafc")

    def _on_player_finished(self, idx: int) -> None:
        def _ui_reset():
            self.active_players.pop(idx, None)
            self._set_pad_visual(idx, False)
            if not self.active_players:
                self.lbl_status.configure(text="Pronto — Nessun jingle in onda.", fg="#334155")

        try:
            self.root.after(0, _ui_reset)
        except RuntimeError:
            pass

    def toggle_pad(self, idx: int) -> None:
        self._on_pad_edited(idx)
        existing = self.active_players.pop(idx, None)
        if existing is not None:
            existing.stop(fade_ms=self.cfg.fade_out_ms)
            self._set_pad_visual(idx, False)
            self.lbl_status.configure(text=f"Fermato: {self.cfg.pads[idx].label}", fg="#334155")
            return

        slot = self.cfg.pads[idx]
        if not slot.file_path:
            self._browse_pad_file(idx)
            if not slot.file_path:
                return

        sr = int(get_jack_sample_rate() or 48000)
        player = JinglePlayerInstance(
            slot_idx=idx,
            slot=slot,
            master_gain_db=self.cfg.master_gain_db,
            sample_rate=sr,
            on_finished_cb=self._on_player_finished,
        )
        ok, msg = player.start()
        if ok:
            self.active_players[idx] = player
            self._set_pad_visual(idx, True)
            self.lbl_status.configure(text=msg, fg="#007a78")
        else:
            messagebox.showerror("Errore Jingle Pad", msg)

    def stop_all_jingles(self) -> None:
        fade = max(0, int(self.cfg.fade_out_ms))
        items = list(self.active_players.items())
        self.active_players.clear()
        for idx, pl in items:
            pl.stop(fade_ms=fade)
            self._set_pad_visual(idx, False)
        self.lbl_status.configure(text="Tutti i jingle fermati.", fg="#334155")

    def _open_jingle_eq(self) -> None:
        if self.eq_proc is not None and self.eq_proc.poll() is None:
            messagebox.showinfo("EQ Jingle Già Aperto", "La finestra Equalizzatore Jingle è già aperta.")
            return
        eq_script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "SonoBeam_eq.py")
        if not os.path.exists(eq_script):
            messagebox.showerror("File Mancante", f"Non trovato: {eq_script}")
            return
        try:
            self.eq_proc = subprocess.Popen([sys.executable, eq_script, "--jingle"])
        except OSError as exc:
            messagebox.showerror("Errore Avvio EQ", f"Impossibile aprire EQ Jingle:\n{exc}")

    def on_close(self) -> None:
        self.stop_all_jingles()
        if self.eq_proc is not None and self.eq_proc.poll() is None:
            try:
                self.eq_proc.terminate()
                self.eq_proc.wait(timeout=1.2)
            except subprocess.TimeoutExpired:
                self.eq_proc.kill()
            except OSError:
                pass
        from sonobeam_jack import close_native_jack_probe
        close_native_jack_probe()
        self.root.destroy()


def main() -> None:
    root = tk.Tk()
    app = SonoBeamJingleApp(root)
    root.protocol("WM_DELETE_WINDOW", app.on_close)

    def _on_term(_signum, _frame):
        try:
            root.after(0, app.on_close)
        except RuntimeError:
            pass

    signal.signal(signal.SIGTERM, _on_term)
    signal.signal(signal.SIGINT, _on_term)
    root.mainloop()


if __name__ == "__main__":
    main()
