#!/usr/bin/env python3
"""
sonobeam_hal.py - Hardware & OS Abstraction Layer per SonoBeam
Supporta nativamente NetBSD, FreeBSD, OpenBSD e Linux.
"""

import os
import re
import shutil
import subprocess
import sys
from typing import List, Optional, Tuple


class BaseAudioHAL:
    os_name: str = "POSIX"
    backend_label: str = "Kernel Audio [16-bit]"
    default_device: str = "/dev/audio"
    default_mic1: str = "/dev/audio1"
    default_mic2: str = "/dev/audio2"
    default_mic3: str = "/dev/audio3"
    default_mic4: str = "/dev/audio4"
    default_loopback: str = "/dev/pad0"
    supports_kernel_config: bool = False
    supports_pad_loopback: bool = False
    diag_button_label: str = "Verifica Dispositivo Audio"
    jack_drivers: List[str] = ["dummy"]

    def detect_capture_devices(self) -> List[Tuple[str, str]]:
        return []

    def voip_platform_presets(self) -> List[Tuple[str, str]]:
        """Restituisce (nome_visualizzato, identificativo_tecnico) per i canali Mix-Minus VoIP."""
        return [
            ("Telegram Desktop", "telegram"),
            ("WhatsApp / Browser (WebRTC)", "browser"),
            ("Discord", "discord"),
            ("Zoom / Meet / Jitsi", "voip_all"),
            ("Porta JACK / Device Manuale", "manual"),
        ]

    def setup_voip_channel(self, ch_idx: int, preset_id: str, sample_rate: int = 48000) -> Tuple[str, str]:
        """Prepara i nodi/device virtuali per il canale VoIP ch_idx (1..4). Ritorna (in_target, out_target)."""
        return "", ""

    def teardown_voip_channel(self, ch_idx: int) -> None:
        """Rimuove eventuali nodi virtuali VoIP creati per ch_idx (1..4)."""
        return None

    def prepare_capture_device(self, dev: str, rate: int, channels: int, blk_ms: int = 20) -> bool:
        return True

    def read_device_status(self, dev: str) -> str:
        return f"Diagnostica kernel diretta non richiesta su {self.os_name} (dispositivo: {dev})."

    def is_device_available(self, dev: str) -> bool:
        return bool(dev and dev.strip())

    def watch_audio_device_events(self, stop_event, on_change_callback) -> None:
        """Attende eventi di hot-plug audio dal sistema operativo senza polling continuo."""
        return None

    def wrap_jack_cmd(self, cmd: List[str]) -> List[str]:

        """Prepone eventuali wrapper JACK di sistema (es. pw-jack su Kubuntu/PipeWire)."""
        return cmd

    def uses_system_jack_daemon(self) -> bool:
        """True se il server JACK è già gestito dal sistema (es. PipeWire su Kubuntu)."""
        return False

    def apply_clock_source(self, clock_source: str, sample_rate: int = 48000) -> Tuple[bool, str]:
        """Configura la sorgente clock master ('audio' = scheda audio, 'system' = timer di sistema)."""
        src = (clock_source or "audio").strip().lower()
        if src == "system":
            return True, f"Clock di Sistema attivo (driver dummy silenzioso @ {sample_rate} Hz — uscite hardware escluse)."
        return True, f"Clock Scheda Audio attivo (driver {self.jack_drivers[0]} @ {sample_rate} Hz — ascolto hardware abilitato)."

    def is_hardware_playback_port(self, port_name: str) -> bool:
        """Identifica porte di uscita hardware (casse/cuffie) su JACK/PipeWire."""
        low = port_name.lower()
        return low.startswith((
            "system:playback",
            "alsa_output.",
            "oss_output.",
            "sndio_output.",
            "sun_output.",
        ))

    def is_hardware_input_port(self, port_name: str) -> bool:
        """Identifica porte di ingresso fisico/microfonico da non agganciare mai come musica."""
        low = port_name.lower()
        return low.startswith((
            "system:capture",
            "alsa_input.",
            "oss_input.",
            "sndio_input.",
            "sun_input.",
        ))

    def preferred_jack_source_client(self, clients: List[str]) -> str:
        """Restituisce il client sorgente prioritario tra quelli rilevati (escludendo ingressi hardware)."""
        valid = [c for c in clients if not self.is_hardware_input_port(c)]
        if not valid:
            return ""
        return next((c for c in valid if "strawberry" in c.lower()), valid[0])


    def jack_backend_status(self) -> Optional[str]:
        """Restituisce lo stato testuale delle porte (None = usa jack_lsp standard)."""
        return None

    def read_native_jack_graph(self):
        """Restituisce (raw, out_ports, in_ports, links) se gestito nativamente (None = usa jack_lsp)."""
        return None

    def get_native_jack_sample_rate(self):
        """Restituisce il sample rate del server (None = usa jack_samplerate)."""
        return None

    def connect_jack_ports(self, src: str, dst: str) -> bool:
        """Collega due porte JACK/PipeWire tramite libjack C nativa (fallback jack_connect)."""
        try:
            from sonobeam_jack import native_jack_link
            nat = native_jack_link(src, dst, connect=True)
            if nat is True:
                return True
        except Exception:
            pass
        conn_bin = shutil.which("jack_connect")
        if not conn_bin:
            return False
        try:
            res = subprocess.run(
                self.wrap_jack_cmd([conn_bin, src, dst]),
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=1.0, check=False
            )
            return res.returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False

    def disconnect_jack_ports(self, src: str, dst: str) -> bool:
        """Scollega due porte JACK/PipeWire tramite libjack C nativa (fallback jack_disconnect)."""
        try:
            from sonobeam_jack import native_jack_link
            nat = native_jack_link(src, dst, connect=False)
            if nat is True:
                return True
        except Exception:
            pass
        disc_bin = shutil.which("jack_disconnect")
        if not disc_bin:
            return False
        try:
            res = subprocess.run(
                self.wrap_jack_cmd([disc_bin, src, dst]),
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=1.0, check=False
            )
            return res.returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False


    def build_ffmpeg_input_args(self, dev: str, rate: int, channels: int, queue_size: int = 0) -> List[str]:
        raise NotImplementedError

    def build_jackd_args(

        self, jackd_bin: str, driver: str, sample_rate: int, period: int, nperiods: int, device: str, realtime: bool
    ) -> List[str]:
        drv = (driver or self.jack_drivers[0]).strip().lower()
        cmd = [jackd_bin]
        if realtime:
            cmd.append("-R")
        if drv == "dummy":
            cmd += ["-d", "dummy", "-r", str(sample_rate), "-p", str(period)]
        else:
            cmd += self._driver_specific_jackd_args(drv, sample_rate, period, nperiods, device)
        return cmd

    def _driver_specific_jackd_args(
        self, driver: str, sample_rate: int, period: int, nperiods: int, device: str
    ) -> List[str]:
        return ["-d", "dummy", "-r", str(sample_rate), "-p", str(period)]


class NetBSDHAL(BaseAudioHAL):
    os_name = "NetBSD"
    backend_label = "NetBSD Kernel audio(4) / pad(4) [16-bit s16le]"
    default_device = "/dev/audio"
    default_mic1 = "/dev/audio1"
    default_mic2 = "/dev/audio2"
    default_mic3 = "/dev/audio3"
    default_mic4 = "/dev/audio4"
    default_loopback = "/dev/pad0"
    supports_kernel_config = True
    supports_pad_loopback = True
    jack_drivers = ["sun", "dummy"]

    def setup_voip_channel(self, ch_idx: int, preset_id: str, sample_rate: int = 48000) -> Tuple[str, str]:
        return f"/dev/pad{ch_idx}", f"/dev/pad{ch_idx + 4}"

    def _supports_capture(self, dev_path: str) -> bool:
        audioctl_bin = shutil.which("audioctl")
        if not audioctl_bin:
            return os.path.exists(dev_path)
        try:
            res = subprocess.run(
                [audioctl_bin, "-d", dev_path, "props"],
                capture_output=True, text=True, timeout=1.5, check=False
            )
            return res.returncode == 0 and ("capture" in res.stdout.lower())
        except (OSError, subprocess.SubprocessError):
            return False

    def detect_capture_devices(self) -> List[Tuple[str, str]]:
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
                        if (idx >= 1 or "usb" in low) and ("rec" in low or self._supports_capture(dev_path)):
                            found.append((dev_path, desc))
            except (OSError, subprocess.SubprocessError):
                pass
        if not found:
            for idx in (1, 2, 3, 4):
                dev = f"/dev/audio{idx}"
                if os.path.exists(dev) and self._supports_capture(dev):
                    found.append((dev, f"Dispositivo Audio USB #{idx}"))
        return found

    def prepare_capture_device(self, dev: str, rate: int, channels: int, blk_ms: int = 20) -> bool:
        audioctl_bin = shutil.which("audioctl")
        if not audioctl_bin:
            return False
        safe_blk = max(5, min(200, int(blk_ms)))
        cmd = [
            audioctl_bin, "-d", dev, "-w",
            f"record.rate={int(rate)}",
            f"record.channels={int(channels)}",
            "record.precision=16",
            "record.encoding=slinear_le",
            f"record.blk_ms={safe_blk}",
        ]
        try:
            res = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=2.0, check=False)
            if res.returncode != 0:
                res = subprocess.run(cmd[:-1], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=2.0, check=False)
            return res.returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False

    def read_device_status(self, dev: str) -> str:
        audioctl_bin = shutil.which("audioctl")
        if not audioctl_bin:
            return f"audioctl non trovato (dispositivo: {dev})."
        try:
            res = subprocess.run([audioctl_bin, "-d", dev, "-a"], capture_output=True, text=True, timeout=2.5, check=False)
            lines = [line.strip() for line in res.stdout.splitlines() if line.strip()]
            return "\n".join(lines[:28]) if lines else f"Nessun dato da audioctl su {dev}."
        except (OSError, subprocess.SubprocessError) as exc:
            return f"Errore audioctl ({dev}): {exc}"

    def is_device_available(self, dev: str) -> bool:
        if not dev or not os.path.exists(dev):
            return False
        try:
            fd = os.open(dev, os.O_RDONLY | os.O_NONBLOCK)
            os.close(fd)
            return True
        except OSError:
            return False

    def build_ffmpeg_input_args(self, dev: str, rate: int, channels: int, queue_size: int = 0) -> List[str]:
        args: List[str] = []
        if queue_size > 0:
            args += ["-thread_queue_size", str(queue_size)]
        args += ["-f", "s16le", "-ar", str(rate), "-ac", str(channels), "-i", dev]
        return args

    def watch_audio_device_events(self, stop_event, on_change_callback) -> None:
        """Attende eventi kernel / hot-plug audio su NetBSD senza polling CPU."""
        import select
        import socket
        try:
            sock = socket.socket(socket.AF_ROUTE, socket.SOCK_RAW)
            sock.setblocking(False)
        except OSError:
            return
        try:
            while not stop_event.is_set():
                rlist, _, _ = select.select([sock], [], [], 1.0)
                if stop_event.is_set():
                    break
                if rlist:
                    try:
                        os.read(sock.fileno(), 4096)
                    except OSError:
                        pass
                    on_change_callback()
        finally:
            try:
                sock.close()
            except OSError:
                pass

    def _driver_specific_jackd_args(
        self, driver: str, sample_rate: int, period: int, nperiods: int, device: str
    ) -> List[str]:
        dev = (device or self.default_device).strip()
        return ["-d", "sun", "-d", dev, "-r", str(sample_rate), "-p", str(period), "-n", str(nperiods)]

    def _stop_pad_bridge(self) -> None:
        bridge = getattr(self, "_pad_bridge", None)
        proc = getattr(self, "_pad_ffmpeg_proc", None)
        self._pad_bridge = None
        self._pad_ffmpeg_proc = None
        if bridge is not None:
            try:
                bridge.close()
            except Exception:
                pass
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=1.0)
            except (subprocess.TimeoutExpired, OSError):
                try:
                    proc.kill()
                except OSError:
                    pass

    def apply_clock_source(self, clock_source: str, sample_rate: int = 48000) -> Tuple[bool, str]:
        src = (clock_source or "audio").strip().lower()
        rate = max(8000, min(192000, int(sample_rate)))
        if src == "system":
            if not getattr(self, "_pad_atexit_ok", False):
                import atexit
                atexit.register(self._stop_pad_bridge)
                self._pad_atexit_ok = True
            existing = getattr(self, "_pad_ffmpeg_proc", None)
            if (existing is None or existing.poll() is not None) and os.path.exists("/dev/pad0"):
                self._stop_pad_bridge()
                ff_bin = shutil.which("ffmpeg6") or shutil.which("ffmpeg") or shutil.which("ffmpeg4")
                if ff_bin:
                    try:
                        from sonobeam_jack import JackDuplexBridge, is_native_libjack_available
                        if is_native_libjack_available():
                            cmd = [
                                ff_bin, "-hide_banner", "-nostats", "-loglevel", "error",
                                "-f", "s16le", "-ar", str(rate), "-ac", "2", "-i", "/dev/pad0",
                                "-f", "f32le", "-ar", str(rate), "-ac", "2", "pipe:1",
                            ]
                            proc = subprocess.Popen(
                                cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0
                            )
                            self._pad_ffmpeg_proc = proc
                            self._pad_bridge = JackDuplexBridge("SonoBeam_Pad_Bridge", [], [("", 2)], proc)
                    except Exception:
                        self._stop_pad_bridge()
            return True, f"Clock di Sistema attivo (driver dummy + /dev/pad0 @ {rate} Hz — uscite hardware escluse)."

        self._stop_pad_bridge()
        return True, f"Clock Scheda Audio attivo (driver {self.jack_drivers[0]} @ {rate} Hz — ascolto hardware abilitato)."

class FreeBSDHAL(BaseAudioHAL):

    os_name = "FreeBSD"
    backend_label = "FreeBSD OSS /dev/dsp [16-bit s16le]"
    default_device = "/dev/dsp"
    default_mic1 = "/dev/dsp1"
    default_mic2 = "/dev/dsp2"
    default_mic3 = "/dev/dsp3"
    default_mic4 = "/dev/dsp4"
    default_loopback = "/dev/dsp0"
    jack_drivers = ["oss", "dummy"]

    def setup_voip_channel(self, ch_idx: int, preset_id: str, sample_rate: int = 48000) -> Tuple[str, str]:
        return f"/dev/dsp.voip{ch_idx}_in", f"/dev/dsp.voip{ch_idx}_out"

    def detect_capture_devices(self) -> List[Tuple[str, str]]:
        found: List[Tuple[str, str]] = []
        if os.path.exists("/dev/sndstat"):
            try:
                with open("/dev/sndstat", "r", encoding="utf-8", errors="ignore") as fp:
                    for line in fp:
                        m = re.match(r"^pcm(\d+):\s*<([^>]+)>.*\(.*rec.*\)", line, re.IGNORECASE)
                        if m:
                            idx, desc = m.groups()
                            if "hdmi" not in desc.lower():
                                found.append((f"/dev/dsp{idx}", desc.strip()))
            except OSError:
                pass
        return found

    def read_device_status(self, dev: str) -> str:
        if os.path.exists("/dev/sndstat"):
            try:
                with open("/dev/sndstat", "r", encoding="utf-8", errors="ignore") as fp:
                    return fp.read(2000).strip()
            except OSError:
                pass
        return f"Dispositivo FreeBSD OSS: {dev}"

    def is_device_available(self, dev: str) -> bool:
        if not dev or not os.path.exists(dev):
            return False
        try:
            fd = os.open(dev, os.O_RDONLY | os.O_NONBLOCK)
            os.close(fd)
            return True
        except OSError:
            return False

    def build_ffmpeg_input_args(self, dev: str, rate: int, channels: int, queue_size: int = 0) -> List[str]:
        args: List[str] = []
        if queue_size > 0:
            args += ["-thread_queue_size", str(queue_size)]
        args += ["-f", "oss", "-ar", str(rate), "-ac", str(channels), "-i", dev]
        return args

    def _driver_specific_jackd_args(
        self, driver: str, sample_rate: int, period: int, nperiods: int, device: str
    ) -> List[str]:
        dev = (device or self.default_device).strip()
        return ["-d", "oss", "-C", dev, "-P", dev, "-r", str(sample_rate), "-p", str(period), "-n", str(nperiods)]


class OpenBSDHAL(BaseAudioHAL):
    os_name = "OpenBSD"
    backend_label = "OpenBSD sndio (snd/0) [16-bit]"
    default_device = "snd/0"
    default_mic1 = "snd/1"
    default_mic2 = "snd/2"
    default_mic3 = "snd/3"
    default_mic4 = "snd/4"
    default_loopback = "snd/0.mon"
    jack_drivers = ["sndio", "dummy"]

    def setup_voip_channel(self, ch_idx: int, preset_id: str, sample_rate: int = 48000) -> Tuple[str, str]:
        return f"snd/{ch_idx}.mon", f"snd/{ch_idx}"

    def detect_capture_devices(self) -> List[Tuple[str, str]]:
        found: List[Tuple[str, str]] = []
        sndioctl_bin = shutil.which("sndioctl")
        if sndioctl_bin:
            for idx in range(4):
                dev = f"snd/{idx}"
                try:
                    res = subprocess.run(
                        [sndioctl_bin, "-f", dev, "input.level"],
                        capture_output=True, text=True, timeout=1.0, check=False
                    )
                    if res.returncode == 0:
                        found.append((dev, f"Dispositivo sndio #{idx} ({dev})"))
                except (OSError, subprocess.SubprocessError):
                    pass
        return found

    def read_device_status(self, dev: str) -> str:
        sndioctl_bin = shutil.which("sndioctl")
        if not sndioctl_bin:
            return f"sndioctl non trovato (dispositivo: {dev})."
        try:
            res = subprocess.run([sndioctl_bin, "-f", dev], capture_output=True, text=True, timeout=2.0, check=False)
            return res.stdout.strip() or f"Nessun dato da sndioctl su {dev}."
        except (OSError, subprocess.SubprocessError) as exc:
            return f"Errore sndioctl ({dev}): {exc}"

    def is_device_available(self, dev: str) -> bool:
        if not dev or not dev.strip():
            return False
        sndioctl_bin = shutil.which("sndioctl")
        if not sndioctl_bin:
            return True
        try:
            res = subprocess.run(
                [sndioctl_bin, "-f", dev.strip(), "input.level"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=1.0, check=False
            )
            return res.returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False

    def build_ffmpeg_input_args(self, dev: str, rate: int, channels: int, queue_size: int = 0) -> List[str]:
        args: List[str] = []
        if queue_size > 0:
            args += ["-thread_queue_size", str(queue_size)]
        args += ["-f", "sndio", "-ar", str(rate), "-ac", str(channels), "-i", dev]
        return args

    def _driver_specific_jackd_args(
        self, driver: str, sample_rate: int, period: int, nperiods: int, device: str
    ) -> List[str]:
        dev = (device or self.default_device).strip()
        return ["-d", "sndio", "-d", dev, "-r", str(sample_rate), "-p", str(period)]


class LinuxHAL(BaseAudioHAL):
    os_name = "Kubuntu / Linux"
    backend_label = "Linux ALSA [16-bit s16le]"
    default_device = "default"
    default_mic1 = "hw:1,0"
    default_mic2 = "hw:2,0"
    default_mic3 = "hw:3,0"
    default_mic4 = "hw:4,0"
    default_loopback = "hw:Loopback,1,0"
    diag_button_label = "Verifica Grafo Live (pw-top)"
    jack_drivers = ["pipewire", "alsa", "dummy"]

    def __init__(self) -> None:
        import atexit
        atexit.register(self._stop_virtual_sink_proc)

    def _find_module_by_prop(self, pactl_bin: str, token: str) -> List[str]:
        found: List[str] = []
        try:
            res = subprocess.run([pactl_bin, "list", "short", "modules"], capture_output=True, text=True, timeout=1.5, check=False)
            if res.returncode == 0:
                for line in res.stdout.splitlines():
                    if token in line:
                        parts = line.split("\t")
                        if parts and parts[0].strip().isdigit():
                            found.append(parts[0].strip())
        except (OSError, subprocess.SubprocessError):
            pass
        return found

    def _route_voip_app_stream(self, pactl_bin: str, preset_id: str, target_sink: str) -> None:
        bin_map = {
            "telegram": ("telegram",),
            "discord": ("discord", "vesktop", "webcord"),
            "browser": ("firefox", "chromium", "chrome", "brave", "vivaldi", "librewolf"),
            "voip_all": ("telegram", "discord", "zoom", "teams", "skype", "firefox", "chromium", "chrome", "brave"),
        }
        keywords = bin_map.get(preset_id, ())
        if not keywords:
            return
        try:
            res = subprocess.run([pactl_bin, "list", "sink-inputs"], capture_output=True, text=True, timeout=2.0, check=False)
            if res.returncode != 0:
                return
            cur_id = ""
            cur_blob = ""
            for raw in res.stdout.splitlines() + ["Sink Input #END"]:
                st = raw.strip()
                if st.startswith("Sink Input #"):
                    if cur_id and any(k in cur_blob.lower() for k in keywords):
                        subprocess.run([pactl_bin, "move-sink-input", cur_id, target_sink], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=1.0, check=False)
                    cur_id = st.split("#", 1)[1].strip()
                    cur_blob = ""
                else:
                    cur_blob += " " + st
        except (OSError, subprocess.SubprocessError):
            pass

    def setup_voip_channel(self, ch_idx: int, preset_id: str, sample_rate: int = 48000) -> Tuple[str, str]:
        pactl_bin = shutil.which("pactl")
        in_sink = f"SonoBeam_VoIP_In_{ch_idx}"
        out_mic = f"SonoBeam_VoIP_Mic_{ch_idx}"
        if not pactl_bin:
            return f"{in_sink}.monitor", out_mic
        rate = max(8000, min(192000, int(sample_rate)))
        if not self._find_module_by_prop(pactl_bin, f"sink_name={in_sink}"):
            subprocess.run(
                [
                    pactl_bin, "load-module", "module-null-sink",
                    f"sink_name={in_sink}", f"rate={rate}", "channels=2",
                    f"sink_properties='device.description=\"SonoBeam_Ospite_Ch{ch_idx}\" node.always-process=true'",
                ],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=1.5, check=False,
            )
        if not self._find_module_by_prop(pactl_bin, f"sink_name={out_mic}"):
            subprocess.run(
                [
                    pactl_bin, "load-module", "module-null-sink",
                    "media.class=Audio/Source/Virtual",
                    f"sink_name={out_mic}", f"rate={rate}", "channels=2",
                    f"sink_properties='device.description=\"SonoBeam_MixMinus_Ch{ch_idx}\" node.always-process=true'",
                ],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=1.5, check=False,
            )
        if preset_id and preset_id != "manual":
            self._route_voip_app_stream(pactl_bin, preset_id, in_sink)
        return f"{in_sink}:monitor_", f"{out_mic}:input_"

    def teardown_voip_channel(self, ch_idx: int) -> None:
        pactl_bin = shutil.which("pactl")
        if not pactl_bin:
            return
        for tok in (f"sink_name=SonoBeam_VoIP_In_{ch_idx}", f"sink_name=SonoBeam_VoIP_Mic_{ch_idx}"):
            for mod_id in self._find_module_by_prop(pactl_bin, tok):
                subprocess.run([pactl_bin, "unload-module", mod_id], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=1.5, check=False)

    def _pw_jack_bin(self) -> str:
        return shutil.which("pw-jack") or ""

    def _pw_link_bin(self) -> str:
        return shutil.which("pw-link") or ""

    def uses_system_jack_daemon(self) -> bool:
        return bool(self._pw_jack_bin() or self._pw_link_bin())

    def wrap_jack_cmd(self, cmd: List[str]) -> List[str]:
        pw_bin = self._pw_jack_bin()
        if pw_bin and cmd and cmd[0] != pw_bin:
            return [pw_bin] + cmd
        return cmd

    def preferred_jack_source_client(self, clients: List[str]) -> str:
        if not clients:
            return ""
        return next((c for c in clients if "strawberry" in c.lower()), clients[0])


    def jack_backend_status(self) -> Optional[str]:
        pw_link = self._pw_link_bin()
        if pw_link:
            try:
                res = subprocess.run([pw_link, "-iol"], capture_output=True, text=True, timeout=2.0, check=False)
                if res.returncode == 0:
                    lines = [ln.rstrip() for ln in res.stdout.splitlines() if ln.strip() and "midi" not in ln.lower()]
                    return "\n".join(lines[:36]) if lines else "PipeWire attivo (nessuna porta audio registrata)."
            except (OSError, subprocess.SubprocessError):
                pass
        return None

    def read_native_jack_graph(self):
        pw_link = self._pw_link_bin()
        if not pw_link:
            return None
        try:
            res_o = subprocess.run([pw_link, "-o"], capture_output=True, text=True, timeout=1.5, check=False)
            if res_o.returncode != 0:
                return None
            res_il = subprocess.run([pw_link, "-il"], capture_output=True, text=True, timeout=1.5, check=False)
            if res_il.returncode != 0:
                return None
        except (OSError, subprocess.SubprocessError):
            return None

        out_ports = [ln.strip() for ln in res_o.stdout.splitlines() if ln.strip() and "midi" not in ln.lower()]
        in_ports: List[str] = []
        links = set()
        cur_port = None
        for raw in res_il.stdout.splitlines():
            if not raw.startswith((" ", "\t")):
                cur_port = raw.strip()
                if cur_port and "midi" not in cur_port.lower():
                    in_ports.append(cur_port)
            elif cur_port:
                st = raw.strip()
                if st.startswith("|<-"):
                    src = st[3:].strip()
                    if src:
                        links.add((src, cur_port))
                        links.add((cur_port, src))
                elif st.startswith("|->"):
                    dst = st[3:].strip()
                    if dst:
                        links.add((cur_port, dst))
                        links.add((dst, cur_port))
        raw_sig = "\n".join(out_ports) + "\n" + "\n".join(in_ports) + "\n" + res_il.stdout
        return raw_sig, out_ports, in_ports, links

    def get_native_jack_sample_rate(self):
        pw_meta = shutil.which("pw-metadata")
        if not pw_meta:
            return None
        try:
            res = subprocess.run([pw_meta, "-n", "settings"], capture_output=True, text=True, timeout=1.5, check=False)
            if res.returncode == 0:
                m_force = re.search(r"clock\.force-rate'\s+value:'(\d+)'", res.stdout)
                if m_force and int(m_force.group(1)) > 0:
                    return int(m_force.group(1))
                m_rate = re.search(r"clock\.rate'\s+value:'(\d+)'", res.stdout)
                if m_rate and int(m_rate.group(1)) > 0:
                    return int(m_rate.group(1))
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
        return None

    def _stop_virtual_sink_proc(self) -> None:
        pactl_bin = shutil.which("pactl")
        if pactl_bin:
            for mod_id in self._find_module_by_prop(pactl_bin, "SonoBeam_Virtual_Out"):
                try:
                    subprocess.run(
                        [pactl_bin, "unload-module", mod_id],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=1.0, check=False
                    )
                except (OSError, subprocess.SubprocessError):
                    pass

    def _set_alsa_cards_enabled(self, pactl_bin: str, enable: bool) -> None:
        env_c = dict(os.environ, LC_ALL="C")
        try:
            res = subprocess.run(
                [pactl_bin, "list", "cards"],
                capture_output=True, text=True, env=env_c, timeout=2.0, check=False
            )
            if res.returncode != 0:
                return
            cards: List[Tuple[str, str, List[str]]] = []
            c_name, c_act, c_profs, in_profs = "", "", [], False
            for raw in res.stdout.splitlines():
                st = raw.strip()
                if st.startswith("Name:"):
                    if c_name:
                        cards.append((c_name, c_act, c_profs))
                    c_name, c_act, c_profs, in_profs = st.split(":", 1)[1].strip(), "", [], False
                elif st.startswith("Profiles:"):
                    in_profs = True
                elif st.startswith("Active Profile:"):
                    in_profs = False
                    c_act = st.split(":", 1)[1].strip()
                elif in_profs and ":" in st and not st.startswith("Part of"):
                    p_key = st.split(":", 1)[0].strip()
                    if p_key:
                        c_profs.append(p_key)
            if c_name:
                cards.append((c_name, c_act, c_profs))

            for name, act, profs in cards:
                if not name.startswith("alsa_card."):
                    continue
                if not enable:
                    if act and act != "off":
                        subprocess.run(
                            [pactl_bin, "set-card-profile", name, "off"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env_c, timeout=1.5, check=False
                        )
                elif act == "off":
                    non_off = [p for p in profs if p != "off"]
                    target = next(
                        (p for p in non_off if p == "HiFi" or "analog-stereo" in p),
                        non_off[0] if non_off else "",
                    )
                    if target:
                        subprocess.run(
                            [pactl_bin, "set-card-profile", name, target],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env_c, timeout=1.5, check=False
                        )
        except (OSError, subprocess.SubprocessError):
            pass

    def _find_first_hardware_sink(self, pactl_bin: str) -> Optional[str]:
        try:
            res = subprocess.run(
                [pactl_bin, "list", "short", "sinks"],
                capture_output=True, text=True, timeout=1.5, check=False
            )
            if res.returncode == 0:
                for line in res.stdout.splitlines():
                    parts = line.split("\t")
                    if len(parts) >= 2:
                        sname = parts[1].strip()
                        if sname and "SonoBeam" not in sname and "null" not in sname.lower() and "dummy" not in sname.lower():
                            return sname
        except (OSError, subprocess.SubprocessError):
            pass
        return None

    def apply_clock_source(self, clock_source: str, sample_rate: int = 48000) -> Tuple[bool, str]:
        from sonobeam_common import config_file_lock
        with config_file_lock():
            return self._apply_clock_source_locked(clock_source, sample_rate)

    def _apply_clock_source_locked(self, clock_source: str, sample_rate: int = 48000) -> Tuple[bool, str]:
        import time as _time
        src = (clock_source or "audio").strip().lower()
        rate = max(8000, min(192000, int(sample_rate)))
        pw_meta = shutil.which("pw-metadata")
        pactl_bin = shutil.which("pactl")

        if src == "system":
            if pw_meta:
                try:
                    subprocess.run(
                        [pw_meta, "-n", "settings", "0", "clock.force-rate", str(rate)],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=1.5, check=False
                    )
                except (OSError, subprocess.SubprocessError):
                    pass

            if pactl_bin:
                self._set_alsa_cards_enabled(pactl_bin, enable=False)
                if not self._find_module_by_prop(pactl_bin, "sink_name=SonoBeam_Virtual_Out"):
                    try:
                        subprocess.run(
                            [
                                pactl_bin, "load-module", "module-null-sink",
                                "sink_name=SonoBeam_Virtual_Out",
                                f"rate={rate}",
                                "channels=2",
                                'sink_properties=device.description="SonoBeam_Virtual_Out"',
                            ],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=1.5, check=False
                        )
                    except (OSError, subprocess.SubprocessError):
                        pass

            if pactl_bin:
                for _ in range(10):
                    _time.sleep(0.05)
                    res_s = subprocess.run(
                        [pactl_bin, "list", "short", "sinks"],
                        capture_output=True, text=True, timeout=1.0, check=False
                    )
                    if "SonoBeam_Virtual_Out" in res_s.stdout:
                        subprocess.run(
                            [pactl_bin, "set-default-sink", "SonoBeam_Virtual_Out"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=1.0, check=False
                        )
                        break

            return True, f"Clock di Sistema attivo ({rate} Hz): scheda spenta, uscita di sistema su SonoBeam Virtual Out."

        if pw_meta:
            try:
                subprocess.run(
                    [pw_meta, "-n", "settings", "0", "clock.force-rate", "0"],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=1.5, check=False
                )
            except (OSError, subprocess.SubprocessError):
                pass

        if pactl_bin:
            self._set_alsa_cards_enabled(pactl_bin, enable=True)
            hw_sink = None
            for _ in range(15):
                _time.sleep(0.10)
                hw_sink = self._find_first_hardware_sink(pactl_bin)
                if hw_sink:
                    break
            self._stop_virtual_sink_proc()
            if hw_sink:
                try:
                    subprocess.run(
                        [pactl_bin, "suspend-sink", hw_sink, "0"],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=1.5, check=False
                    )
                    subprocess.run(
                        [pactl_bin, "set-default-sink", hw_sink],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=1.5, check=False
                    )
                except (OSError, subprocess.SubprocessError):
                    pass
                try:
                    res_src = subprocess.run(
                        [pactl_bin, "list", "short", "sources"],
                        capture_output=True, text=True, timeout=1.5, check=False
                    )
                    if res_src.returncode == 0:
                        for line in res_src.stdout.splitlines():
                            parts = line.split("\t")
                            if len(parts) >= 2:
                                sname = parts[1].strip()
                                if sname and not sname.endswith(".monitor") and "SonoBeam" not in sname:
                                    subprocess.run(
                                        [pactl_bin, "suspend-source", sname, "0"],
                                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=1.5, check=False
                                    )
                                    subprocess.run(
                                        [pactl_bin, "set-default-source", sname],
                                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=1.5, check=False
                                    )
                                    break
                except (OSError, subprocess.SubprocessError):
                    pass
                paplay_bin = shutil.which("paplay")
                if paplay_bin:
                    try:
                        silence_20ms = b"\x00" * (int(rate * 0.02) * 4)
                        subprocess.run(
                            [
                                paplay_bin,
                                "--raw",
                                f"--rate={rate}",
                                "--channels=2",
                                "--format=s16le",
                                f"--device={hw_sink}",
                                "--client-name=SonoBeam_Wake",
                            ],
                            input=silence_20ms,
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            timeout=1.5,
                            check=False,
                        )
                    except (OSError, subprocess.SubprocessError):
                        pass
        else:
            self._stop_virtual_sink_proc()

        return True, "Clock Scheda Audio attivo: quarzo hardware master, ascolto locale instradato da SonoBeam."

    def connect_jack_ports(self, src: str, dst: str) -> bool:
        if super().connect_jack_ports(src, dst):
            return True
        pw_link = self._pw_link_bin()
        if pw_link:
            try:
                res = subprocess.run([pw_link, src, dst], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=1.0, check=False)
                return res.returncode == 0
            except (OSError, subprocess.SubprocessError):
                return False
        return False

    def disconnect_jack_ports(self, src: str, dst: str) -> bool:
        if super().disconnect_jack_ports(src, dst):
            return True
        pw_link = self._pw_link_bin()
        if pw_link:
            try:
                res = subprocess.run([pw_link, "-d", src, dst], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=1.0, check=False)
                return res.returncode == 0
            except (OSError, subprocess.SubprocessError):
                return False
        return False


    def detect_capture_devices(self) -> List[Tuple[str, str]]:
        found: List[Tuple[str, str]] = []
        pactl_bin = shutil.which("pactl")
        if pactl_bin:
            try:
                res = subprocess.run([pactl_bin, "list", "short", "sources"], capture_output=True, text=True, timeout=2.0, check=False)
                for line in res.stdout.splitlines():
                    parts = line.split("\t")
                    if len(parts) >= 2:
                        src_name = parts[1].strip()
                        if src_name.endswith(".monitor") or "hdmi" in src_name.lower():
                            continue
                        found.append((src_name, f"PipeWire/Pulse Input: {src_name}"))
            except (OSError, subprocess.SubprocessError):
                pass
        return found

    def watch_audio_device_events(self, stop_event, on_change_callback) -> None:
        """Ascolta gli eventi PipeWire/Pulse (pactl subscribe) bloccato su pipe a 0% CPU."""
        import select
        pactl_bin = shutil.which("pactl")
        if not pactl_bin:
            return
        try:
            proc = subprocess.Popen(
                [pactl_bin, "subscribe"],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                bufsize=1,
            )
        except OSError:
            return
        try:
            if proc.stdout is None:
                return
            fd = proc.stdout.fileno()
            os.set_blocking(fd, False)
            while not stop_event.is_set() and proc.poll() is None:
                rlist, _, _ = select.select([fd], [], [], 1.0)
                if stop_event.is_set():
                    break
                if rlist:
                    try:
                        chunk = os.read(fd, 4096).decode("utf-8", errors="ignore")
                    except (BlockingIOError, OSError):
                        continue
                    if not chunk:
                        break
                    for line in chunk.splitlines():
                        low = line.lower()
                        if ("source" in low or "card" in low) and ("new" in low or "remove" in low):
                            on_change_callback()
                            break
        finally:
            if proc.poll() is None:
                try:
                    proc.terminate()
                    proc.wait(timeout=1.0)
                except (subprocess.SubprocessError, OSError):
                    pass

    def is_device_available(self, dev: str) -> bool:
        clean_dev = (dev or "").strip()
        if not clean_dev:
            return False

        if clean_dev.startswith(("hw:", "plughw:")):
            m_card = re.match(r"^(?:plug)?hw:([^,]+)", clean_dev)
            if m_card:
                card_id = m_card.group(1).strip()
                if card_id.isdigit():
                    return os.path.exists(f"/proc/asound/card{card_id}")
                return os.path.exists(f"/proc/asound/{card_id}")
            return False
        pactl_bin = shutil.which("pactl")

        if not pactl_bin:
            return True
        try:
            res = subprocess.run([pactl_bin, "list", "short", "sources"], capture_output=True, text=True, timeout=1.5, check=False)
            if res.returncode != 0:
                return False
            if clean_dev == "default":
                return True
            sources = [ln.split("\t")[1].strip() for ln in res.stdout.splitlines() if "\t" in ln]
            return clean_dev in sources
        except (OSError, subprocess.SubprocessError):
            return False

    def read_device_status(self, dev: str) -> str:
        pw_top = shutil.which("pw-top")
        if pw_top:
            try:
                env_clean = dict(os.environ, TERM="dumb", NO_COLOR="1")
                res = subprocess.run(
                    [pw_top, "-b", "-n", "2"],
                    capture_output=True, text=True, env=env_clean, timeout=4.0, check=False
                )
                ansi_re = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
                lines = [ansi_re.sub("", r).strip() for r in res.stdout.splitlines() if ansi_re.sub("", r).strip()]
                if lines:
                    return "\n".join(lines[-25:])
            except (OSError, subprocess.SubprocessError):
                pass
        return f"Dispositivo Linux PipeWire: {dev}"

    def build_ffmpeg_input_args(self, dev: str, rate: int, channels: int, queue_size: int = 0) -> List[str]:
        clean_dev = (dev or self.default_device).strip()
        args: List[str] = []
        if queue_size > 0:
            args += ["-thread_queue_size", str(queue_size)]
        if clean_dev.startswith(("hw:", "plughw:")):
            alsa_dev = clean_dev.replace("hw:", "plughw:", 1) if clean_dev.startswith("hw:") else clean_dev
            args += ["-f", "alsa", "-ar", str(rate), "-ac", str(channels), "-i", alsa_dev]
        elif clean_dev == "default":
            args += ["-f", "alsa", "-ar", str(rate), "-ac", str(channels), "-i", "default"]
        else:
            args += ["-f", "pulse", "-ar", str(rate), "-ac", str(channels), "-i", clean_dev]
        return args

    def _driver_specific_jackd_args(
        self, driver: str, sample_rate: int, period: int, nperiods: int, device: str
    ) -> List[str]:
        dev = (device or self.default_device).strip()
        if dev == "/dev/audio":
            dev = "hw:0"
        return ["-d", "alsa", "-d", dev, "-r", str(sample_rate), "-p", str(period), "-n", str(nperiods)]

def _create_hal() -> BaseAudioHAL:
    plat = sys.platform.lower()
    if plat.startswith("netbsd"):
        return NetBSDHAL()
    if plat.startswith("freebsd"):
        return FreeBSDHAL()
    if plat.startswith("openbsd"):
        return OpenBSDHAL()
    return LinuxHAL()


HAL: BaseAudioHAL = _create_hal()
