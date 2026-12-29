# SonoBeam Fortezza v1.1.0 — Audio Control Center & Broadcast Studio (NetBSD 11.1)

<p align="left">
  
![Release](https://shields.io/github/v/release/turms303-web/Sonobeam?color=brightgreen)
![License](https://shields.io/badge/license-BSD--2--Clause-blue)
![OS](https://shields.io/badge/OS-NetBSD%2011.1-orange)
![Python](https://shields.io/badge/python-3.10%2B-3776AB?logo=python&logoColor=white)
![Audio](https://shields.io/badge/audio-JACK%2032--bit%20Float%20%7C%20audio(4)-8A2BE2)
![Loudness](https://shields.io/badge/metering-EBU%20R128-success)

</p>

1.1.0 release stabile di **SonoBeam Fortezza**, lo studio di trasmissione radiofonica e centro di controllo audio nativo per **NetBSD 11.1**.

---

## Novità e Funzionalità Principali

* **Catena Audio 32-bit Float (`f32le`) & Bit-Transparent Bypass**: cattura diretta via **JACK Audio Server** (con avvio configurabile anche senza priorità `Real-Time (-R)`), ascolto locale simultaneo (`system:playback`) e instradamento senza troncamenti a 16-bit fino all'encoder (incluso **FLAC 24-bit** su JACK), oppure cattura nativa tramite kernel NetBSD `audio(4)` / `pad(4)` (`16-bit s16le`).
* **Equalizzatore Parametrico Standalone 32 Bande (`SonoBeam_eq.py`)**: motore DSP a **64-bit float (`dblp`)** con grafico logaritmico live, modalità **Stereo**, **Dual-Mono (L/R)** e **Mid/Side** (con solo Mid/Side) e **3 sessioni separate e auto-collegate** (`Musica`, `Mic 1`, `Mic 2`) avviabili singolarmente o insieme (`--all`) con configurazioni dedicate (`eq_music.conf`, `eq_mic1.conf`, `eq_mic2.conf`).
* **Misurazione Professionale EBU R128**: analisi parallela su `stderr` (`Momentary LUFS`, `Integrated LUFS` e barre `True Peak` con peak hold) isolata dal flusso audio principale.
* **Regia Vocale Autonoma & Auto-Ducking (`SonoBeam_voice.py`)**: mixer separato a **2 microfoni USB** con compensazione anti-drift asincrona (`aresample=async=1`), limiter dedicato sul solo bus vocale (`-1.0 dBFS` per preservare la musica 100% intonsa) e compressione sidechain intelligente (`highpass=f=85:poles=2` sul detector) che si inserisce in serie su JACK senza interrompere lo stream **ON AIR**.
* **Gerarchia Codec & Preset TX Adattivi**: supporto completo per **Opus**, **Ogg Vorbis**, **AAC / HE-AAC**, **MP3 (LAME)**, **FLAC** e **WAV PCM**, con filtro polifase `libsoxr`, dithering e profili calibrati (`96`, `128`, `192`, `320` kbps).
* **Streaming Icecast & Shoutcast + Metadati Live**: riconnessione automatica con rigenerazione pulita degli header Ogg/FLAC/WAV, registrazione locale allineata allo stream con rotazione automatica `_partN` e sincronizzazione titoli in tempo reale da **Strawberry** via D-Bus MPRIS.

---

## Miglioramenti di Stabilità (Uscita dalla Beta)

* **Sicurezza concorrente sulle configurazioni**: introdotto file locking inter-processo (`fcntl.flock` su `.config.lock`) e preservazione dello stato originale di `jack_local_monitor` alla chiusura della Regia Voce (`SonoBeam_voice.py`).
* **Gestione isolata del demone `jackd` & coerenza clock**: tracciamento tramite PID dedicato (`.jackd.pid`), opzione **Real-Time (`-R`)** configurabile e allineamento/blocco automatico del selettore *Sample Rate* nella GUI quando JACK è attivo.
* **Sincronizzazione deterministica delle porte JACK & Downmix Mono**: attesa attiva della deregistrazione dei client `SonoBeam_VoiceBus_*` e `SonoBeam_EQ_*` durante il riavvio live dei filtri, riconoscimento automatico di `SonoBeam_EQ_Music_Out` sul grafo JACK e downmix automatico stereo-to-mono quando lo stream è configurato a 1 canale.
* **Trasmissione di rete anti-stall, FLAC 24-bit & isolamento D-Bus**: invio non bloccante tramite `select`, codifica reale a 24-bit (`-bits_per_raw_sample 24`) su FLAC via JACK, rigenerazione sincronizzata dei flussi con header e polling D-Bus asincrono non bloccante sia nella GUI sia nel client CLI.
* **Chiusura pulita dei processi e validazione input**: gestori `SIGTERM`/`SIGINT` nella GUI principale, chiusura a cascata di tutte le finestre secondarie, controllo preventivo su host/porta/protocollo e documentazione completa nel `README`.


---

## Requisiti Rapidi (NetBSD 11.1)

```sh
pkgin install ffmpeg6 jack gst-plugins1-jack dbus py311-Tk
```

*(Consulta il `README` per la configurazione dei permessi `/dev/audio*`, `/dev/pad0` e del demone `jackd`.)*
