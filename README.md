<img width="220" height="220" alt="image_bc9dcc30" src="https://github.com/user-attachments/assets/9a67a074-3903-4240-9f65-7391aee6cad6" />


# SonoBeam — Audio Control Center & Broadcast Studio (Multi-OS: NetBSD / FreeBSD / OpenBSD / Kubuntu)

![Release](https://shields.io/github/v/release/turms303-web/Sonobeam?color=brightgreen) ![License](https://shields.io/badge/license-BSD--2--Clause-blue) ![OS](https://shields.io/badge/OS-NetBSD%2011.1-orange) ![FreeBSD](https://shields.io/badge/OS-FreeBSD-AB2B28?logo=freebsd&logoColor=white) ![OpenBSD](https://shields.io/badge/OS-OpenBSD-F2CA30?logo=openbsd&logoColor=black) ![Kubuntu](https://shields.io/badge/OS-Kubuntu-0079C1?logo=kubuntu&logoColor=white) ![Python](https://shields.io/badge/python-3.10%2B-3776AB?logo=python&logoColor=white) ![Audio](https://shields.io/badge/audio-JACK%2032--bit%20Float%20%7C%20audio(4)-8A2BE2) ![Loudness](https://shields.io/badge/metering-EBU%20R128-success)

**SonoBeam** (v1.4.0) è uno studio di trasmissione radiofonica e centro di controllo audio multi-piattaforma per **NetBSD 11.1**, **FreeBSD**, **OpenBSD** e **Kubuntu / Linux**. Unisce un motore encoder a riga di comando (`Sonobeam.py`), un'interfaccia grafica principale a schede (`SonoBeam_gui.py`), una cartucciera broadcast a 12 pad (`SonoBeam_jingle.py`), un pannello autonomo per la regia vocale a 2 microfoni con auto-ducking (`SonoBeam_voice.py`), un equalizzatore parametrico standalone a 32 bande (`SonoBeam_eq.py`), un motore DSP nativo C 64-bit / 32-bit float con callback lock-free e memoria condivisa POSIX (`sonobeam_jack.py`), un modulo condiviso per configurazioni sicure e routing JACK (`sonobeam_common.py`) e un livello di astrazione hardware/OS (`sonobeam_hal.py`):
* **Motore DSP C 64-bit Unificato a Latenza Zero (`SonoBeam_Hub`)**: un singolo callback real-time C elabora in un solo ciclo JACK i **4 banchi EQ parametrici a 32 bande (`double` 64-bit IEEE 754)** per **Musica**, **Jingle**, **Mic 1** e **Mic 2**, il **mixer a 2 microfoni con Auto-Ducking sidechain** (`highpass=f=85`) attivo sia sulla musica sia sui tappeti jingle, il **soft-limiter finale** e l'**ascolto locale simultaneo senza eco** (`monitor_out_1/2`), aggiornando ogni parametro dal vivo in **0.0 ms** tramite memoria condivisa POSIX (`shm_open` + `mmap`).
* **Cartucciera Broadcast 12 Pad (`SonoBeam_jingle.py`) con EQ Dedicato**: griglia `3x4` (`F1`–`F12`) instradata su `SonoBeam_Hub:jingle_in_1/2` con volume trim individuale per singolo pad, **Loop** per tappeti musicali, Master Volume, **Fade-Out allo stop (`ESC`)**, rinomina rapida e accesso diretto al **4° banco EQ dedicato ai Jingle** senza alterare l'equalizzazione della musica.
* **Pipeline di cattura, metering e standby silenzioso a bassa latenza**: un singolo processo `ffmpeg` (`ffmpeg6` / `ffmpeg`) preleva il mix finale da `SonoBeam_Hub:broadcast_out_1/2` (`-fflags +nobuffer+flush_packets -flags low_delay`), invia il flusso all'encoder di rete (con supporto nativo **SSL / TLS / HTTPS** e **standby silenzioso reale** che mantiene fisso il LED giallo su Icecast / Caster.fm anche con Ogg Vorbis e Opus) e alimenta in parallelo il misuratore **EBU R128** affiancato dai **Peak Meter atomici C a 0% CPU** con palette ad alto contrasto **azzurro / bianco / rosso scuro**.
* **Equalizzatore Parametrico Standalone 32 Bande (`SonoBeam_eq.py`)**: calcolo dei coefficienti biquad RBJ a **64-bit float** con grafico logaritmico in tempo reale, modalità **Stereo**, **Dual-Mono (L/R)** e **Mid/Side** e **4 banchi indipendenti** per **Musica**, **Jingle**, **Mic 1** e **Mic 2** aggiornabili live senza click né interruzioni.
* **Regia Vocale Autonoma & Auto-Ducking (`SonoBeam_voice.py`)**: modulo separato "clicca e vai" per dirette e podcast con **2 microfoni indipendenti** (JACK/PipeWire e USB con compensazione anti-drift asincrona `aresample=async=1`), uscita monitor dedicata senza ritorno voce (`No Voce Mon`) e attenuazione automatica della musica eseguita in tempo reale nell'Hub C.
* **Backend nativo kernel NetBSD `audio(4)` / `pad(4)` (`16-bit s16le`)** con controllo diretto tramite `audioctl`.
* **Gerarchia qualitativa codec** (`Opus -> Ogg Vorbis -> AAC -> MP3 -> FLAC -> WAV`), preset TX adattivi con LED di attivazione, resampler polifase `libsoxr`, dithering, cifratura **SSL/TLS (HTTPS)** e sincronizzazione metadati in tempo reale da **qualsiasi player o browser compatibile D-Bus MPRIS** (Strawberry, VLC, Audacious, Rhythmbox, Clementine, Elisa, DeaDBeeF, Spotify, mpv, browser web + ICY).

---

## Tool Consigliato per Librerie `.opus` — The-Opus-Cleaner-Hi-Fi & Strawberry

Nelle trasmissioni radiofoniche e broadcast moderne, **EBU R128** è lo standard di riferimento per il controllo della loudness. Per ottenere la massima precisione e fedeltà da **SonoBeam** quando trasmetti librerie in formato **`.opus`**, è consigliato pre-processare i brani con **[The-Opus-Cleaner-Hi-Fi](https://github.com/turms303-web/The-Opus-Cleaner-Hi-Fi)** e riprodurli tramite **Strawberry Music Player** con la normalizzazione **EBU R128 attiva**:

* **Preparazione con The-Opus-Cleaner-Hi-Fi (`-bsf:a opus_metadata=gain=0`)**: molti file `.opus` scaricati o codificati da terzi contengono un `Output Gain` non nullo nell'header o tag ReplayGain/R128 errati che falsano il livello di riproduzione. Attraverso il bitstream filter lossless `-bsf:a opus_metadata=gain=0` e la pulizia completa dei metadati accessori (`-map_metadata -1 -map_metadata:s:a -1`), **The-Opus-Cleaner-Hi-Fi** riporta l'header a `0 dB` **senza alcuna ricodifica** (`-c:a copy`), permettendo a Strawberry di eseguire un'analisi **EBU R128 reale ed esatta** direttamente sul segnale audio effettivo.
* **Attivazione EBU R128 in Strawberry**: **Strawberry** è attualmente l'unico player che integra una gestione reale e trasparente dello standard **EBU R128** operando interamente nella catena audio a 32-bit float. Attivando la normalizzazione **EBU R128** nelle impostazioni di Strawberry (e calibrando il livello target/preamp in base alla fascia di bitrate riportata nella tabella sottostante), tutti i brani vengono allineati allo standard broadcast prima di entrare in SonoBeam, dove potrai verificarne in tempo reale i valori (`Momentary LUFS`, `Integrated LUFS`, `True Peak`) sul misuratore EBU R128 integrato.
* *(Nota: The-Opus-Cleaner-Hi-Fi sovrascrive i file elaborati rimuovendo copertine e tag; esegui il cleaning su una copia dedicata alla messa in onda radiofonica se desideri conservare i tag nella libreria personale).*

### Target LUFS Consigliati in Base al Bitrate (kbps)

Per evitare clipping inter-sample (*True Peak* > `-1.0 dBTP`) e artefatti di compressione nei codec lossy, regola il livello di uscita della catena (tramite Strawberry / preamp EQ) secondo questi riferimenti **Integrated LUFS**:

| Fascia Bitrate | Target LUFS Consigliato | True Peak Max | Perché questo valore |
| :--- | :--- | :--- | :--- |
| **Basso Bitrate (`<= 96 kbps`)** | **`-18` / `-16 LUFS`** | `-1.5 dBTP` | A bitrate ridotti l'encoder ha meno bit per rappresentare i transienti complessi e le alte frequenze: mantenere un headroom più ampio (`-18` / `-16 LUFS`) impedisce al modello psicoacustico di andare in saturazione e riduce drasticamente il *pre-echo* e la distorsione metallica. |
| **Bitrate Standard (`128 kbps`)** | **`-16` / `-15 LUFS`** | `-1.0 dBTP` | Equilibrio ottimale per lo streaming web/mobile (standard AES TD1008): garantisce volume competitivo senza schiacciare la micro-dinamica, lasciando al codec il margine necessario per codificare con precisione la scena stereo. |
| **Alta Qualità (`192 kbps`)** | **`-15` / `-14 LUFS`** | `-1.0 dBTP` | A 192 kbps (specie con Opus) il codec raggiunge quasi la trasparenza percettiva: `-14 LUFS` (standard Spotify/YouTube/Broadcast moderno) offre impatto e presenza piena mantenendo intacta l'escursione dinamica dei brani ripuliti con *The-Opus-Cleaner-Hi-Fi*. |
| **Massima Fedeltà (`256 – 320+ kbps` / Lossless)** | **`-14` / `-13 LUFS`** *(fino a dinamica nativa)* | `-1.0 dBTP` | Con banda ampia o lossless (Opus 256k, Vorbis Q9, MP3 320k Stereo, FLAC/WAV), l'encoder non soffre di carenza di bit sui picchi: è possibile spingere fino a `-13 LUFS` o lasciare respirare la dinamica originale del master senza alcuna colorazione artificiale. |

---

## Architettura dei File


* **`sonobeam_jack.py`**: motore DSP C nativo (`libsonobeam_jack_*.so`, compilato automaticamente in `~/.config/sonobeam/`) a **32-bit float (`f32le`) / 64-bit IEEE 754** con callback real-time lock-free e memoria condivisa POSIX (`shm_open` + `mmap`). Implementa il patchbay centrale **`SonoBeam_Hub`** (`music_in_1/2`, `jingle_in_1/2`, `mic1_in_1/2`, `mic2_in_1/2`, `broadcast_out_1/2`, `monitor_out_1/2`), **4 banchi EQ parametrici a 32 bande a 64-bit**, auto-ducking sidechain, soft-limiter e peak meter atomici a 0% CPU.
* **`sonobeam_hal.py`**: *Hardware & OS Abstraction Layer* che rileva automaticamente il sistema operativo (`sys.platform`) e astrae configurazione dispositivi, rilevamento microfoni USB, argomenti demuxer di `ffmpeg`, driver `jackd`, bridge PipeWire e commutazione blindata con lock inter-processo del clock master effimero (`SonoBeam_Clock`) per **NetBSD**, **FreeBSD**, **OpenBSD** e **Kubuntu / Linux**.
* **`sonobeam_common.py`**: modulo condiviso per percorsi di configurazione (`0700`), lock inter-processo (`fcntl.flock`), scrittura atomica con permessi stretti `0600`, detection con cache di `ffmpeg`, blacklist anti-rumore desktop (`plasmashell`, `kwin`, `speech-dispatcher`, `pipewire`, `wireplumber`, `SonoBeam_*`) e lettura unificata del grafo JACK/PipeWire.
* **`Sonobeam.py`**: motore core, gestione connessione Icecast/Shoutcast (HTTP e **SSL/TLS HTTPS**) con riconnessione automatica, generatore di silenzio digitale reale (`build_silence_keepalive_pipeline`) per mantenere attivo il LED giallo in standby, pipeline diretta `ffmpeg`/SoXR (`build_ffmpeg_pipeline`) con parser `ebur128`, regex player ancorata (`^client:`), routing stereo deterministico su `SonoBeam_Hub`, polling D-Bus asincrono e client CLI.
* **`SonoBeam_gui.py`**: interfaccia grafica Tkinter/ttk compatta (`1180x650`) organizzata in **7 schede** con misuratore EBU R128 + Peak Meter C atomico (palette **azzurro / bianco / rosso scuro**), controlli **SSL/TLS (HTTPS)** e **Verifica Certificato**, LED di stato a 3 colori (Rosso disconnesso, Giallo standby silenzioso, Verde ON AIR), avvio diretto dei moduli **Regia Voce**, **Equalizzatore** e **Jingle Pad (12)**, oltre al riquadro condiviso di diagnostica live.
* **`SonoBeam_jingle.py`**: cartucciera broadcast autonoma (`1160x640`, ridimensionabile) a **12 Pad (`F1`–`F12`)** instradata su `SonoBeam_Hub:jingle_in_1/2` via bridge JACK/PipeWire nativo o `-f jack` su BSD. Offre rinomina live dei tasti (casella dedicata o tasto destro), trim volume in dB per singolo pad, **Loop**, Master Volume Jingle, **Fade-Out allo stop (`ESC`)** e pulsante diretto **`EQ Jingle (32 Bande)`**.
* **`SonoBeam_voice.py`**: pannello grafico autonomo (`760x490`) per **2 microfoni** (JACK/PipeWire e USB `/dev/audio1`, `/dev/audio2` con compensazione anti-drift `aresample=async=1`) e **Auto-Ducking**. Aggiorna in tempo reale (`0.0 ms`) gain, mute, ducking e monitor diretto senza ritorno voce (`No Voce Mon`) nella memoria condivisa di `SonoBeam_Hub` e legge i picchi voce direttamente dal callback C.
* **`SonoBeam_eq.py`**: equalizzatore parametrico standalone a **32 bande ISO** (`1230x625`) con calcolo coefficienti biquad RBJ a **64-bit float** (`peaking`, `lowshelf`, `highshelf`, `highpass`, `lowpass`, `notch` con pendenza `6`–`24 dB/oct`), grafico logaritmico live, limiter di uscita opzionale e **4 sessioni indipendenti** (`Musica`, `Jingle`, `Mic 1`, `Mic 2`) che scrivono direttamente nella SHM dell'Hub C senza riavviare sottoprocessi.

* **`~/.config/sonobeam/`** *(permessi `0700`, file `0600`)*: directory di configurazione persistente:
  * `sonobeam.conf`: configurazione attiva in formato JSON.
  * `sonobeam.conf.bak`: backup automatico di sicurezza.
  * `jingles.json`: banchi, etichette, volumi e impostazioni Loop della cartucciera 12 Pad.
  * `voice_mixer.conf`: impostazioni salvate della regia microfoni, monitor senza voce e auto-ducking.
  * `eq_music.conf`, `eq_jingle.conf`, `eq_mic1.conf`, `eq_mic2.conf`: configurazioni indipendenti per ciascuna sessione EQ.
  * `10-pad-loopback.conf` / `10-pad-loopback.disable`: profilo loopback virtuale `pad(4)`.
  * `presets.d/` & `eq_presets.d/`: cartelle per i preset personalizzati dell'utente.

---

## Requisiti e Installazione per Sistema Operativo

### Dipendenze comuni
* **Python 3.10+** con modulo `tkinter`
* **`ffmpeg`** (`ffmpeg6` / `ffmpeg`) compilato con `libopus`, `libvorbis`, `libmp3lame`, `aac`, `libsoxr`, `sidechaincompress`, `ebur128` e demuxer/muxer `-f jack`
* **`dbus`** (per l'acquisizione automatica dei titoli da qualsiasi player o browser attivo via D-Bus MPRIS)
* **Strumenti JACK** (`jack_lsp`, `jack_connect`, `jack_disconnect`, `jack_samplerate`) e plugin GStreamer JACK per i player basati su GStreamer (Strawberry, Rhythmbox, Clementine, Elisa, ecc.)

### 1. NetBSD 11.1 (`audio(4)` / `pad(4)` / `jackd -d sun`)
```sh
pkgin install ffmpeg6 jack gst-plugins1-jack dbus py311-Tk
```

### 2. Kubuntu / Linux (`PipeWire` nativo `pw-link` / `libjack` 32-bit Float)
Su **Kubuntu** (22.10 / 24.04 / 26.04 LTS), PipeWire e la libreria client `libjack.so.0` (`pipewire-jack`) sono già integrati nel sistema. SonoBeam utilizza direttamente **`pw-link`**, **`pw-metadata`** e il ponte C nativo lock-free (`sonobeam_jack.py`, compilato al primo avvio con `gcc`) per lavorare esclusivamente a **32-bit float (`F32P`)** senza richiedere `pw-jack`, `jackd` né `jack-tools`:
```sh
sudo apt update
sudo apt install ffmpeg gcc python3-tk dbus-x11 alsa-utils
```
Avviando normalmente `python3 SonoBeam_gui.py`, su Kubuntu il vecchio backend **ALSA 16-bit è stato dismesso e rimosso dall'interfaccia** a favore dell'unico motore nativo **`PipeWire / JACK Nativo [32-bit Float f32le — SonoBeam_Hub]`** nella scheda *JACK & Ascolto Locale* (ALSA resta impiegato solo internamente per l'accesso diretto ai microfoni USB `hw:X,0` nella Regia Vocale / EQ e per identificare le uscite hardware `alsa_output.*` su PipeWire). Il patchbay persistente **`SonoBeam_Hub`** aggancia automaticamente **qualsiasi player audio o browser attivo** (Strawberry, VLC, Audacious, Rhythmbox, Clementine, Elisa, DeaDBeeF, Spotify, mpv, Firefox, Chromium/Chrome/Brave, anche se lasciati sull'uscita predefinita di sistema, dando precedenza automatica a Strawberry solo se sono aperti più player contemporaneamente), instrada l'ascolto locale simultaneo verso le casse (`alsa_output.*`) e gestisce l'inserimento in serie di `SonoBeam_VoiceBus` ed `SonoBeam_EQ_Music` senza bisogno di avviare `jackd` né `pw-jack`.

### 3. FreeBSD (`OSS /dev/dsp` / `jackd -d oss`)
```sh
pkg install ffmpeg jackit gstreamer1-plugins-jack py311-tkinter dbus
```

### 4. OpenBSD (`sndio` / `jackd -d sndio`)
```sh
pkg_add ffmpeg jack gstreamer1-plugins-jack python3-tkinter dbus
```

---

## Permessi & Risoluzione Problemi su NetBSD 11.1

### 1. Permessi dei dispositivi audio (`/dev/audio*`, `/dev/pad*`)
Su NetBSD i device audio sono accessibili in lettura/scrittura agli utenti appartenenti al gruppo **`wheel`** o **`operator`** (oppure all'utente collegato sulla console locale tramite `ttyaction`). Se avvii SonoBeam da una sessione X11/SSH senza permessi sufficienti, `ffmpeg` entrerà in modalità fallback `[TEST 440Hz]`.

* Verifica i permessi correnti:
  ```sh
  ls -l /dev/audio* /dev/sound* /dev/pad*
  ```
* Aggiungi il tuo utente al gruppo `operator` (sostituisci `<utente>` con il tuo username) e riavvia la sessione:
  ```sh
  usermod -G operator <utente>
  ```

### 2. Pacchetto Tkinter mancante (`ModuleNotFoundError: No module named 'tkinter'`)
Su NetBSD il modulo `tkinter` è distribuito in un pacchetto separato rispetto all'interprete Python principale. Installa la versione corrispondente al tuo Python (es. per Python 3.11 o 3.12):
```sh
pkgin install py311-Tk
```

### 3. Loopback virtuale `pad(4)` non presente (`/dev/pad0`)
Se `/dev/pad0` non esiste o non viene aperto, verifica che il driver `pad` sia caricato nel kernel o creane il nodo dispositivo:
```sh
modload pad
cd /dev && sh MAKEDEV pad
```

### 4. Server JACK (`jackd`) e priorità real-time (`-R`)
* Se `jackd` termina immediatamente all'avvio dalla GUI con driver **`sun`**, assicurati che nessun altro programma (es. Firefox o player audio) stia bloccando `/dev/audio` in modalità esclusiva, oppure imposta un `Period` più ampio (`1024` o `2048`).
* Se l'utente non ha privilegi per lo scheduling real-time (`-R`), deseleziona la casella **Real-Time (-R)** nella scheda **JACK & Ascolto Locale** prima di premere **Avvia Server JACK** (oppure avvia manualmente `jackd -d sun -d /dev/audio -r 48000 -p 1024 -n 2`: SonoBeam rileverà automaticamente l'istanza attiva).

### 5. Titoli brano dai player non aggiornati (D-Bus MPRIS)
La sincronizzazione automatica dei metadati interroga qualsiasi player o browser attivo sul bus `org.mpris.MediaPlayer2.*` (Strawberry, VLC, Audacious, Rhythmbox, Clementine, Elisa, DeaDBeeF, Spotify, mpv, browser web) e richiede una sessione D-Bus attiva. Se avvii il window manager tramite `~/.xinitrc`, assicurati di lanciare la sessione grafica con `dbus-launch`:
```sh
exec dbus-launch --exit-with-session startxfce4
```

---

## Le 7 Schede dell'Interfaccia Grafica (`SonoBeam_gui.py`)

1. **Broadcast & Server**:
   * **Misuratore EBU R128 (LUFS / True Peak)** letto da `ffmpeg` (`Momentary LUFS`, `Integrated LUFS` e barre `True Peak` con peak hold) affiancato dal **Peak Meter C Hub (0% CPU)** attivo in tempo reale anche in Modalità Eco.
   * Invio manuale (prioritario rispetto al polling D-Bus finché non cambia brano) e sincronizzazione automatica dei titoli da **qualsiasi player attivo** (Strawberry, VLC, Audacious, Rhythmbox, Clementine, Elisa, DeaDBeeF, Spotify, mpv, browser web) via D-Bus MPRIS (`org.mpris.MediaPlayer2.*`).
   * Registrazione locale simultanea su file (con suffisso data/ora e rotazione automatica `_partN` per evitare sovrascritture accidentali tra sessioni o riconnessioni).
   * Configurazione completa server **Icecast** (`SOURCE`, tutti i codec) e **Shoutcast** (flussi raw **MP3** su connessione ICY standard) con supporto nativo **SSL / TLS (HTTPS)**, **Verifica Certificato** (anche per certificati self-signed) e commutazione automatica della porta `8000` <-> `8443`.
2. **Codec (Ordine Gerarchico)**:
   * **1. Opus** (Priorità massima, nativo 48 kHz, VBR/CBR/Constrained VBR, frame `2.5`–`60` ms, complessità `0`–`10`).
   * **2. Ogg Vorbis** (VBR `Q0`–`Q10`, CBR, ABR).
   * **3. AAC / HE-AAC** (`aac_lc` nativo; `he_aac` e `he_aac_v2` se `ffmpeg` dispone di `libfdk_aac`, ADTS).
   * **4. MP3 (LAME)** (Joint Stereo fino a 192 kbps, Stereo puro L/R a 320 kbps).
   * **5. FLAC** (Lossless compresso, livelli `0`–`8`, `44.1`/`48`/`96` kHz; 16-bit nativo su backend NetBSD `s16le`, 24-bit su backend JACK `f32le`).
   * **6. WAV PCM** (`pcm_s16le`, `pcm_s24le`, `pcm_f32le`).
3. **Preset Streaming (TX)**:
   * Profili calibrati **96 kbps**, **128 kbps**, **192 kbps** e **320 kbps** (256 kbps VBR su Opus, qualità `Q9.0` VBR su Ogg Vorbis e 320 kbps su MP3 Stereo / AAC) dotati di LED di stato/attivazione dedicati e adattamento automatico dei parametri se cambi codec dopo aver selezionato un tier.
4. **DSP, Resampler & Dither**:
   * **Bypass Bit-Perfect** (`resample.disable = true`): quando sample rate di ingresso e uscita coincidono, il segnale viene mappato direttamente (`-map 0:a`) all'encoder senza passare attraverso alcun filtro DSP.
   * **Filtro polifase `libsoxr`**: attivo in caso di cambio sample rate o bypass disabilitato; precisione `16`–`28` bit, risposta di fase (`linear`, `intermediate`, `minimum` per zero pre-ringing) e cutoff roll-off configurabile.
   * **Dithering Bit-Perfect** (`none`, `rectangular`, `triangular`, `shibata`, `lipshitz`): applicato esclusivamente sulle uscite lossless intere (`FLAC` e `WAV pcm_s16le` / `pcm_s24le` con `out_sample_bits=24`) quando avviene un resampling o una riduzione di profondità bit (es. da ingresso JACK 32-bit float a 16/24-bit), restando sempre disattivato su `WAV pcm_f32le`, sui codec lossy e su sorgenti 16-bit già conformi.
   * **Fallback Diagnostico 440 Hz**: se all'avvio dello stream il device (`/dev/audio`, `/dev/pad0`) non è apribile o il server JACK è fermo, `ffmpeg` genera automaticamente un tono di test a 440 Hz (`[TEST 440Hz]`) mantenendo attivo il collegamento al server.
5. **Kernel Clock & Loopback (pad)**:
   * Configurazione diretta di `/dev/audio` tramite `audioctl` (`record.rate`, `record.channels`, `record.blk_ms`). Quando il backend **JACK** è selezionato e `jackd` è attivo, il selettore del *Sample Rate* si allinea e si blocca automaticamente sul clock master del server JACK.
   * Attivazione/disattivazione rapida del profilo loopback virtuale **`pad(4)`** (`/dev/pad0`) per catturare player senza JACK.
6. **JACK & Ascolto Locale**:
   * Selettore backend tra **NetBSD Kernel `audio(4)`/`pad(4)` [16-bit `s16le`]** e **JACK Audio Server [32-bit Float `f32le`]**.
   * Avvio, arresto e ispezione (`jack_lsp -c`) del demone `jackd` con driver **`sun`** (scheda audio NetBSD per ascolto locale + broadcast) o **`dummy`** (regia silenziosa).
   * **Router Audio automatico**: rileva e collega le porte di uscita del player selezionato tramite regex severa ancorata (`^client:`) e blacklist anti-rumore desktop (escludendo notifiche KDE/Plasma, demoni audio e porte interne `SonoBeam_*`) contemporaneamente a `SonoBeam_Hub:music_in_1/2` (32-bit float -> `ffmpeg`) e a `system:playback` / `alsa_output.*` (casse/cuffie locali) preservando l'ordine stereo L/R.
   * Pulsanti **Apri Regia Voce / Mic**, **Apri Equalizzatore / DSP** e **Apri Jingle Pad (12)**: avviano rispettivamente `SonoBeam_voice.py`, l'equalizzatore parametrico standalone `SonoBeam_eq.py` e la cartucciera broadcast `SonoBeam_jingle.py`.
7. **Salvataggio & Diagnostica**:
   * Salvataggio/ripristino di `sonobeam.conf` e `.bak`, gestione preset in `presets.d/` e snapshot live del kernel (`audioctl -a`).

---

## Guida Rapida: Catena 32-bit Float con Qualsiasi Player + Ascolto Locale

1. Apri la scheda **JACK & Ascolto Locale** in `SonoBeam_gui.py`.
2. Seleziona il backend **PipeWire / JACK Audio Server [32-bit Float f32le]** (su Kubuntu/Linux è già attivo di default; su BSD seleziona il driver `sun`, `oss` o `sndio` e clicca su **Avvia Server JACK**).
3. Spunta sia **Auto-connetti Sorgente** sia **Ascolto Locale Simultaneo**.
4. Nel tuo **player audio o browser** (Strawberry, VLC, Audacious, Rhythmbox, Clementine, Elisa, DeaDBeeF, Spotify, mpv, Firefox, Chromium/Chrome/Brave): su Kubuntu puoi lasciare l'uscita su **Predefinito** (PipeWire) oppure scegliere **JACK Audio Connection Kit**; su BSD seleziona **JACK Audio Connection Kit** (oppure usa `/dev/pad0` su NetBSD per player privi di JACK). Se usi **Strawberry**, **attiva la normalizzazione EBU R128** (lo standard delle trasmissioni broadcast, previa pulizia dei file `.opus` con **[The-Opus-Cleaner-Hi-Fi](https://github.com/turms303-web/The-Opus-Cleaner-Hi-Fi)** per un'analisi esatta) e lascia disattivato l'equalizzatore interno del player (affidando l'eventuale equalizzazione al modulo dedicato `SonoBeam_eq.py` a 64-bit float).
5. Avvia la riproduzione nel player e clicca su **AVVIA STREAM** in SonoBeam:
   * L'audio viaggia a **32-bit float** attraverso il patchbay persistente **`SonoBeam_Hub`** direttamente dentro `ffmpeg` senza troncamenti a 16 bit.
   * Contemporaneamente ascolti il flusso sulle tue casse o cuffie locali (`system:playback` / `alsa_output.*`).

---

## Guida Rapida: Dirette con 2 Microfoni & Auto-Ducking (`SonoBeam_voice.py`)

Per alternare podcast/musica automatica a interventi dal vivo con uno o due microfoni a **latenza zero (0.0 ms)** e senza rischio di deriva di clock (*drift*):

1. Con il server **JACK / PipeWire** attivo (e anche mentre `SonoBeam` è già **ON AIR**), clicca su **Apri Regia Voce / Mic** nella scheda **JACK & Ascolto Locale** di `SonoBeam_gui.py` (oppure avvia `python3 SonoBeam_voice.py --autostart`; senza `--autostart` il pannello si apre in Standby e va attivato con **ATTIVA BUS VOCE**).
2. All'attivazione, **SonoBeam Voice** collega i microfoni direttamente agli ingressi dedicati di `SonoBeam_Hub` (`mic1_in_1/2`, `mic2_in_1/2`) e attiva il DSP in C senza riavviare né interrompere lo streaming:
   * **`SonoBeam_Hub:broadcast_out_1/2` -> `SonoBeam_Capture`**: invia in onda il mix completo **Musica (con EQ e ducking) + Mic 1 (con EQ) + Mic 2 (con EQ) + Soft-Limiter**.
   * **`SonoBeam_Hub:monitor_out_1/2` -> `system:playback` / `alsa_output.*`**: con la spunta **No Voce Mon** attiva (default), invia in cuffia/casse **solo la musica** (già attenuata dal ducking quando parli) a latenza zero e senza ritorno della tua voce; deselezionando **No Voce Mon** si ascolta invece il mix completo anche in cuffia.
3. Premi **Rileva USB** per individuare e assegnare automaticamente i microfoni collegati (`audiocfg` / `/dev/audio1`.. su BSD oppure sorgenti PipeWire/ALSA su Linux), oppure configura manualmente **Mic 1 (Conduttore)** e **Mic 2 (Ospite)** (canali `1` o `2`, *Gain Trim* in dB).
4. Controlla il misuratore in tempo reale **`VOCE PEAK (Hub C)` (dBFS)** (attivo a **0% CPU** direttamente dal callback C) per tarare il *Gain Trim* e la *Soglia Voce* dell'**Auto-Ducking** (*Attenuazione Musica*, *Attacco* e *Rilascio*): ogni modifica a **ON AIR / MUTED**, gain o ducking viene scritta istantaneamente nella memoria condivisa POSIX di `SonoBeam_Hub` senza click né interruzioni.
5. Quando chiudi la finestra **SonoBeam Voice** (o clicchi su **DISATTIVA BUS VOCE**), i microfoni vengono disattivati in `0.0 ms` e `SonoBeam_Hub` prosegue in bypass diretto sulla musica.

---

## Guida Rapida: Cartucciera Broadcast 12 Pad & EQ Dedicato (`SonoBeam_jingle.py`)

**SonoBeam Jingle Pad** è una cartucciera autonoma a **12 tasti (`F1`–`F12`)** pensata per lanciare sigle, spot, effetti sonori e tappeti musicali in loop durante la diretta senza toccare l'equalizzazione della musica:

1. **Avvio & Caricamento**:
   * Clicca su **Apri Jingle Pad (12)** nella scheda **JACK & Ascolto Locale** di `SonoBeam_gui.py` (oppure avvia `python3 SonoBeam_jingle.py`).
   * Carica qualsiasi file audio (`MP3`, `WAV`, `FLAC`, `OGG`, `Opus`, `AAC`) tramite **Sfoglia...** su ciascuno dei 12 slot, rinomina il tasto direttamente nella casella **`Tasto:`** (o facendo **tasto destro** sul pulsante) e regola il trim **Vol (dB)** o l'opzione **Loop**.
2. **Percorso Audio Separato + Auto-Ducking**:
   * Ogni jingle viene riprodotto attraverso le porte dedicate **`SonoBeam_Hub:jingle_in_1/2`**, passando nel **4° banco EQ a 32 bande (`SonoBeam_EQ_Jingle`)** prima di sommarsi alla musica. In questo modo puoi ripulire o equalizzare i file dei jingle lasciando **100% intatta l'equalizzazione del player musicale**.
   * Quando attivi un tappeto musicale in **Loop** e parli al microfono, l'**Auto-Ducking** attenua automaticamente sia la musica sia il jingle sotto la tua voce.
3. **Controllo Live & Scorciatoie**:
   * Premi **`F1`–`F12`** (o clicca sul pad) per avviare o fermare un jingle con **Fade-Out morbido** configurabile in millisecondi, premi **`ESC`** per fermare istantaneamente tutte le cartucce attive (`STOP TUTTI`), oppure clicca su **EQ Jingle (32 Bande)** per aprire subito l'equalizzatore dedicato ai jingle.

---

## Guida Rapida: Equalizzatore Parametrico 32 Bande (`SonoBeam_eq.py`)

**SonoBeam EQ** è un modulo standalone a **0.0 ms di latenza** che scrive direttamente nei **4 banchi biquad 64-bit** della memoria condivisa di `SonoBeam_Hub`, permettendo di equalizzare separatamente la musica, i jingle e i due microfoni senza processi intermedi:

1. **Avvio**:
   * Clicca su **Apri Equalizzatore / DSP** nella scheda **JACK & Ascolto Locale** di `SonoBeam_gui.py`, oppure avvia da terminale:
     * `python3 SonoBeam_eq.py` (apre il banco **Musica** — Banco C #0)
     * `python3 SonoBeam_eq.py --mic1` (apre il banco **Mic 1** — Banco C #1)
     * `python3 SonoBeam_eq.py --mic2` (apre il banco **Mic 2** — Banco C #2)
     * `python3 SonoBeam_eq.py --jingle` (apre il banco **Jingle** — Banco C #3)
     * `python3 SonoBeam_eq.py --all` (apre contemporaneamente le **4 finestre distinte**: Musica + Jingle + Mic 1 + Mic 2)
2. **Elaborazione Live Senza Click & Multi-Finestra**:
   * Ogni banco applica 32 filtri biquad RBJ in doppia precisione (`double` 64-bit IEEE 754) direttamente nel callback real-time C di `SonoBeam_Hub`, prima del mixer voce e dell'auto-ducking.
   * Muovendo qualsiasi slider o modificando frequenza, Q, guadagno o modalità (**Stereo**, **Dual-Mono**, **Mid/Side**), i nuovi coefficienti vengono caricati tramite doppio buffer atomico lock-free senza mai interrompere l'audio in onda.
   * Dalla barra superiore di qualsiasi finestra EQ puoi aprire al volo le altre sessioni tramite i pulsanti **`+ Musica`**, **`+ Jingle`**, **`+ Mic 1`**, **`+ Mic 2`** oppure **`Apri Tutti (Musica + Jingle + Mic 1 + Mic 2)`**.
3. **Controlli DSP & Chiusura Pulita**:
   * Scegli tra elaborazione **Stereo (Linked)**, **Dual-Mono (Left/Right)** o **Mid/Side**, regola le 32 bande tramite slider o *Inspector Parametrico* oppure applica i preset inclusi (*Broadcast Warmth*, *Voice Presence & De-Ess*, *Loudness / Night Radio*, *Subsonic Cut 30Hz*, *Air & Sheen*).
   * Alla chiusura della finestra (o premendo **DISATTIVA BUS EQ**), il banco corrispondente nell'Hub C viene posto istantaneamente in bypass (`0.0 ms`).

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
| `--proto {icecast,shoutcast}` | Protocollo server di destinazione (`shoutcast` supporta esclusivamente il codec `mp3` su ICY) |
| `--host <ip>` / `--port <n>` | Indirizzo e porta del server |
| `--mount <path>` | Mountpoint Icecast (es. `/live.opus`) |
| `--user <utente>` / `--pass <pwd>` | Credenziali di autenticazione al server |
| `--name <nome>` | Nome pubblico della stazione radio |
| `--genre <genere>` | Genere musicale dello stream |
| `--url <url>` | URL informativo associato allo stream |
| `--backend {netbsd,jack}` | Backend di cattura: `netbsd` (16-bit `s16le`) o `jack` (32-bit float `f32le`) |
| `--jack-client <nome>` | Nome del client JACK registrato da SonoBeam (default `SonoBeam_Capture`) |
| `--dev <device>` | Dispositivo audio NetBSD (es. `/dev/audio`, `/dev/pad0`) |
| `--rate <hz>` | Frequenza di campionamento in Hz (es. `44100`, `48000`, `96000`) |
| `--channels {1,2}` | Numero di canali audio (`1` = mono, `2` = stereo) |
| `--blk-ms <ms>` | Dimensione blocco buffer kernel NetBSD (`record.blk_ms`) in ms |
| `--codec {opus,vorbis,aac,mp3,flac,wav}` | Codec audio in uscita |
| `--bitrate <kbps>` | Bitrate target in kbps |
| `--ssl` | Abilita connessione cifrata SSL / TLS (HTTPS) verso Icecast / Shoutcast |
| `--ssl-no-verify` | Accetta certificati SSL / TLS self-signed |
| `--record <file>` | Salva una copia locale dello stream codificato |
| `--title "<Artista - Brano>"` | Imposta il titolo iniziale dello stream |
