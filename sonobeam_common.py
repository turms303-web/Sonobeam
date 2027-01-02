#!/usr/bin/env python3
"""
sonobeam_common.py - Utility condivise per SonoBeam Fortezza (NetBSD 11.1)
Gestisce percorsi, lock inter-processo, scritture atomiche con permessi 0600,
rilevamento binario ffmpeg e ispezione unificata del grafo JACK.
"""

from contextlib import contextmanager
import fcntl
import json
import os
import re
import select
import shutil
import socket
import subprocess
import threading
from typing import Dict, List, Optional, Set, Tuple
from sonobeam_hal import HAL

BASE_CONFIG_DIR = os.path.expanduser("~/.config/sonobeam")
PRESETS_DIR = os.path.join(BASE_CONFIG_DIR, "presets.d")
EQ_PRESETS_DIR = os.path.join(BASE_CONFIG_DIR, "eq_presets.d")
LIMITER_PRESETS_DIR = os.path.join(BASE_CONFIG_DIR, "limiter_presets.d")
CONFIG_PATH = os.path.join(BASE_CONFIG_DIR, "sonobeam.conf")
BACKUP_PATH = os.path.join(BASE_CONFIG_DIR, "sonobeam.conf.bak")
VOICE_CONFIG_PATH = os.path.join(BASE_CONFIG_DIR, "voice_mixer.conf")
INIT_MARKER_PATH = os.path.join(BASE_CONFIG_DIR, ".sonobeam-initialized")
PAD_ACTIVE_PATH = os.path.join(BASE_CONFIG_DIR, "10-pad-loopback.conf")
PAD_DISABLED_PATH = os.path.join(BASE_CONFIG_DIR, "10-pad-loopback.disable")
VOICE_LOCK_PATH = os.path.join(BASE_CONFIG_DIR, ".voice-bus-active")
CONFIG_LOCK_PATH = os.path.join(BASE_CONFIG_DIR, ".config.lock")
JACK_PID_PATH = os.path.join(BASE_CONFIG_DIR, ".jackd.pid")
IPC_DIR = os.path.join(BASE_CONFIG_DIR, "ipc.d")

_FFMPEG_BIN_CACHE: Optional[str] = None
_FFMPEG_CHECKED: bool = False


def remove_if_exists(path: str) -> None:
    if os.path.lexists(path):
        try:
            os.remove(path)
        except OSError:
            pass


def ensure_secure_config_dir() -> None:
    os.makedirs(BASE_CONFIG_DIR, mode=0o700, exist_ok=True)
    try:
        os.chmod(BASE_CONFIG_DIR, 0o700)
    except OSError:
        pass


@contextmanager
def config_file_lock():
    """Lock inter-processo esclusivo per accesso sicuro ai file .conf."""
    ensure_secure_config_dir()
    fd = os.open(CONFIG_LOCK_PATH, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def atomic_write_text(path: str, content: str, mode: int = 0o600) -> None:
    """Scrittura atomica su filesystem con permessi restrittivi (default 0600)."""
    target_dir = os.path.dirname(os.path.abspath(path))
    os.makedirs(target_dir, mode=0o700, exist_ok=True)
    tmp_path = f"{path}.tmp.{os.getpid()}.{threading.get_ident()}"
    try:
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as fp:
            fp.write(content)
            fp.flush()
            os.fsync(fp.fileno())
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, path)
    finally:
        remove_if_exists(tmp_path)


def atomic_write_json(path: str, payload: Dict, mode: int = 0o600) -> None:
    """Serializza e scrive un dizionario JSON in modo atomico con permessi 0600."""
    text = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    atomic_write_text(path, text, mode=mode)


def is_pid_lock_alive(lock_path: str) -> bool:
    """Verifica se un file lock contenente un PID appartiene a un processo attivo."""
    if not os.path.lexists(lock_path):
        return False
    try:
        with open(lock_path, "r", encoding="utf-8") as fp:
            pid = int(fp.read().strip())
        if pid <= 0:
            raise ValueError("PID non valido")
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        remove_if_exists(lock_path)
        return False
    except PermissionError:
        return True
    except (OSError, ValueError):
        remove_if_exists(lock_path)
        return False


def is_voice_lock_alive() -> bool:
    return is_pid_lock_alive(VOICE_LOCK_PATH)


class SonoBeamEventBus:
    """Canale datagram Unix locale per notifiche istantanee inter-processo (zero polling su file)."""

    def __init__(self, role_tag: str) -> None:
        self.role_tag = role_tag
        os.makedirs(IPC_DIR, mode=0o700, exist_ok=True)
        self.sock_path = os.path.join(IPC_DIR, f"{role_tag}_{os.getpid()}.sock")
        remove_if_exists(self.sock_path)
        self.sock: Optional[socket.socket] = None
        try:
            s = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
            s.bind(self.sock_path)
            os.chmod(self.sock_path, 0o600)
            s.setblocking(False)
            self.sock = s
        except OSError:
            self.sock = None

    def fileno(self) -> int:
        return self.sock.fileno() if self.sock is not None else -1

    def drain_events(self) -> List[str]:
        if self.sock is None:
            return []
        events: List[str] = []
        while True:
            try:
                data = self.sock.recv(512)
                if not data:
                    break
                msg = data.decode("utf-8", errors="ignore").strip()
                if msg:
                    events.append(msg)
            except BlockingIOError:
                break
            except OSError:
                break
        return events

    def close(self) -> None:
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None
        remove_if_exists(self.sock_path)


def broadcast_sonobeam_event(event_name: str) -> None:
    """Invia un evento immediato a tutti i moduli SonoBeam attivi (GUI, Voice, EQ)."""
    if not os.path.isdir(IPC_DIR):
        return
    payload = event_name.encode("utf-8")
    try:
        tx = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        tx.setblocking(False)
    except OSError:
        return
    try:
        for fname in os.listdir(IPC_DIR):
            if not fname.endswith(".sock"):
                continue
            target = os.path.join(IPC_DIR, fname)
            try:
                tx.sendto(payload, target)
            except OSError:
                m_pid = re.search(r"_(\d+)\.sock$", fname)
                if m_pid:
                    try:
                        os.kill(int(m_pid.group(1)), 0)
                    except ProcessLookupError:
                        remove_if_exists(target)
                    except OSError:
                        pass
    except OSError:
        pass
    finally:
        try:
            tx.close()
        except OSError:
            pass


def find_ffmpeg_bin() -> Optional[str]:

    """Individua e memorizza in cache il binario ffmpeg disponibile su NetBSD."""
    global _FFMPEG_BIN_CACHE, _FFMPEG_CHECKED
    if _FFMPEG_CHECKED:
        return _FFMPEG_BIN_CACHE
    for candidate in ("ffmpeg6", "ffmpeg", "ffmpeg4"):
        path = shutil.which(candidate)
        if path:
            _FFMPEG_BIN_CACHE = path
            break
    _FFMPEG_CHECKED = True
    return _FFMPEG_BIN_CACHE


def _query_c_jack_snapshot():
    try:
        from sonobeam_jack import query_native_jack_graph
        return query_native_jack_graph()
    except Exception:
        return None


def is_jack_running() -> bool:
    c_snap = _query_c_jack_snapshot()
    if c_snap is not None:
        return True
    lsp_bin = shutil.which("jack_lsp")
    if lsp_bin:
        try:
            res = subprocess.run(
                HAL.wrap_jack_cmd([lsp_bin]),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=1.5,
                check=False,
            )
            return res.returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False
    return HAL.read_native_jack_graph() is not None


def get_jack_sample_rate() -> Optional[int]:
    c_snap = _query_c_jack_snapshot()
    if c_snap is not None:
        sr = int(c_snap[4])
        if 8000 <= sr <= 192000:
            return sr
    sr_bin = shutil.which("jack_samplerate")
    if sr_bin:
        try:
            res = subprocess.run(
                HAL.wrap_jack_cmd([sr_bin]),
                capture_output=True,
                text=True,
                timeout=1.5,
                check=False,
            )
            if res.returncode == 0:
                val = int(res.stdout.strip())
                if 8000 <= val <= 192000:
                    return val
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
    native_sr = HAL.get_native_jack_sample_rate()
    if native_sr is not None and 8000 <= native_sr <= 192000:
        return native_sr
    return None


def jack_port_sort_key(port_name: str) -> Tuple[int, str]:
    """Ordina le porte JACK preservando L (1/FL) prima di R (2/FR)."""
    low = port_name.lower()
    m = re.search(r"(\d+)$", low)
    if m:
        return (int(m.group(1)), low)
    if low.endswith(("_fl", ":fl", "_l", ":l", "left")):
        return (1, low)
    if low.endswith(("_fr", ":fr", "_r", ":r", "right")):
        return (2, low)
    return (99, low)


_SYSTEM_NOISE_PREFIXES: Tuple[str, ...] = (
    "plasmashell",
    "kwin",
    "systemsettings",
    "speech-dispatcher",
    "pipewire",
    "wireplumber",
    "pulseaudio",
    "xdg-desktop-portal",
    "gnome-shell",
    "notification",
    "midi",
    "dummy",
    "freewheel",
)


def _is_system_noise_port(port_name: str) -> bool:
    low = port_name.lower()
    if low.startswith("sonobeam_"):
        return True
    client_part = low.split(":", 1)[0]
    return client_part.startswith(_SYSTEM_NOISE_PREFIXES)


def resolve_raw_player_ports(
    out_ports: List[str],
    source_pattern: str,
    excluded_prefixes: Tuple[str, ...],
) -> Tuple[List[str], List[str]]:
    """Individua esclusivamente le porte del player esterno escludendo Hub, bus interni, rumore desktop e hardware."""
    default_rx = r"^(?:strawberry|vlc|audacious|rhythmbox|clementine|elisa|deadbeef|spotify|mpv|firefox|chromium|chrome|brave|librewolf|vivaldi|jackaudiosink)(?:[-_.\s\d].*)?:"
    pat_raw = (source_pattern or default_rx).strip()
    allow_hw = any(k in pat_raw.lower() for k in ("system:capture", "alsa_input", "oss_input", "sndio_input", "sun_input"))

    virtual_out_ports = sorted(
        [
            p for p in out_ports
            if p.startswith(("SonoBeam_Virtual_Out:monitor_", "SonoBeam_Pad_Bridge:output_"))
        ],
        key=jack_port_sort_key,
    )
    if virtual_out_ports:
        return virtual_out_ports, []

    internal_excl = excluded_prefixes + (
        "SonoBeam_Hub:", "SonoBeam_Virtual_Out", "SonoBeam_Pad_Bridge:", "SonoBeam_Jingle_", "SonoBeam_VoIP_", "SonoBeam_MicFeed_"
    )

    candidates = [
        p for p in out_ports
        if not p.startswith(internal_excl)
        and not _is_system_noise_port(p)
        and (allow_hw or not HAL.is_hardware_input_port(p))
        and (allow_hw or not HAL.is_hardware_playback_port(p))
    ]

    try:
        src_rx = re.compile(pat_raw, re.IGNORECASE)
    except re.error:
        src_rx = re.compile(re.escape(pat_raw), re.IGNORECASE)

    matched = sorted([p for p in candidates if src_rx.search(p)], key=jack_port_sort_key)
    return matched, matched

def resolve_music_source_ports(
    out_ports: List[str],
    source_pattern: str,
    excluded_prefixes: Tuple[str, ...],
) -> Tuple[List[str], List[str]]:
    """
    Risolve in modo deterministico le porte sorgente musica su qualsiasi piattaforma:
    1) Se è attivo il patchbay SonoBeam_Hub (BSD/Linux), usa in via esclusiva SonoBeam_Hub:broadcast_out_1/2.
    2) Altrimenti cerca esclusivamente il pattern configurato, senza mai fare fallback ciechi su porte sconosciute.
    """
    hub_brd = sorted(
        [p for p in out_ports if p.startswith("SonoBeam_Hub:broadcast_out_")],
        key=jack_port_sort_key,
    )
    if hub_brd:
        return hub_brd, hub_brd

    return resolve_raw_player_ports(out_ports, source_pattern, excluded_prefixes)


def resolve_hub_monitor_ports(out_ports: List[str]) -> List[str]:
    """Restituisce le porte di monitoraggio dedicato dell'Hub C (SonoBeam_Hub:monitor_out_1/2)."""
    return sorted(
        [p for p in out_ports if p.startswith("SonoBeam_Hub:monitor_out_")],
        key=jack_port_sort_key,
    )

def resolve_hardware_playback_ports(
    in_ports: List[str],
    monitor_target: str = "system:playback",
) -> List[str]:
    """Restituisce tutte le porte hardware di riproduzione (system:playback + alsa_output.*)."""
    mon_prefix = (monitor_target or "system:playback").strip()
    seen: Set[str] = set()
    result: List[str] = []

    def _add_matching(ports: List[str]) -> None:
        for p in sorted(ports, key=jack_port_sort_key):
            if p not in seen:
                seen.add(p)
                result.append(p)

    if mon_prefix:
        _add_matching([p for p in in_ports if p.startswith(mon_prefix)])
    if mon_prefix in ("", "system:playback"):
        _add_matching([p for p in in_ports if HAL.is_hardware_playback_port(p)])
    return result


def disconnect_players_from_hardware(
    player_ports: List[str],
    hw_playback_ports: List[str],
    existing_links: Set[Tuple[str, str]],
) -> None:
    """Taglia ogni collegamento diretto Player -> Scheda Audio (sia su Linux che su BSD)."""
    if not player_ports or not hw_playback_ports:
        return
    for p_src in player_ports:
        for dst in hw_playback_ports:
            if (p_src, dst) in existing_links:
                HAL.disconnect_jack_ports(p_src, dst)


def attach_players_to_hub_only(
    source_pattern: str,
    excluded_prefixes: Tuple[str, ...],
    monitor_target: str = "system:playback",
    allow_hw_monitor: bool = True,
) -> None:
    """
    Aggancia esclusivamente i nuovi stream del player (es. Strawberry al cambio brano)
    a SonoBeam_Hub:music_in_1/2 e scollega l'eventuale uscita diretta verso l'hardware,
    senza ricalcolare né toccare la catena interna.
    """
    graph = read_jack_graph()
    if graph is None:
        return
    _, out_ports, in_ports, links = graph
    mon_inputs = resolve_hardware_playback_ports(in_ports, monitor_target)
    if not allow_hw_monitor and mon_inputs:
        for out_p in out_ports:
            for dst in mon_inputs:
                if (out_p, dst) in links:
                    HAL.disconnect_jack_ports(out_p, dst)
    hub_in = sorted([p for p in in_ports if p.startswith("SonoBeam_Hub:music_in_")], key=jack_port_sort_key)
    if not hub_in:
        return
    raw_players, all_matched = resolve_raw_player_ports(out_ports, source_pattern, excluded_prefixes)
    if not raw_players and not all_matched:
        return
    disconnect_players_from_hardware(all_matched, mon_inputs, links)

    by_client: Dict[str, List[str]] = {}

    for p in raw_players:
        by_client.setdefault(p.split(":", 1)[0], []).append(p)
    for c_ports in by_client.values():
        c_sorted = sorted(c_ports, key=jack_port_sort_key)
        for idx, dst in enumerate(hub_in):
            src = c_sorted[idx % len(c_sorted)]
            if (src, dst) not in links:
                HAL.connect_jack_ports(src, dst)

def read_jack_graph() -> Optional[Tuple[str, List[str], List[str], Set[Tuple[str, str]]]]:

    """
    Interroga direttamente libjack in C (zero sottoprocessi) e solo in fallback usa
    pw-link o jack_lsp -c -p. Restituisce (raw_stdout, output_ports, input_ports, bidirectional_links).
    """
    c_snap = _query_c_jack_snapshot()
    if c_snap is not None:
        raw_c, out_c, in_c, links_c = c_snap[0], c_snap[1], c_snap[2], c_snap[3]
        return raw_c, out_c, in_c, links_c

    native_graph = HAL.read_native_jack_graph()
    if native_graph is not None:
        return native_graph

    lsp_bin = shutil.which("jack_lsp")
    if not lsp_bin:
        return None
    try:
        res = subprocess.run(
            HAL.wrap_jack_cmd([lsp_bin, "-c", "-p"]),
            capture_output=True,
            text=True,
            timeout=1.5,
            check=False,
        )

        if res.returncode != 0:
            return None
    except (OSError, subprocess.SubprocessError):
        return None

    out_ports: List[str] = []
    in_ports: List[str] = []
    links: Set[Tuple[str, str]] = set()
    cur: Optional[str] = None

    for raw in res.stdout.splitlines():
        if not raw.startswith((" ", "\t")):
            cur = raw.strip()
        elif cur:
            st = raw.strip()
            if st.startswith("properties:"):
                props = st.split(":", 1)[1]
                if "output" in props:
                    out_ports.append(cur)
                if "input" in props:
                    in_ports.append(cur)
            elif ":" in st:
                links.add((cur, st))
                links.add((st, cur))

    return res.stdout, out_ports, in_ports, links

