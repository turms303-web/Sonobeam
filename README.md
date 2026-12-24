<img width="150" height="150" alt="SonoBeam" src="https://github.com/user-attachments/assets/b1b556e0-c902-448e-a0a1-bfc2eab0f0ba" />


# SonoBeam (NetBSD 11.1)

**SonoBeam** è un encoder broadcast audio e Audio Control Center in Python progettato per **NetBSD 11.1**, composto da un motore a riga di comando (`Sonobeam.py`) e da un'interfaccia grafica Tkinter (`SonoBeam_gui.py`). Cattura audio PCM 16-bit signed little-endian (`s16le`) da `/dev/audio` o dal dispositivo virtuale loopback `pad(4)` (`/dev/pad0`), applica elaborazione DSP `libsoxr`/dithering tramite `ffmpeg` e trasmette verso server **Icecast** e **Shoutcast** con aggiornamento in tempo reale dei metadati brano.

## Struttura del progetto

- `Sonobeam.py` — Motore CLI e libreria condivisa (`BroadcastConfig`, `ServerConfig`, `ProtocolQualityConfig`, `BroadcastSender`, `VuMeterState`, `effective_output_params`, `build_ffmpeg_encoder`, `configure_netbsd_audio`, `read_netbsd_audio_status`, `detect_ffmpeg_encoders`, `adapt_codec_to_tier`, `apply_gain_pcm16`, `update_vu_meter`, `effective_quality_summary`, gestione configurazione e `pad(4)`).
- `SonoBeam_gui.py` — Interfaccia grafica Tkinter (`SonoBeamTkApp`) organizzata a schede con VU meter stereo con peak hold, guadagni Input/Output dal vivo, gerarchia codec, preset TX adattivi, controllo DSP `libsoxr`/dither, gestione kernel `audioctl` / `pad(4)`, integrazione D-Bus MPRIS con Strawberry e diagnostica tecnica live.

## Requisiti

- **Sistema operativo**: NetBSD 11.1 (con supporto `audioctl` per la configurazione automatica di `record.rate`, `record.channels`, `record.precision=16`, `record.encoding=slinear_le`, `record.blk_ms` e driver virtuale `pad(4)`).
- **Python**: Python 3.10+ con supporto `tkinter` (richiesto solo per `SonoBeam_gui.py`).
- **Strumenti esterni**:
  - `ffmpeg` nel `PATH` (con encoder `libopus`, `libvorbis`, `aac` o `libfdk_aac`, `libmp3lame`, `flac` e PCM `pcm_s16le`/`pcm_s24le`/`pcm_f32le` a seconda del formato scelto).
  - `dbus-send` nel `PATH` (opzionale, usato sia da `Sonobeam.py` sia da `SonoBeam_gui.py` per sincronizzare automaticamente i metadati da Strawberry tramite `org.mpris.MediaPlayer2.strawberry`).

## Gerarchia codec e Content-Type supportati

I codec sono ordinati secondo la gerarchia qualitativa predefinita (**Opus → Ogg Vorbis → AAC → MP3 → FLAC → WAV**):

| Priorità | Codec | Valore `--codec` | Content-Type | Contenitore ffmpeg | Opzioni principali nella GUI |
| :--- | :--- | :--- | :--- | :--- | :--- |
| 1 | **Opus** *(predefinito)* | `opus` | `audio/ogg` | `ogg` | Modo (`vbr`, `cbr`, `constrained_vbr`), bitrate (`32`–`320` kbps), frame (`2.5`, `5`, `10`, `20`, `40`, `60` ms), complessità (`0`–`10`), canali (`1`, `2`), nativo `48000` Hz |
| 2 | **Ogg Vorbis** | `vorbis` | `audio/ogg` | `ogg` | Modo (`vbr`, `cbr`, `abr`), qualità Q (`0.0`–`10.0`), bitrate (`64`–`320` kbps), canali (`1`, `2`) |
| 3 | **AAC / HE-AAC** | `aac` | `audio/aacp` | `adts` | Profilo (`aac_lc`, `he_aac`, `he_aac_v2` con `libfdk_aac`), modo (`cbr`, `vbr`, `abr`), bitrate (`48`–`320` kbps), qualità VBR (`1`–`5`), stereo (`stereo`, `joint_stereo`, `mono`) |
| 4 | **MP3 (LAME)** | `mp3` | `audio/mpeg` | `mp3` | Modo (`cbr`, `vbr`, `abr`), bitrate (`64`–`320` kbps), qualità VBR (`0`–`9`), stereo (`joint_stereo` fino a `192` kbps, `stereo` puro a `320` kbps, `mono`), qualità encoder (`high`, `standard`, `fast`) |
| 5 | **FLAC** | `flac` | `audio/flac` | `flac` | Livello compressione (`0`–`8`), sample rate (`44100`, `48000`, `96000` Hz), canali (`1`, `2`) |
| 6 | **WAV PCM** | `wav` | `audio/x-wav` | `wav` | Formato campione (`pcm_s16le`, `pcm_s24le`, `pcm_f32le`), sample rate (`44100`, `48000`, `96000` Hz), canali (`1`, `2`) |

> **Nota sui protocolli**: i flussi incapsulati con intestazione di stream (`opus`, `vorbis`, `flac`, `wav`) sono supportati esclusivamente su **Icecast** (su **Shoutcast** la connessione viene rifiutata per incompatibilità di incapsulamento; per Shoutcast utilizzare `aac` o `mp3`).

## Configurazione e persistenza (`~/.config/sonobeam/`)

All'avvio, sia la GUI sia la CLI inizializzano e leggono automaticamente la directory `~/.config/sonobeam/`:

- `~/.config/sonobeam/sonobeam.conf` — Configurazione attiva JSON (server, codec, DSP, kernel, guadagni, metadati).
- `~/.config/sonobeam/sonobeam.conf.bak` — Copia di backup ripristinabile dalla GUI (o rigenerata con profilo predefinito Opus 48 kHz se assente).
- `~/.config/sonobeam/10-pad-loopback.conf` / `10-pad-loopback.disable` — Profilo JSON del dispositivo loopback virtuale NetBSD `pad(4)` (`/dev/pad0`, 16-bit `slinear_le`).
- `~/.config/sonobeam/presets.d/` — Cartella dedicata ai preset JSON personalizzati salvati dall'utente.

## Utilizzo

### Interfaccia grafica (`SonoBeam_gui.py`)

Assicurarsi che `Sonobeam.py` e `SonoBeam_gui.py` si trovino nella stessa directory, quindi avviare:

```sh
python3 SonoBeam_gui.py
```

L'interfaccia è suddivisa in **6 schede** con un riquadro inferiore fisso per **Dettaglio Tecnico & Diagnostica Live**:

1. **Broadcast & Server**:
   - **VU Meter Digitale (dBFS)**: barre stereo `L` e `R` con livello RMS, soglie cromatiche verde/giallo/rosso e indicatore di peak hold.
   - **Guadagni Audio (dB)**: slider `Gain Input (dB)` e `Gain Output (dB)` regolabili dal vivo da `-24.0 dB` a `+24.0 dB` (step `0.5 dB`).
   - **Metadati Live & Registrazione**: invio manuale del titolo (`Invia Ora` o tasto `Invio`), sincronizzazione automatica da Strawberry (`Sincronizza automaticamente titolo da Strawberry (D-Bus MPRIS)`) e registrazione locale simultanea (`Registra copia locale`, con aggiornamento automatico dell'estensione al cambio codec e rotazione dei segmenti `_partN` in caso di riavvio dell'encoder dopo una riconnessione).
   - **Configurazione Server**: scelta tra `icecast` e `shoutcast`, host, porta, mountpoint (default `/live.opus`), dispositivo di cattura, utente, password, nome radio, genere e campo `URL / OS` (default `https://netbsd.org`, inviato come `ice-url` / `icy-url`).
2. **Codec (Ordine Gerarchico)**:
   - Selezione rapida del codec attivo con LED di stato, verifica disponibilità encoder in `ffmpeg` (`[ffmpeg OK]`) e pannelli dedicati per ciascuno dei 6 codec.
   - Modificare manualmente un parametro quando è attivo un profilo TX riporta automaticamente il profilo su `Personalizzato`.
3. **Preset Streaming (TX)**:
   - Profili calibrati (`96 kbps TX`, `128 kbps TX`, `192 kbps TX`, `320 kbps TX`) su **Opus** (48.0 kHz nativo, fino a 256 kbps VBR sul profilo Master 320 kbps TX) e profili alternativi su **Ogg Vorbis** e **MP3**.
   - Se si cambia codec dopo aver attivato un preset TX, i parametri vengono adattati automaticamente alla fascia di bitrate selezionata e il kernel `audioctl` viene aggiornato immediatamente.
4. **DSP, Resampler & Dither**:
   - **Bypass Bit-Perfect** (`resample.disable = true` quando sample rate di ingresso e uscita coincidono).
   - **Filtro Polifase SoXR (`libsoxr`)**: precisione da `16` a `28` bit VHQ, risposta di fase / anti-ringing (`linear`, `intermediate`, `minimum`) e cutoff roll-off (`0.00` automatico oppure `0.80`–`0.99`).
   - **Dithering (`dither_method`)**: `none` (forzato automaticamente sui codec lossy), `rectangular`, `triangular`, `shibata`, `lipshitz` (attivi su `flac` e `wav`).
5. **Kernel Clock & Loopback (`pad`)**:
   - Impostazione di `record.rate` (`22050`, `44100`, `48000`, `96000` Hz), canali e `record.blk_ms` tramite `audioctl` (applicato subito al cambio rate/canali, alla selezione dei preset TX o tramite `Applica Subito al Kernel (audioctl)`).
   - Attivazione/disattivazione del loopback virtuale `pad(4)` (`/dev/pad0`) con pulsante rapido `Usa come Sorgente Cattura`.
6. **Salvataggio & Diagnostica**:
   - Salvataggio e sincronizzazione su `sonobeam.conf`, salvataggio e ripristino da `.bak`, rimozione configurazione attiva, gestione preset in `presets.d/` e ispezione live del kernel con `audioctl -a`.

### Riga di comando (`Sonobeam.py`)

La CLI carica automaticamente i parametri salvati in `~/.config/sonobeam/sonobeam.conf` (se presente), aggiorna i metadati da Strawberry via D-Bus quando `auto_dbus` è attivo nella configurazione e permette di sovrascrivere qualsiasi opzione da riga di comando:

```sh
python3 Sonobeam.py \
  --proto icecast \
  --host 127.0.0.1 \
  --port 8000 \
  --mount /live.opus \
  --user source \
  --pass hackme \
  --name "NetBSD Strawberry Radio" \
  --genre Live \
  --url "https://netbsd.org" \
  --dev /dev/audio \
  --rate 48000 \
  --channels 2 \
  --codec opus \
  --bitrate 128 \
  --blk-ms 20 \
  --gain-in 0.0 \
  --gain-out 0.0 \
  --title "Artista - Titolo Brano"
```

#### Opzioni CLI disponibili

| Opzione | Default | Descrizione |
| :--- | :--- | :--- |
| `--config` | `~/.config/sonobeam/sonobeam.conf` | Percorso del file di configurazione JSON da caricare |
| `--proto` | `icecast` | Protocollo di streaming (`icecast` o `shoutcast`) |
| `--host` | `127.0.0.1` | Indirizzo del server |
| `--port` | `8000` | Porta TCP del server |
| `--mount` | `/live.opus` | Mount point (usato da Icecast) |
| `--user` | `source` | Utente sorgente (usato da Icecast) |
| `--pass` | `hackme` | Password sorgente |
| `--name` | `NetBSD Strawberry Radio` | Nome dello stream inviato negli header |
| `--genre` | `Live` | Genere dello stream |
| `--url` | `https://netbsd.org` | URL / identificativo OS inviato negli header (`ice-url` / `icy-url`) |
| `--dev` | `/dev/audio` | Dispositivo di cattura audio (es. `/dev/audio` o `/dev/pad0`) |
| `--rate` | `48000` | Frequenza di campionamento in ingresso in Hz |
| `--channels` | `2` | Numero di canali in ingresso |
| `--codec` | `opus` | Codec di uscita (`opus`, `vorbis`, `aac`, `mp3`, `flac`, `wav`) |
| `--bitrate` | `128` | Bitrate in kbps |
| `--blk-ms` | `20` | Dimensione blocco buffer kernel NetBSD (`record.blk_ms`) in ms |
| `--gain-in` | `0.0` | Guadagno in ingresso (dB) |
| `--gain-out` | `0.0` | Guadagno in uscita (dB) |
| `--record` | `""` | Percorso del file per la registrazione locale (disattiva se vuoto) |
| `--title` | `Artista - Titolo Brano` | Titolo iniziale inviato al server |

Premere `Ctrl+C` (o inviare `SIGTERM`) per arrestare lo stream in modo pulito.

## Affidabilità e comportamento di rete

- **Header audio coerenti**: `ice-audio-info` e `ice-bitrate` riflettono automaticamente il reale sample rate, numero di canali e bitrate effettivi del codec in uscita (`effective_output_params`).
- **Fallback automatico su tono di test**: se `/dev/audio` (o il dispositivo indicato) non può essere aperto in lettura non bloccante (oppure si disconnette durante lo streaming), sia la CLI sia la GUI generano una sinusoide di test a `440 Hz` temporizzata con `time.monotonic()` per evitare derive del clock.
- **Riconnessione con backoff e buffer limitato**: `BroadcastSender` mantiene una coda in memoria limitata per default a `262144` byte (`256 KB`, scartando i pacchetti più vecchi se piena) e riconnette con backoff esponenziale da `1.0 s` fino a `8.0 s` (fattore `1.5x`).
- **Riavvio automatico dell'encoder e rotazione file**: se il processo `ffmpeg` termina inatteso o se avviene una riconnessione su stream con header (`opus`, `vorbis`, `flac`, `wav`), l'encoder viene riavviato per rigenerare correttamente le intestazioni di flusso e l'eventuale registrazione locale prosegue su un nuovo segmento numerato (`_part1`, `_part2`, ...).
- **Aggiornamento metadati**: su Icecast usa `GET /admin/metadata?mount=...&mode=updinfo&song=...` con autenticazione HTTP Basic; su Shoutcast usa `GET /admin.cgi?pass=...&sid=1&mode=updinfo&song=...` con fallback automatico all'endpoint v1 (`/admin.cgi?pass=...&mode=updinfo&song=...`).
