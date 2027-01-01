# SonoBeam v1.6.0 — Audio Control Center & Broadcast Studio (NetBSD / FreeBSD / OpenBSD / Kubuntu)

![Release](https://shields.io/github/v/release/turms303-web/Sonobeam?color=brightgreen) ![License](https://shields.io/badge/license-BSD--2--Clause-blue) ![OS](https://shields.io/badge/OS-NetBSD%2011.1-orange) ![FreeBSD](https://shields.io/badge/OS-FreeBSD-AB2B28?logo=freebsd&logoColor=white) ![OpenBSD](https://shields.io/badge/OS-OpenBSD-F2CA30?logo=openbsd&logoColor=black) ![Kubuntu](https://shields.io/badge/OS-Kubuntu-0079C1?logo=kubuntu&logoColor=white) ![Python](https://shields.io/badge/python-3.10%2B-3776AB?logo=python&logoColor=white) ![Audio](https://shields.io/badge/audio-JACK%2032--bit%20Float%20%7C%20audio(4)-8A2BE2) ![Loudness](https://shields.io/badge/metering-EBU%20R128-success)

<img width="128" height="128" alt="image_bc9dcc30" src="https://github.com/user-attachments/assets/9a67a074-3903-4240-9f65-7391aee6cad6" />

Release multi-piattaforma (**v1.6.0**) di **SonoBeam Fortezza**, lo studio di trasmissione radiofonica e centro di controllo audio nativo per **NetBSD 11.1**, **FreeBSD**, **OpenBSD** e **Kubuntu / Linux**.

---

## Novità e Miglioramenti (v1.6.0)

* **Nuova Scheda `Limiter & Dinamica` con Routing Selettivo (`Musica` / `Jingle` / `Voce`)**: introdotta nella finestra principale una scheda dedicata al controllo completo del limiter lookahead C (`SonoBeam_Hub`, magic `0x53424836U`) a **0.0 ms di latenza aggiunta**. Consente di spuntare singolarmente quali sorgenti agganciare al limiter (`Musica`, `Jingle`, `Voce Mic 1–4`), lasciando in **bypass bit-transparent** le sorgenti escluse (ideale quando la musica è già normalizzata in EBU R128).
* **Parametri Dinamici Regolabili Live & Preset Limiter Dedicati**: esposti in tempo reale *Input Drive (dB)*, *Threshold (dBFS)*, *Output Ceiling (dBFS)*, *Lookahead (0.5–5.0 ms)*, *Hold Time (0–50 ms)*, *Release (15–400 ms)* e *Soft-Clipper finale anti-ISP*, affiancati da una barra **Gain Reduction (GR dB)** live a 0% CPU, preset rapidi di fabbrica e salvataggio/caricamento JSON in `~/.config/sonobeam/limiter_presets.d/`.
* **Nuova Scheda `Catena Audio (Albero)` con LED Rossi Live**: aggiunto un albero gerarchico navigabile ed espandibile (`ttk.Treeview`) organizzato su **5 stadi** (*Sorgenti Ingresso*, *EQ 32 Bande 64-bit*, *Dinamica & Router Selettivo Limiter*, *Bus Multi-Bus Broadcast/Monitor/Mix-Minus*, *Encoding & TX*) con **indicatori LED rossi (`ATTIVO`)** aggiornati in tempo reale in base allo stato effettivo dei moduli e al routing selezionato.
* **Motore Real-Time C Hardened (Barriere Atomiche ARM64, Triple-Buffering SHM & Grafo Dinamico)**: sostituite le letture/scritture non sincronizzate sui ring buffer audio con primitive atomiche C11/GCC `ACQUIRE`/`RELEASE` (eliminando rischi di riordino memoria su architetture `aarch64`), estesa la memoria condivisa SHM a triple-buffering lock-free, resa dinamica la riallocazione del buffer di ispezione grafo JACK/PipeWire fino a 4 MB e aggiunto il blocco anti-ricompilazione su errore del compilatore C.

---

## Novità e Miglioramenti (v1.5.0)

* **Espansione a 4 Canali Voce Duali (`Mic Puro` vs `Mix-Minus VoIP`)**: esteso il motore real-time C `SonoBeam_Hub` (magic number SHM `0x53424834U`) e la Regia Vocale (`SonoBeam_voice.py`, nuova griglia `2x2`) da 2 a **4 canali indipendenti (`Ch 1`–`Ch 4`)**. Ogni canale dispone di un selettore rapido **`MIC PURO`** (microfono fisico USB o porta fisica nativa `JACK_PORT_IS_PHYSICAL` agnostica rispetto all'OS) vs **`MIX-MINUS`** per collegare ospiti remoti da **Telegram Desktop**, **WhatsApp Web / Browser (WebRTC)**, **Discord**, **Zoom / Meet / Jitsi** (tramite nodi virtuali PipeWire dedicati `SonoBeam_VoIP_In_X` / `SonoBeam_VoIP_Mic_X` su Linux oppure device loopback kernel `pad(4)` / `virtual_oss` / `sndio` su BSD).
* **Ritorno Mix-Minus (N-1) a Latenza Zero (`mixminus_1..4_out_1/2`)**: aggiunte nel callback C di `SonoBeam_Hub` **4 uscite stereo N-1 dedicate** che inviano a ciascun ospite collegato il programma completo (*Musica con Auto-Ducking + Jingle + tutti gli altri 3 microfoni/ospiti*) escludendo rigorosamente la voce del canale stesso per eliminare qualsiasi eco o rientro.
* **Doppio Controllo Fuori Onda / Talkback (`FUORI ONDA` Dedicato & Generale)**: introdotti sia il tasto **`FUORI ONDA`** per singolo canale sia il tasto master **`FUORI ONDA (PARLA IN LOCALE)`** nell'header della Regia Voce. Attivandoli, i canali selezionati (o tutti e 4 insieme) vengono sganciati in `0.0 ms` dalla diretta streaming (`broadcast_out`) lasciando la musica in onda a pieno volume, mentre conduttore e ospiti (in studio e su VoIP) restano collegati tra loro in cuffia e nei ritorni Mix-Minus per parlare in privato.
* **6 Banchi EQ Parametrici 32 Bande a 64-bit (`Mic 3` & `Mic 4`)**: espanso il motore biquad RBJ dell'Hub C e `SonoBeam_eq.py` da 4 a **6 banchi EQ indipendenti a 64-bit IEEE 754** (`Musica`, `Jingle`, `Mic 1`, `Mic 2`, `Mic 3`, `Mic 4`, avviabili anche con `--mic3` / `--mic4` o `--all`).
* **Rilevamento Porte Fisiche Agnostico dall'OS & Diagnostica Compilatore C**: implementato nel client C `SonoBeam_Probe` il riconoscimento nativo tramite flag `JACK_PORT_IS_PHYSICAL` (evitando dipendenze dai nomi dei driver tra Linux e BSD), aggiunta la cattura diagnostica degli errori del compilatore C (`get_c_helper_error()`) con badge dedicato nella scheda JACK, e riorganizzata la barra dei moduli studio esterni (**Regia Voce**, **Equalizzatore**, **Jingle Pad**) con pulsanti dedicati ad alto contrasto nero/arancione.

---

## Novità e Miglioramenti (v1.4.0)

* **Nuova Cartucciera Broadcast 12 Pad (`SonoBeam_jingle.py`)**: introdotto il pannello autonomo a **12 cartucce (`F1`–`F12`, griglia `3x4`)** con volume trim individuale per singolo pad, modalità **Loop** per tappeti musicali, Master Volume Jingle, **Fade-Out morbido allo stop (`ESC`)**, rinomina rapida (casella dedicata o tasto destro sul pulsante) e salvataggio persistente in `~/.config/sonobeam/jingles.json` su **Linux** e **BSD**.
* **Bus Jingle Dedicato (`SonoBeam_Hub:jingle_in_1/2`) & 4° Banco EQ 32 Bande (`SonoBeam_EQ_Jingle` / `--jingle`)**: aggiunte nel motore C `SonoBeam_Hub` due porte stereo dedicate ai jingle con un **4° banco equalizzatore parametrico a 32 bande a 64-bit IEEE 754** completamente separato dall'EQ musicale (per correggere i file dei jingle lasciando intatta la musica) e instradato dentro l'**Auto-Ducking** e nel **Monitor**.
* **Standby Silenzioso Reale (LED Giallo Permanente su Icecast / Caster.fm)**: quando si preme **CONNETTI** (LED giallo), `Sonobeam` avvia un micro-encoder di silenzio digitale puro (`anullsrc`) nel codec attivo (inclusi **Ogg Vorbis** e **Opus**), evitando la caduta della connessione per inattività del server fino all'avvio della musica.
* **Pipeline PipeWire/JACK Sincronizzata & Routing Player Severo**: eliminato lo stallo in ingresso su `pipe:0` (`f32le`) su Linux, ancorate tutte le regex dei player all'inizio del client (`^client:`) ed eliminati i fallback ciechi con l'aggiunta di una blacklist anti-rumore desktop (`plasmashell`, `kwin`, `speech-dispatcher`, `pipewire`, `wireplumber`, `SonoBeam_*`).
* **Clock Master Effimero Blindato & Nuovi VU Meter**: introdotto lock inter-processo (`config_file_lock`) e riallineamento sincronizzato all'avvio su `SonoBeam_Clock` (con volatilizzazione totale di profili e moduli allo spegnimento), insieme alla nuova palette ad alto contrasto **azzurro / bianco / rosso scuro** sui VU meter principali e voce.

---

## Novità e Miglioramenti (v1.3.0)

* **Motore DSP C 64-bit Unificato & Memoria Condivisa POSIX (`SonoBeam_Hub` — Latenza 0.0 ms)**: l'intera catena di elaborazione audio (3 banchi indipendenti di EQ parametrico a 32 bande in `double` 64-bit IEEE 754, mixer a 2 microfoni con Auto-Ducking sidechain `highpass=f=85`, soft-limiter finale e uscita monitor dedicata senza eco `monitor_out_1/2`) viene ora eseguita direttamente nel callback real-time C di `SonoBeam_Hub` senza sottoprocessi `ffmpeg` intermedi e senza pipe Python.
* **Regolazioni Live Instant-Apply (Zero-Drop / Zero-Click)**: grazie al doppio buffer atomico lock-free in memoria condivisa POSIX (`shm_open` + `mmap`), ogni modifica agli slider dell'EQ, alla modalità Stereo / Dual-Mono / Mid-Side, al Mute/Gain dei microfoni o all'Auto-Ducking avviene istantaneamente in **0.0 ms** senza mai riavviare o interrompere il flusso audio in onda.
* **Supporto Completo SSL / TLS (HTTPS) per Icecast & Shoutcast**: aggiunta cifratura TLS nativa (`ssl.SSLContext` con SNI) sia sullo stream audio (`BroadcastSender`) sia sull'aggiornamento live dei metadati e sulla lettura degli ascoltatori, con controlli dedicati nell'interfaccia grafica (**SSL / TLS (HTTPS)**, **Verifica Certificato** per server self-signed, commutazione automatica porta `8000` <-> `8443`) e flag CLI `--ssl` / `--ssl-no-verify`.
* **VU-Meter Atomici a Costo Zero (0% CPU)**: il callback C di `SonoBeam_Hub` calcola in tempo reale i picchi di Musica (L/R) e Voce direttamente durante il ciclo audio, alimentando i misuratori della finestra principale e della Regia Voce anche in Modalità Eco senza consumare risorse extra.

---

## Novità e Miglioramenti (v1.2.0)

* **Supporto Multi-Player & Browser Universale (Audio + D-Bus MPRIS)**: SonoBeam non è più vincolato a un singolo player. Il router JACK/PipeWire (`SonoBeam_Hub`) e il polling dei metadati D-Bus (`org.mpris.MediaPlayer2.*`) rilevano e agganciano automaticamente qualsiasi player audio o browser attivo (**Strawberry**, **VLC**, **Audacious**, **Rhythmbox**, **Clementine**, **Elisa**, **DeaDBeeF**, **Spotify**, **mpv**, **Firefox**, **Chromium/Chrome/Brave**, GStreamer), assegnando precedenza automatica a Strawberry solo quando sono aperti più player contemporaneamente.
* **Client Nativo `libjack` a 32-bit Float con Callback C Lock-Free (`sonobeam_jack.py`)**: introdotto un ponte C puro (`libsonobeam_jack_*.so`, compilato automaticamente in `~/.config/sonobeam/`) che gestisce il callback real-time audio senza acquisire il GIL di Python. Garantisce cattura e routing nativi a **32-bit float (`F32P`)** su PipeWire-JACK (`SonoBeam_Capture`, `SonoBeam_EQ_*`, `SonoBeam_VoiceBus_*`) senza `pw-jack`, senza crash `SEGV` allo stop/chiusura e con pipeline `ffmpeg` a bassissima latenza (`-fflags nobuffer -probesize 32 -analyzeduration 0 -flush_packets 1`).
* **Nuovo Hardware & OS Abstraction Layer (`sonobeam_hal.py`)**: introdotto un livello di astrazione nativo che rileva automaticamente il sistema operativo (`sys.platform`) e instrada le chiamate di configurazione hardware, il rilevamento dei microfoni USB, i demuxer di `ffmpeg` e i driver del server JACK verso il backend specifico (`NetBSDHAL`, `FreeBSDHAL`, `OpenBSDHAL`, `LinuxHAL`).
* **Supporto Nativo Kubuntu / PipeWire (`pw-link` / `pw-metadata`) & Dismissione ALSA 16-bit**: integrazione diretta con `pw-link`, `pw-metadata` e rilevamento automatico delle casse `alsa_output.*` per l'ascolto locale simultaneo, senza richiedere `jackd` né `jack-tools`. Su Linux/Kubuntu il vecchio backend di cattura ALSA a 16-bit è stato rimosso dall'interfaccia a favore dell'unico motore nativo **PipeWire / JACK a 32-bit float** (`ALSA` rimane utilizzato solo internamente per l'accesso diretto ai microfoni USB `hw:X,0` e per i nodi hardware `alsa_output.*`).
* **Supporto Nativo FreeBSD (OSS) & OpenBSD (`sndio`)**: integrazione diretta con `/dev/dsp*` (`/dev/sndstat`, `jackd -d oss`) su FreeBSD e con `snd/0` (`sndioctl`, `jackd -d sndio`) su OpenBSD.
* **Uscita Monitor Locale Dedicata senza Ritorno Voce (`SonoBeam_VoiceBus_Mon` / `No Voce Mon`)**: aggiunta nella Regia Vocale (`SonoBeam_voice.py`) una seconda uscita JACK indipendente (`SonoBeam_VoiceBus_Mon`) che invia verso `system:playback` / `alsa_output.*` **solo il segnale musicale** (già attenuato dall'Auto-Ducking quando parli), lasciando il mix completo `Musica + Mic 1 + Mic 2` esclusivamente su `SonoBeam_VoiceBus_Out` -> `SonoBeam_Capture`.

---

## Tool Consigliato per Massimizzare la Fedeltà Opus — The-Opus-Cleaner-Hi-Fi & Strawberry

Nelle trasmissioni broadcast **EBU R128** è lo standard di riferimento per il controllo della loudness. Per sfruttare al 100% la catena a **32-bit float** e il misuratore **EBU R128** di SonoBeam con librerie musicali in formato **`.opus`**, si consiglia di preparare i brani con **[The-Opus-Cleaner-Hi-Fi](https://github.com/turms303-web/The-Opus-Cleaner-Hi-Fi)** e riprodurli con **Strawberry Music Player** mantenendo **attivo il controllo EBU R128**:

* **Preparazione lossless con The-Opus-Cleaner-Hi-Fi (`-bsf:a opus_metadata=gain=0`)**: riporta a `0 dB` l'offset scritto nell'header `.opus` ed elimina i tag ReplayGain/R128 preesistenti (`-map_metadata -1 -map_metadata:s:a -1`) tramite copia diretta (`-c:a copy`) senza ricodifica, mettendo **Strawberry** nelle condizioni di eseguire un'analisi **EBU R128 reale ed esatta** sul segnale effettivo.
* **EBU R128 attivo in Strawberry (Standard Broadcast)**: **Strawberry** è attualmente l'unico player con una gestione reale e trasparente dello standard **EBU R128** a 32-bit float; attivandolo nel player e calibrando il livello in base al bitrate (secondo i valori indicati sotto), la messa in onda rispetta lo standard broadcast senza alterazioni opache.
* **Calibrazione LUFS per Fascia di Bitrate**:
  * **`<= 96 kbps` -> `-18` / `-16 LUFS` (`-1.5 dBTP`)**: lascia ampio headroom all'encoder per evitare saturazione psicoacustica e artefatti sui transienti quando i bit disponibili sono pochi.
  * **`128 kbps` -> `-16` / `-15 LUFS` (`-1.0 dBTP`)**: compromesso ideale tra volume percepito e pulizia della scena stereo per streaming standard.
  * **`192 kbps` -> `-15` / `-14 LUFS` (`-1.0 dBTP`)**: sfrutta la trasparenza del codec mantenendo piena dinamica secondo lo standard broadcast moderno.
  * **`256 – 320+ kbps` / Lossless -> `-14` / `-13 LUFS` (o dinamica nativa, `-1.0 dBTP`)**: l'abbondanza di banda consente di preservare integralmente i picchi e la dinamica originale del master ripulito.

---

## Novità e Miglioramenti (v1.1.1)


* **Uscita Monitor Locale Dedicata senza Ritorno Voce (`SonoBeam_VoiceBus_Mon` / `No Voce Mon`)**: aggiunta nella Regia Vocale (`SonoBeam_voice.py`) una seconda uscita JACK indipendente (`SonoBeam_VoiceBus_Mon`) che invia verso `system:playback` **solo il segnale musicale** (già attenuato dall'Auto-Ducking quando parli), lasciando il mix completo `Musica + Mic 1 + Mic 2` esclusivamente su `SonoBeam_VoiceBus_Out` -> `SonoBeam_Capture`. Elimina completamente il ritorno in cuffia della propria voce e qualsiasi rischio di feedback/Larsen.
* **Modulo Condiviso Unificato (`sonobeam_common.py`)**: centralizzate in un unico modulo le primitive di file locking inter-processo (`fcntl.flock`), le scritture atomiche su filesystem, il rilevamento con cache del binario `ffmpeg`, l'ordinamento delle porte stereo JACK (`L/R`) e il parsing unificato del grafo `jack_lsp -c -p`.
* **Sicurezza e Permessi Restrittivi (`0600` / `0700`)**: la directory `~/.config/sonobeam/` viene inizializzata con permessi `0700` e tutti i file di configurazione (`sonobeam.conf`, `.bak`, `voice_mixer.conf`, `eq_*.conf`, profili `pad(4)`) vengono salvati in modo atomico con permessi esclusivi `0600` per proteggere credenziali e parametri del server.
* **Routing Incrociato Deterministico (`SonoBeam_eq.py` <-> `SonoBeam_voice.py`)**:
  * Ri-sincronizzazione immediata e forzata dei rami microfonici `Mic 1` / `Mic 2` all'accensione o allo spegnimento a caldo della Regia Voce (`SonoBeam_voice.py`), indipendentemente dall'ordine di avvio dei pannelli.
  * Rimozione automatica dei collegamenti obsoleti verso `SonoBeam_Capture` o `system:playback` al cambio di stato del bus voce, evitando doppi rientri audio o cavi residui sul grafo JACK.

---

## Riepilogo Funzionalità Suite (v1.6.0)

* **Catena Studio C 64-bit / 32-bit Float (`SonoBeam_Hub`) & Bit-Transparent Bypass**: cattura diretta via **JACK / PipeWire** (`f32le`), elaborazione DSP interna a **64-bit IEEE 754** nel callback C lock-free su 6 bus dedicati (`music_in`, `jingle_in`, `mic1_in`..`mic4_in`), **4 uscite Mix-Minus (N-1)** (`mixminus_1..4_out_1/2`), ascolto locale simultaneo senza eco (`SonoBeam_Hub:monitor_out_1/2`) e pulizia effimera totale allo spegnimento.
* **Cartucciera Broadcast 12 Pad (`SonoBeam_jingle.py`)**: pannello dedicato (`F1`–`F12`, griglia `3x4`) con trim dB per singolo pad, **Loop** per sottofondi parlati, Master Volume, **Fade-Out allo stop (`ESC`)**, rinomina rapida e ingresso isolato su `SonoBeam_Hub:jingle_in_1/2` con EQ a 32 bande dedicato.
* **Equalizzatore Parametrico Standalone 32 Bande (`SonoBeam_eq.py`)**: motore biquad RBJ a **64-bit float** eseguito direttamente in C sull'Hub con aggiornamento istantaneo a **0.0 ms** (zero riavvii, zero click), grafico logaritmico live, modalità **Stereo**, **Dual-Mono (L/R)** e **Mid/Side** e **6 banchi indipendenti** (`Musica`, `Jingle`, `Mic 1`, `Mic 2`, `Mic 3`, `Mic 4`) avviabili singolarmente (`--mic1`..`--mic4`) o insieme (`--all`) con configurazioni dedicate (`eq_music.conf`, `eq_jingle.conf`, `eq_mic1.conf`..`eq_mic4.conf`).
* **Misurazione Professionale EBU R128 + Peak Meter Atomici C**: misuratori di picco istantanei a costo zero (`0% CPU`) attivi in tempo reale dall'Hub C con palette ad alto contrasto **azzurro / bianco / rosso scuro**, affiancati dall'analisi parallela **EBU R128** (`Momentary LUFS`, `Integrated LUFS` e `True Peak`).
* **Regia Vocale 4 Canali Duali (`Mic Puro` / `Mix-Minus`) & Fuori Onda (`SonoBeam_voice.py`)**: mixer live in griglia `2x2` a **4 canali indipendenti** commutabili istantaneamente tra **Microfono Puro** (porta fisica `JACK_PORT_IS_PHYSICAL` o USB con `aresample=async=1`) e **Mix-Minus VoIP** (Telegram, WhatsApp Web/Browser, Discord, Zoom/Meet/Jitsi con ritorno N-1 dedicato), tasti **FUORI ONDA** per singolo canale e **FUORI ONDA (PARLA IN LOCALE)** generale, uscita monitor senza ritorno voce (`No Voce Mon`) e compressione sidechain intelligente (`highpass=f=85`) eseguita a latenza zero dentro `SonoBeam_Hub`.
* **Gerarchia Codec & Preset TX Adattivi**: supporto completo per **Opus**, **Ogg Vorbis**, **AAC / HE-AAC**, **MP3 (LAME)**, **FLAC** e **WAV PCM**, con filtro polifase `libsoxr`, dithering e profili calibrati (`96`, `128`, `192`, `320` kbps).
* **Streaming Icecast & Shoutcast con SSL/TLS (HTTPS) + Metadati Live**: connessione cifrata TLS nativa (`--ssl` / `--ssl-no-verify`), riconnessione automatica con rigenerazione pulita degli header Ogg/FLAC/WAV, registrazione locale allineata allo stream con rotazione automatica `_partN` e sincronizzazione titoli in tempo reale da **qualsiasi player attivo** (Strawberry, VLC, Audacious, Rhythmbox, Clementine, Elisa, DeaDBeeF, Spotify, mpv, browser web) via D-Bus MPRIS (`org.mpris.MediaPlayer2.*`).

---

## Requisiti Rapidi per Sistema Operativo

* **NetBSD 11.1:**
  ```sh
  pkgin install ffmpeg6 jack gst-plugins1-jack dbus py311-Tk
  ```
* **Kubuntu / Linux (PipeWire nativo 32-bit Float):**
  ```sh
  sudo apt install ffmpeg gcc python3-tk dbus-x11 alsa-utils
  ```
* **FreeBSD:**
  ```sh
  pkg install ffmpeg jackit gstreamer1-plugins-jack py311-tkinter dbus
  ```
* **OpenBSD:**
  ```sh
  pkg_add ffmpeg jack gstreamer1-plugins-jack python3-tkinter dbus
  ```

