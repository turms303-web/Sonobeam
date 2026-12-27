<img width="150" height="150" alt="SonoBeam" src="https://github.com/user-attachments/assets/e691d2d4-5d7c-4a3e-b037-faa40885e0a8" />


# SonoBeam Fortezza — Audio Control Center & Broadcast Studio (NetBSD 11.1)

**SonoBeam** è uno studio di trasmissione radiofonica e centro di controllo audio progettato specificamente per **NetBSD 11.1**. Unisce un motore encoder a riga di comando (`Sonobeam.py`) e un'interfaccia grafica a schede in stile *Aggro Fortezza* (`SonoBeam_gui.py`), con architettura **Zero-PCM Bit-Transparent**:

* **Zero manipolazione audio in Python**: Python non apre file descriptor audio né tocca i campioni PCM. Un singolo processo `ffmpeg` in C cattura direttamente dalla sorgente, sdoppia il flusso internamente con `asplit` per mantenere il ramo broadcast **100% bit-transparent** e alimenta il misuratore **EBU R128** nativo su `stderr` per la GUI.
* **Catena Studio 32-bit Float (`f32le`) via JACK Audio Server** con **ascolto locale simultaneo** (casse/cuffie + streaming) senza alcun troncamento a 16 bit.
* **Backend nativo kernel NetBSD `audio(4)` / `pad(4)` (`16-bit s16le`)** con controllo diretto tramite `audioctl`.
* **Gerarchia qualitativa codec** (`Opus -> Ogg Vorbis -> AAC -> MP3 -> FLAC -> WAV`), preset TX adattivi, resampler polifase `libsoxr`, dithering e sincronizzazione metadati in tempo reale con **Strawberry** (D-Bus MPRIS + ICY).

---

## Architettura dei File

* **`Sonobeam.py`**: motore core, gestione connessione Icecast/Shoutcast con riconnessione automatica e buffer limitato, pipeline diretta `ffmpeg`/SoXR (`build_ffmpeg_pipeline`) con parser `ebur128`, gestione server `jackd` e client CLI.
* **`SonoBeam_gui.py`**: interfaccia grafica Tkinter/ttk organizzata in **7 schede** con misuratore EBU R128 (Momentary LUFS, Integrated LUFS, True Peak), LED di stato, preset TX adattivi e riquadro condiviso di diagnostica live.
* **`~/.config/sonobeam/`**: directory di configurazione persistente:
  * `sonobeam.conf`: configurazione attiva in formato JSON.
  * `sonobeam.conf.bak`: backup automatico di sicurezza.
  * `10-pad-loopback.conf` / `10-pad-loopback.disable`: profilo loopback virtuale `pad(4)`.
  * `presets.d/`: cartella per i preset personalizzati dell'utente.

---

## Requisiti su NetBSD 11.1

### Dipendenze di base
* **Python 3.10+** con supporto `tkinter` (`py311-Tk` o versione corrispondente)
* **`ffmpeg`** compilato con `libopus`, `libvorbis`, `libmp3lame`, `aac`, `libsoxr` e filtro `ebur128`
* **`dbus`** (per l'acquisizione automatica dei titoli da Strawberry)

### Dipendenze opzionali per la catena 32-bit Float & Ascolto Locale (JACK)
* **`jack`** (`jack-audio-connection-kit`: fornisce `jackd`, `jack_lsp`, `jack_connect`)
* **`gst-plugins1-jack`** (plugin GStreamer per selezionare JACK come uscita audio in Strawberry)
* **`ffmpeg`** con demuxer `-f jack` abilitato

Installazione rapida tramite `pkgin`:
```sh
pkgin install ffmpeg6 jack gst-plugins1-jack dbus
```

---

## Le 7 Schede dell'Interfaccia Grafica (`SonoBeam_gui.py`)

1. **Broadcast & Server**:
   * **Misuratore EBU R128 (LUFS / True Peak)** in sola lettura da `ffmpeg` (`Momentary LUFS`, `Integrated LUFS` e barre `True Peak` con peak hold).
   * Invio manuale e sincronizzazione automatica dei titoli da **Strawberry** via D-Bus MPRIS (`org.mpris.MediaPlayer2.strawberry`).
   * Registrazione locale simultanea su file (con rotazione automatica `_partN` in caso di riconnessione su flussi con header).
   * Configurazione completa server **Icecast** (`SOURCE` HTTP/1.0) e **Shoutcast**.
2. **Codec (Ordine Gerarchico)**:
   * **1. Opus** (Priorità massima, nativo 48 kHz, VBR/CBR/Constrained VBR, frame `2.5`–`60` ms, complessità `0`–`10`).
   * **2. Ogg Vorbis** (VBR `Q0`–`Q10`, CBR, ABR).
   * **3. AAC / HE-AAC** (`aac_lc`, `he_aac`, `he_aac_v2`, ADTS).
   * **4. MP3 (LAME)** (Joint Stereo fino a 192 kbps, Stereo puro L/R a 320 kbps).
   * **5. FLAC** (Lossless compresso, livelli `0`–`8`, `44.1`/`48`/`96` kHz).
   * **6. WAV PCM** (`pcm_s16le`, `pcm_s24le`, `pcm_f32le`).
3. **Preset Streaming (TX)**:
   * Profili calibrati **96 kbps**, **128 kbps**, **192 kbps** e **320 kbps** con adattamento automatico dei parametri se cambi codec dopo aver selezionato un tier.
4. **DSP, Resampler & Dither**:
   * **Bypass Bit-Perfect** (`resample.disable = true`) quando sample rate di ingresso e uscita coincidono.
   * **Filtro polifase `libsoxr`**: precisione `16`–`28` bit, risposta di fase (`linear`, `intermediate`, `minimum` per zero pre-ringing) e cutoff roll-off configurabile.
   * **Dithering** (`none`, `rectangular`, `triangular`, `shibata`, `lipshitz`) attivo sulle uscite lossless FLAC/WAV.
5. **Kernel Clock & Loopback (pad)**:
   * Configurazione diretta di `/dev/audio` tramite `audioctl` (`record.rate`, `record.channels`, `record.blk_ms`).
   * Attivazione/disattivazione rapida del profilo loopback virtuale **`pad(4)`** (`/dev/pad0`) per catturare player senza JACK.
6. **JACK & Ascolto Locale (32-bit Float)**:
   * Selettore backend tra **NetBSD Kernel `audio(4)`/`pad(4)` [16-bit `s16le`]** e **JACK Audio Server [32-bit Float `f32le`]**.
   * Avvio, arresto e ispezione (`jack_lsp -c`) del demone `jackd` con driver **`sun`** (scheda audio NetBSD per ascolto locale + broadcast) o **`dummy`** (regia silenziosa).
   * **Router Audio automatico**: collega le porte di uscita di Strawberry/GStreamer contemporaneamente a `SonoBeam_Capture` (32-bit float -> `ffmpeg` bit-transparent) e a `system:playback` (casse/cuffie locali).
7. **Salvataggio & Diagnostica**:
   * Salvataggio/ripristino di `sonobeam.conf` e `.bak`, gestione preset in `presets.d/` e snapshot live del kernel (`audioctl -a`).

---

## Guida Rapida: Catena 32-bit Float con Strawberry + Ascolto Locale

1. Apri la scheda **JACK & Ascolto Locale** in `SonoBeam_gui.py`.
2. Seleziona il backend **JACK Audio Server [32-bit Float f32le]**.
3. Lascia il driver su **`sun`** (con il tuo device audio, es. `/dev/audio`), spunta sia **Auto-connetti Sorgente** sia **Ascolto Locale Simultaneo**, e clicca su **Avvia Server JACK**.
4. In **Strawberry**, vai su *Impostazioni → Backend → Dispositivo di uscita* e scegli **JACK Audio Connection Kit** (consigliato tenere attivo EBU R128 in Strawberry per livellare i volumi a monte).
5. Avvia la riproduzione in Strawberry e clicca su **AVVIA STREAM** in SonoBeam:
   * L'audio viaggia a **32-bit float** direttamente dentro `ffmpeg` senza passare per Python e senza troncamenti a 16 bit.
   * Contemporaneamente ascolti il flusso sulle tue casse o cuffie locali tramite `system:playback`.

---

## Utilizzo da Riga di Comando (`Sonobeam.py`)

### Avvio con configurazione salvata
```sh
python3 Sonobeam.py
```

### Avvio in modalità JACK 32-bit float
```sh
python3 Sonobeam.py --backend jack --jack-client SonoBeam_Capture --codec opus --bitrate 192
```

### Avvio in modalità Kernel NetBSD (`pad0` / `audio`)
```sh
python3 Sonobeam.py --backend netbsd --dev /dev/pad0 --rate 48000 --codec opus --bitrate 128
```

### Opzioni CLI principali
| Opzione | Descrizione |
| :--- | :--- |
| `--config <path>` | Percorso file di configurazione JSON (default `~/.config/sonobeam/sonobeam.conf`) |
| `--backend {netbsd,jack}` | Backend di cattura: `netbsd` (16-bit `s16le`) o `jack` (32-bit float `f32le`) |
| `--jack-client <nome>` | Nome del client JACK registrato da SonoBeam (default `SonoBeam_Capture`) |
| `--proto {icecast,shoutcast}` | Protocollo server di destinazione |
| `--host <ip>` / `--port <n>` | Indirizzo e porta del server |
| `--mount <path>` | Mountpoint Icecast (es. `/live.opus`) |
| `--dev <device>` | Dispositivo audio NetBSD (es. `/dev/audio`, `/dev/pad0`) |
| `--blk-ms <ms>` | Dimensione blocco buffer kernel NetBSD (`record.blk_ms`) in ms |
| `--codec {opus,vorbis,aac,mp3,flac,wav}` | Codec audio in uscita |
| `--bitrate <kbps>` | Bitrate target in kbps |
| `--record <file>` | Salva una copia locale dello stream codificato |
| `--title "<Artista - Brano>"` | Imposta il titolo iniziale dello stream |
