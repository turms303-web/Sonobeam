# SonoBeam v1.3.0 — Audio Control Center & Broadcast Studio (NetBSD / FreeBSD / OpenBSD / Kubuntu)

![Release](https://shields.io/github/v/release/turms303-web/Sonobeam?color=brightgreen) ![License](https://shields.io/badge/license-BSD--2--Clause-blue) ![OS](https://shields.io/badge/OS-NetBSD%2011.1-orange) ![FreeBSD](https://shields.io/badge/OS-FreeBSD-AB2B28?logo=freebsd&logoColor=white) ![OpenBSD](https://shields.io/badge/OS-OpenBSD-F2CA30?logo=openbsd&logoColor=black) ![Kubuntu](https://shields.io/badge/OS-Kubuntu-0079C1?logo=kubuntu&logoColor=white) ![Python](https://shields.io/badge/python-3.10%2B-3776AB?logo=python&logoColor=white) ![Audio](https://shields.io/badge/audio-JACK%2032--bit%20Float%20%7C%20audio(4)-8A2BE2) ![Loudness](https://shields.io/badge/metering-EBU%20R128-success)

<img width="128" height="128" alt="image_bc9dcc30" src="https://github.com/user-attachments/assets/9a67a074-3903-4240-9f65-7391aee6cad6" />

Release multi-piattaforma (**v1.3.0**) di **SonoBeam Fortezza**, lo studio di trasmissione radiofonica e centro di controllo audio nativo per **NetBSD 11.1**, **FreeBSD**, **OpenBSD** e **Kubuntu / Linux**.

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

## Riepilogo Funzionalità Suite (v1.3.0)

* **Catena Studio C 64-bit / 32-bit Float (`SonoBeam_Hub`) & Bit-Transparent Bypass**: cattura diretta via **JACK / PipeWire** (`f32le`), elaborazione DSP interna a **64-bit IEEE 754** nel callback C lock-free e ascolto locale simultaneo a latenza zero (`SonoBeam_Hub:monitor_out_1/2`) senza troncamenti fino all'encoder (incluso **FLAC 24-bit** su JACK), oppure cattura nativa tramite kernel NetBSD `audio(4)` / `pad(4)` (`16-bit s16le`).
* **Equalizzatore Parametrico Standalone 32 Bande (`SonoBeam_eq.py`)**: motore biquad RBJ a **64-bit float** eseguito direttamente in C sull'Hub con aggiornamento istantaneo a **0.0 ms** (zero riavvii, zero click), grafico logaritmico live, modalità **Stereo**, **Dual-Mono (L/R)** e **Mid/Side** e **3 banchi indipendenti** (`Musica`, `Mic 1`, `Mic 2`) avviabili singolarmente o insieme (`--all`) con configurazioni dedicate (`eq_music.conf`, `eq_mic1.conf`, `eq_mic2.conf`).
* **Misurazione Professionale EBU R128 + Peak Meter Atomici C**: misuratori di picco istantanei a costo zero (`0% CPU`) attivi in tempo reale dall'Hub C affiancati dall'analisi parallela **EBU R128** (`Momentary LUFS`, `Integrated LUFS` e barre `True Peak` con peak hold).
* **Regia Vocale Autonoma & Auto-Ducking (`SonoBeam_voice.py`)**: mixer live a **2 microfoni** (JACK/PipeWire e USB con compensazione anti-drift `aresample=async=1`), limiter anti-clipping a `-1.0 dBFS`, uscita monitor dedicata senza ritorno voce (`No Voce Mon`) e compressione sidechain intelligente (`highpass=f=85`) eseguita a latenza zero dentro `SonoBeam_Hub`.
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

