<img width="1024" height="1024" alt="image_f4607a2d" src="https://github.com/user-attachments/assets/029accb1-3947-40ab-9737-1d1181d86b2e" />


# SonoBeam (NetBSD 11.1)

**SonoBeam** è un encoder broadcast audio in Python pensato per **NetBSD 11.1**, composto da un motore a riga di comando (`Sonobeam.py`) e da un'interfaccia grafica Tkinter (`SonoBeam_gui.py`). Cattura audio PCM 16-bit signed little-endian (`s16le`) da `/dev/audio`, codifica il flusso tramite `ffmpeg` e trasmette verso server **Icecast** e **Shoutcast** con aggiornamento in tempo reale dei titoli brano.

## Struttura del progetto

- `Sonobeam.py` — Motore CLI e libreria condivisa (`BroadcastConfig`, `ServerConfig`, `ProtocolQualityConfig`, `BroadcastSender`, `VuMeterState`, `build_ffmpeg_encoder`, `configure_netbsd_audio`, `apply_gain_pcm16`, `update_vu_meter`, `effective_quality_summary`).
- `SonoBeam_gui.py` — Interfaccia grafica Tkinter (`SonoBeamTkApp`) con controlli per formato audio, VU meter stereo con peak hold, guadagni Input/Output in tempo reale, integrazione D-Bus MPRIS con Strawberry, salvataggio/caricamento preset JSON e registrazione locale.

## Requisiti

- **Sistema operativo**: NetBSD 11.1 (con supporto `audioctl` per la configurazione automatica di `record.rate`, `record.channels`, `record.precision=16`, `record.encoding=slinear_le`).
- **Python**: Python 3 con supporto `tkinter` (richiesto solo per `SonoBeam_gui.py`).
- **Strumenti esterni**:
  - `ffmpeg` nel `PATH` (con encoder `aac`, `libmp3lame`, `libvorbis`, `libopus`, `flac` e PCM `wav` a seconda del formato scelto).
  - `dbus-send` nel `PATH` (opzionale, usato da `SonoBeam_gui.py` per leggere i metadati da Strawberry tramite `org.mpris.MediaPlayer2.strawberry`).

## Formati audio e Content-Type supportati

| Codec | Valore `--codec` | Content-Type | Contenitore ffmpeg | Opzioni principali nella GUI |
| :--- | :--- | :--- | :--- | :--- |
| AAC | `aac` (anche `aac+` nel dizionario interno) | `audio/aacp` | `adts` | Profilo (`aac_lc`, `he_aac`, `he_aac_v2`), modo (`cbr`, `vbr`, `abr`), bitrate (`32`–`320` kbps), qualità VBR (`1`–`5`), stereo (`stereo`, `joint_stereo`, `mono`) |
| MP3 | `mp3` | `audio/mpeg` | `mp3` | Modo (`cbr`, `vbr`, `abr`), bitrate (`64`–`320` kbps), qualità VBR (`0`–`9`), stereo (`joint_stereo`, `stereo`, `mono`), qualità encoder (`high`, `standard`, `fast`) |
| Ogg Vorbis | `vorbis` | `audio/ogg` | `ogg` | Modo (`vbr`, `cbr`, `abr`), qualità Q (`-1.0`–`10.0`), bitrate (`64`–`320` kbps), canali (`1`, `2`) |
| Opus | `opus` | `audio/ogg` | `ogg` | Modo (`vbr`, `cbr`, `constrained_vbr`), bitrate (`24`–`512` kbps), durata frame (`2.5`, `5`, `10`, `20`, `40`, `60` ms), complessità (`0`–`10`), canali (`1`, `2`) |
| FLAC | `flac` | `audio/flac` | `flac` | Livello di compressione (`0`–`8`), sample rate (`22050`, `44100`, `48000`, `96000` Hz), canali (`1`, `2`) |
| WAV | `wav` | `audio/x-wav` | `wav` | Formato campione (`pcm_s16le`, `pcm_s24le`, `pcm_f32le`), sample rate (`22050`, `44100`, `48000`, `96000` Hz), canali (`1`, `2`) |

## Utilizzo

### Interfaccia grafica (`SonoBeam_gui.py`)

Assicurarsi che `Sonobeam.py` e `SonoBeam_gui.py` si trovino nella stessa directory (la GUI importa direttamente dal modulo `Sonobeam`), quindi avviare:

```sh
python3 SonoBeam_gui.py
```

Funzionalità principali della GUI:

- **VU Meter (dBFS)**: barre stereo `L` e `R` con livello RMS, soglie cromatiche verde/giallo/rosso e indicatore di peak hold.
- **Guadagni Audio (dB)**: slider `Input` e `Output` regolabili dal vivo da `-24.0 dB` a `+24.0 dB` (step `0.5 dB`).
- **Metadati Brano**: invio manuale del titolo (`Invia Titolo` o tasto `Invio`) e polling automatico ogni `1.5` secondi da Strawberry via D-Bus MPRIS (`Auto da Strawberry (D-Bus MPRIS)`).
- **Connessione Server**: scelta tra `icecast` e `shoutcast`, configurazione di host, porta, mount, utente, password, nome e genere dello stream.
- **Preset JSON**: pulsanti `Salva Preset` e `Carica Preset` (file predefinito `sonobeam_preset.json`) per salvare e ripristinare dispositivi, parametri di tutti i codec, server, guadagni, auto D-Bus e registrazione locale.
- **Registrazione Locale**: scrittura simultanea del flusso codificato su file locale (estensione aggiornata automaticamente al cambio codec quando il mount inizia con `/live.`).

### Riga di comando (`Sonobeam.py`)

```sh
python3 Sonobeam.py \
  --proto icecast \
  --host 127.0.0.1 \
  --port 8000 \
  --mount /live.aac \
  --user source \
  --pass hackme \
  --name "NetBSD Strawberry Stream" \
  --genre Live \
  --dev /dev/audio \
  --rate 44100 \
  --channels 2 \
  --codec aac \
  --bitrate 128 \
  --gain-in 0.0 \
  --gain-out 0.0 \
  --title "Artista - Titolo Brano"
```

#### Opzioni CLI disponibili

| Opzione | Default | Descrizione |
| :--- | :--- | :--- |
| `--proto` | `icecast` | Protocollo di streaming (`icecast` o `shoutcast`) |
| `--host` | `127.0.0.1` | Indirizzo del server |
| `--port` | `8000` | Porta TCP del server |
| `--mount` | `/live.aac` | Mount point (usato da Icecast) |
| `--user` | `source` | Utente sorgente (usato da Icecast) |
| `--pass` | `hackme` | Password sorgente |
| `--name` | `NetBSD Strawberry Stream` | Nome dello stream inviato negli header |
| `--genre` | `Live` | Genere dello stream |
| `--dev` | `/dev/audio` | Dispositivo di cattura audio |
| `--rate` | `44100` | Frequenza di campionamento in Hz |
| `--channels` | `2` | Numero di canali in ingresso |
| `--codec` | `aac` | Codec di uscita (`aac`, `mp3`, `vorbis`, `opus`, `flac`, `wav`) |
| `--bitrate` | `128` | Bitrate in kbps |
| `--gain-in` | `0.0` | Guadagno in ingresso (dB) |
| `--gain-out` | `0.0` | Guadagno in uscita (dB) |
| `--record` | `""` | Percorso del file per la registrazione locale (disattiva se vuoto) |
| `--title` | `Artista - Titolo Brano` | Titolo iniziale inviato al server |

Premere `Ctrl+C` (o inviare `SIGTERM`) per arrestare lo stream in modo pulito.

## Affidabilità e comportamento di rete

- **Fallback automatico su tono di test**: se `/dev/audio` (o il dispositivo indicato) non può essere aperto in lettura non bloccante, sia la CLI sia la GUI generano una sinusoide di test a `440 Hz`.
- **Riconnessione con backoff e buffer limitato**: `BroadcastSender` mantiene una coda in memoria limitata per default a `262144` byte (`256 KB`, scartando i pacchetti più vecchi se piena) e riconnette con backoff esponenziale da `1.0 s` fino a `8.0 s` (fattore `1.5x`).
- **Riavvio automatico dell'encoder**: se il processo `ffmpeg` termina inatteso durante la trasmissione, il loop principale lo riavvia automaticamente.
- **Aggiornamento metadati**: su Icecast usa `GET /admin/metadata?mount=...&mode=updinfo&song=...` con autenticazione HTTP Basic; su Shoutcast usa `GET /admin.cgi?pass=...&mode=updinfo&song=...`.
