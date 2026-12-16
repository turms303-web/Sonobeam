<img width="1024" height="1024" alt="image_f4607a2d" src="https://github.com/user-attachments/assets/662ec0a3-e114-4380-8d1e-9eb93b656ce8" />


# SonoBeam

**Sonobeam** è un broadcast audio encoder in Python progettato per **NetBSD 11.1**, disponibile sia in versione a riga di comando (`Sonobeam.py`) sia con interfaccia grafica Tkinter (`SonoBeam_gui.py`).

Permette di catturare audio in tempo reale dai dispositivi audio di NetBSD (`/dev/audio`), codificarlo tramite `ffmpeg` e trasmetterlo verso server **Icecast** e **Shoutcast**, con gestione automatica dei metadati dei brani per player come **Strawberry**.

---

## Caratteristiche Principali

* **Supporto Multi-Protocollo**: Compatibile con server **Icecast** (`SOURCE` HTTP/1.0) e **Shoutcast**, con gestione automatica di `Content-Type` e header ICY.
* **6 Codec Audio Configurabili**:
  * **AAC / AAC+**: Profili `aac_lc`, `he_aac`, `he_aac_v2`, modalità `CBR/VBR/ABR`, qualità VBR (`1–5`) e modalità stereo (`stereo`, `joint_stereo`, `mono`).
  * **MP3 (`libmp3lame`)**: Modalità `CBR/VBR/ABR`, VBR Q (`0–9`), Joint Stereo e qualità algoritmo (`high`, `standard`, `fast`).
  * **Ogg Vorbis (`libvorbis`)**: Modalità `VBR/CBR/ABR` e qualità `Q` da `-1.0` a `10.0`.
  * **Opus (`libopus`)**: Modalità `VBR`, `CBR` e `Constrained VBR`, durata frame (`2.5–60 ms`) e complessità (`0–10`).
  * **FLAC**: Compressione lossless configurabile (`0–8`) e sample rate fino a `96000 Hz`.
  * **WAV PCM**: Formati `pcm_s16le`, `pcm_s24le`, `pcm_f32le` fino a `96000 Hz`.
* **Integrazione Strawberry (D-Bus MPRIS)**: Nella versione GUI rileva automaticamente `Artista - Titolo` da Strawberry tramite `dbus-send` e aggiorna i metadati ICY sul server in tempo reale.
* **VU Meter in Tempo Reale**: Visualizzazione livelli RMS (dBFS) e Peak Hold per canali L/R sia su terminale (CLI) sia su barra grafica (GUI).
* **Controllo Guadagni & Registrazione Locale**: Regolazione indipendente di Input Gain e Output Gain (`-24 dB` / `+24 dB`) e salvataggio simultaneo dello stream codificato su file locale.
* **Connessione Resiliente**: Riconnessione automatica con backoff progressivo, buffer di rete limitato anti-saturazione e riavvio automatico del processo encoder in caso di errore.
* **Fallback Audio**: Se il dispositivo `/dev/audio` non è disponibile o non apribile, genera automaticamente un tono di test sinusoidale a `440 Hz`.

---

## Requisiti

* **Sistema Operativo**: NetBSD 11.1 (o sistemi Unix-like compatibili con dispositivo PCM `/dev/audio`).
* **Python**: Python 3.10+ (utilizza solo librerie standard Python).
* **Dipendenze esterne**:
  * `ffmpeg` (con supporto a `libmp3lame`, `libvorbis`, `libopus`, `flac`, `aac`).
  * `tkinter` (per l'esecuzione di `SonoBeam_gui.py`).
  * `dbus-send` (opzionale, per il rilevamento automatico dei brani da Strawberry).

Su NetBSD puoi installare i pacchetti necessari tramite `pkgin`:

```sh
pkgin install ffmpeg py311-Tk dbus
