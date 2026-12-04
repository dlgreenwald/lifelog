# Firmware-OTA Architecture

This document describes the architecture of the ESP32-S3 firmware for the LifeLog wearable audio recorder. It covers the FreeRTOS task model, core assignment, data flow, and shared state.

## System Overview

The firmware runs on a Seeed XIAO ESP32-S3 Sense (dual-core 240MHz, 8MB PSRAM, 8MB flash). Audio is captured from the built-in PDM microphone, processed through esp-sr for noise suppression and voice activity detection, encoded to Opus, and either uploaded directly over WiFi or stored on the SD card for later upload.

```mermaid
graph TB
    subgraph Hardware["Hardware"]
        mic["PDM Mic<br/>(GPIO 42/41)"]
        sd["SD Card<br/>(GPIO 21, SPI 10MHz)"]
        wifi["WiFi<br/>(ESP32-S3)"]
        touchpad["Touch Pad T1<br/>(GPIO 1)"]
        camera["OV2640 Camera<br/>(Sense expansion board)"]
    end

    subgraph Core0["Core 0"]
        feed["afeFeedTask<br/>8KB stack, pri=5"]
    end

    subgraph Core1["Core 1"]
        fetch["afeFetchTask<br/>8KB stack, pri=5"]
        writer["writerTask<br/>48KB stack, pri=5"]
        upload["uploadTask<br/>16KB stack, pri=2"]
        photo["photoTask<br/>8KB stack, pri=2"]
        mon["uploadMonitorTask<br/>12KB stack, pri=1"]
        touch["touchTask<br/>3KB stack, pri=1"]
        loop["Arduino loop<br/>(OTA + stats)"]
    end

    subgraph Shared["Shared"]
        ring["Ring Buffer<br/>32 slots × 512 samples"]
        mutex["sdMutex<br/>(Recursive)"]
        cache["sdDirCache<br/>(static RAM, 64-entry)"]
    end

    afe["esp-sr AFE<br/>(NSNET2 + WebRTC VAD)"]
    opus["Opus Encoder<br/>(24kbps, 20ms frames)"]
    server["Server<br/>192.168.68.190:8444"]

    mic -->|"I2S DMA<br/>4×1024 samples"| feed
    feed -->|"afe_handle->feed()"| afe
    afe -->|"afe_handle->fetch()<br/>NS-cleaned audio + VAD state"| fetch
    fetch -->|"Ring buffer write"| ring
    ring -->|"Ring buffer read"| writer
    writer -->|"PCM frames"| opus

    opus -->|"Opus/OGG → PSRAM"| writer
    writer -->|"opus_file_end()"| decision{{"Buffer<br/>flush?"}}
    decision -->|"voice end or<br/>threshold"| enq["xQueueSend(uploadJob)"]
    decision -->|"continuing<br/>utterance"| reinit["opus_init_stream()"]
    enq -->|"async"| upload["uploadTask<br/>(core 1, pri=2)"]
    upload -->|"uploadFileFromMemory()"| wifi
    upload -.->|"on HTTP fail"| writeSD["write_file_to_sd_from_buf()"]
    writeSD -->|"/lifelog/rec_<epoch>S<n>.opus"| sd
    sd -->|"SD.remove() on HTTP 200"| mon
    mon -->|"sdDirCache iteration<br/>every 30s"| wifi
    wifi -->|"multipart upload"| server

    touchpad -->|"touchRead()<br/>50Hz poll"| touch
    touch -->|"adaptive baseline<br/>triple-tap via Button2"| photo
    photo -->|"cameraInit/capture/deinit<br/>on each tap"| camera
    photo -->|"whole-file sdMutex lock<br/>64KB chunks"| sd
    photo -.->|"/photos/photo_<name>.jpg<br/>registered in dir cache"| sd
    mon -.->|"photo entries after audio<br/>uploadPhotoFile() → POST /api/v1/photos"| wifi

    style Core0 fill:#e8f5e9
    style Core1 fill:#e3f2fd
    style Shared fill:#fff3e0
    style Hardware fill:#fce4ec
```

> **Core 0** — isolated I2S reads. Keeps DMA off core 1 where SD and WiFi run.
> **Core 1** — audio processing, SD I/O, and upload monitoring. `uploadMonitorTask` is low-priority (pri=1) and sleeps 30s between cycles. `photoTask` (pri=2) runs the on-demand camera capture below the audio tasks (pri=5); `touchTask` (pri=1) polls the touch pad via Button2 and stays schedulable during captures.

## Core Assignment

The dual-core ESP32-S3 is split deliberately:

| Core | Tasks | Rationale |
|------|-------|-----------|
| **Core 0** | `afeFeedTask` only | Isolates I2S DMA reads from SD/WiFi contention. DMA and FSPI share internal bus resources — keeping DMA on a separate core prevents bus conflicts. |
| **Core 1** | `afeFetchTask`, `writerTask`, `uploadTask`, `photoTask`, `uploadMonitorTask`, `touchTask`, Arduino `loop()` | All audio processing, file I/O, and network operations run here. `uploadTask` (pri=2) owns all HTTP uploads — never blocks the writer. `photoTask` (pri=2, 8KB stack — internal RAM must stay ≥16KB contiguous for cam_hal's DMA buffer) is parked on a notification and runs camera init → UXGA JPEG capture → `/photos/` SD save → camera deinit per triple-tap, below the audio tasks (pri=5). `uploadMonitorTask` (pri=1) wakes every 30s and handles SD-resident orphan files. `touchTask` (pri=1, 3KB stack) polls `touchRead(T1)` at 50 Hz through Button2's virtual-button loop with an adaptive baseline (EMA, quiet-window gated, NVS-persisted). |

```mermaid
graph TB
    subgraph Core0["Core 0 (CPU0)"]
        feed["afeFeedTask<br/>Priority: 5<br/>Stack: 8KB"]
    end

    subgraph Core1["Core 1 (CPU1)"]
        fetch["afeFetchTask<br/>Priority: 5<br/>Stack: 8KB"]
        writer["writerTask<br/>Priority: 5<br/>Stack: 48KB"]
        upload["uploadTask<br/>Priority: 2<br/>Stack: 16KB"]
        mon["uploadMonitorTask<br/>Priority: 1<br/>Stack: 12KB"]
        loop["Arduino loop()<br/>Priority: 1<br/>Stack: default"]
    end

    feed -->|"raw audio<br/>(AFE pipeline)"| fetch
    fetch -->|"ring buffer<br/>notification"| writer
    writer -->|"xQueueSend<br/>async job"| upload
    mon -->|"sdDirCache<br/>WiFi status"| upload

    style Core0 fill:#e8f5e9
    style Core1 fill:#e3f2fd
```

> **Why separate cores?** I2S DMA and FSPI (SD card) share internal bus resources on ESP32-S3. Running DMA on core 0 prevents bus contention with SD writes.
>
> **Why a separate uploadTask?** The writer must never block on HTTP — long uploads (>1s) would cause the ring buffer to overflow while the writer waits on WiFi. `uploadTask` (core 1, pri=2) owns all HTTP I/O. It receives jobs via a FreeRTOS queue (depth=3), copies the PSRAM buffer for safety, and calls `uploadFileFromMemory()`. On HTTP failure it falls back to `write_file_to_sd_from_buf()` and always `free()`s the buffer. The writer is blocked only on `ps_malloc` + memcpy (~7ms for 1MB) and `opus_init_stream()` (~free) before resuming ring drain.

## Audio Pipeline

The audio pipeline transforms raw PDM microphone samples into Opus-encoded OGG files. Audio is accumulated in PSRAM and either uploaded directly from memory or written to the SD card when WiFi is unavailable. Long utterances that exceed the PSRAM buffer threshold are automatically flushed to SD as a new segment mid-utterance.

### Voice-end flush (per-utterance)

On voice end, `writerTask`:
1. Drains all remaining ring buffer items
2. Finalizes the OGG stream (`opus_file_end()`)
3. Allocates a PSRAM copy, enqueues an `UploadRequest` via `xQueueSend()`, and immediately reinitiates the stream

### Buffer-threshold flush (per-segment)

If `mem_buf_pos > SD_FLUSH_THRESHOLD` (1MB − 256KB) while still recording, the buffer is flushed as a new segment file before encoding continues. This caps maximum PSRAM usage regardless of utterance length. The segment counter increments, `chunkIndex` is advanced, and recording continues with a fresh PSRAM buffer.

### Async upload path

On both voice-end and buffer-threshold flush, `writerTask`:
1. `opus_file_end()` — finalizes the OGG stream into `mem_buf`
2. `ps_malloc` + memcpy — copies the buffer (writer retains `mem_buf` for the continuation)
3. `opus_init_stream()` — reinitiates a fresh encoder with a new PSRAM buffer
4. `xQueueSend(uploadQueue, &req, 0)` — enqueues the job and immediately resumes draining the ring buffer

`uploadTask` (core 1, pri=2) owns the job from this point:
- Calls `uploadFileFromMemory()` with the copied buffer
- On HTTP failure: calls `write_file_to_sd_from_buf()` (SD fallback)
- Always `free()`s the copied buffer

`uploadMonitorTask` handles SD-resident orphan files only — files that arrived there when WiFi was down or OAuth wasn't ready.

### write_file_to_sd_from_buf()

Writes the current PSRAM buffer to `/lifelog/rec_<epoch>S<n>.opus`, then adds the file to `sdDirCache`. A flush (`f.flush()`) is called before `f.close()` to force the FAT cache to the SD card media — see [SD Durability](#sd-durability).

## Upload Monitor Task

`uploadMonitorTask` runs every 30 seconds on Core 1 (pri=1, 12KB stack). It handles **orphan SD files only** — files written by `uploadTask` on HTTP failure, by `uploadFile()` during WiFi downtime, or captured by `photoTask` (`/photos/*.jpg`). Each cycle:
1. Logs WiFi status and cached file count
2. If WiFi is up and cache is non-empty, walks the cache in **two passes: all audio entries first, then photo entries** (a repeatedly failing photo can never starve audio recovery). Audio goes via `uploadFile()`; photos go via `uploadPhotoFile()` → PSRAM read → `uploadPhotoFromMemory()` → `POST /api/v1/photos` (multipart `captured_at` + `file`, OAuth bearer)
3. Deletes the file from SD + cache on success (photos: server-side sha256 dedup makes retries idempotent — `duplicate: true` responses count as success)
4. Breaks on first failure, waits for next 30s cycle
5. Photos captured before SNTP sync (`photo_boot<millis>.jpg`, epoch 0) are skipped — never uploaded with a guessed timestamp; a later cache rebuild re-registers them with a real epoch

Photos ride the monitor path exclusively — they never enter the live `uploadQueue` (`uploadTask`).

`uploadTask` handles all in-memory uploads (the common path). `uploadMonitorTask` is the catch-all for the SD tier.

## SD Directory Cache

Directory cache avoids repeated SD directory scans. The cache is a 64-entry struct (static RAM, `~4.6KB`) scanned once at startup.

| Function | Behavior |
|----------|----------|
| `sdDirCacheInit()` | Scans `/lifelog` (`.opus`/`.wav`) **and `/photos` (`.jpg`)**, parses epochs from filenames (`photo_boot*` → 0), sorts alphanumerically (also puts `/lifelog` before `/photos`), logs count |
| `sdDirCacheGetEntry(i, &epoch)` | O(1) index lookup; returns `nullptr` if `i >= count` |
| `sdDirCacheGetCount()` | Returns current entry count |
| `sdDirCacheAdd(path, epoch)` | Appends to end (assumes timestamp-ordered insertion); returns false if `!valid` or full |
| `sdDirCacheRemove(path)` | Linear search + shift-down removal |
| `sdDirCacheInvalidate()` | Clears cache (forces rebuild on next init) |

## SD Durability

**Critical fix**: `VFSFileImpl::close()` in the ESP32 Arduino SD library calls `fclose()` but does **not** call `fsync()`. This means file data can remain in the kernel's FAT page cache and be lost on power loss.

`write_file_to_sd()` works around this by calling `f.flush()` before `f.close()`:
```cpp
f.flush();   // fflush() + fsync() — forces kernel page cache → SD card flash
f.close();
```

This is the workaround applied upstream in [espressif/arduino-esp32#1293](https://github.com/espressif/arduino-esp32/issues/1293) for `File::flush()`. Both `flush()` and `close()` return `void` on ESP32 Arduino, so errors are silently ignored by the library.

## Shared State and Synchronization

All shared state between tasks is protected by mutexes or FreeRTOS primitives.

```mermaid
graph TB
    subgraph SharedState["Shared State"]
        sd_mutex["sdMutex<br/>(Recursive Mutex)"]
        ring_mutex["ring_mutex<br/>(Mutex)"]
        cache["sdDirCache<br/>(PSRAM struct, 64-entry)"]
        head["ring_head<br/>volatile uint32_t"]
        tail["ring_tail<br/>volatile uint32_t"]
        used["ring_used[32]<br/>volatile bool[]"]
        recording["recording<br/>volatile bool"]
        utt_id["utteranceId<br/>volatile uint32_t"]
        chunk_idx["chunkIndex<br/>volatile uint32_t"]
        is_final["isFinal<br/>volatile bool"]
        ogg_buf["ogg_buf<br/>PSRAM 16KB"]
        flushed["pages_flushed<br/>volatile bool"]
    end

    fetch["afeFetchTask"]
    writer["writerTask"]
    mon["uploadMonitorTask"]

    fetch -->|"acquires to write ring buffer"| ring_mutex
    fetch -->|"writes VAD state"| recording
    fetch -->|"writes"| utt_id
    fetch -->|"writes"| chunk_idx
    fetch -->|"writes"| is_final

    writer -->|"acquires to read ring buffer"| ring_mutex
    writer -->|"reads VAD state"| recording
    writer -->|"acquires for SD writes"| sd_mutex

    mon -->|"acquires for SD reads"| sd_mutex
    mon -->|"reads"| cache

    style SharedState fill:#fff3e0
```

> **sdMutex** is recursive — allows nested locking from upload stream chunks (64KB read → release → re-acquire).
>
> **ring_mutex** guards ring buffer head/tail/used[] between afeFetchTask (producer) and writerTask (consumer).
>
> **uploadQueue** (depth=3) connects writerTask to uploadTask. Owned by `upload.cpp` via `setUploadQueueHandle()` / `getUploadQueueHandle()` — avoids cross-TU extern linkage issues on ESP32. Created in `writerInit()` (called from `audioInit()` before AFE init) and consumed by `uploadTask`.

### Ring Buffer Detail

The ring buffer decouples the real-time audio capture from the variable-latency SD write and upload operations.

| Property | Value |
|----------|-------|
| Slots | 32 |
| Samples per slot | 512 |
| Bytes per slot | 1024 (512 × 2 bytes) |
| Total size | 32,768 bytes (32KB) |
| Duration | 1024ms at 16kHz |
| Producer | `afeFetchTask` (writes `ring_head`) |
| Consumer | `writerTask` (reads `ring_tail`) |
| Overflow | Oldest slot dropped, `flushDropCount++` |

```mermaid
graph TB
    subgraph RingBuffer["Ring Buffer (32 slots)"]
        s0["slot 0"]
        s1["slot 1"]
        s2["slot 2"]
        s3["..."]
        s15["slot 31"]
    end

    producer["afeFetchTask<br/>(Producer)"]
    consumer["writerTask<br/>(Consumer)"]

    producer -->|"advances"| ring_head["ring_head"]
    consumer -->|"advances"| ring_tail["ring_tail"]

    style RingBuffer fill:#e3f2fd
```

> **Flow:**
> 1. afeFetchTask writes to ring_used[ring_head]
> 2. Advances ring_head = (ring_head + 1) % 32
> 3. Notifies writerTask via xTaskNotifyGive
> 4. writerTask reads from ring_used[ring_tail]
> 5. Advances ring_tail = (ring_tail + 1) % 32
>
> **Overflow:** If ring_used[next_head] is true (slot not consumed), oldest slot is dropped and ring_tail advances.

## Startup Sequence

```mermaid
flowchart TB
    A["Serial.begin(115200)"] --> B["Delay 1000ms"]
    B --> C["bootInit()<br/>Check NVS boot counter<br/>and confirmed flag"]
    C --> D["setupWiFi()<br/>WiFiManager captive portal<br/>AP: LifeLog-Setup<br/>Timeout: 120s"]
    D --> E["setupSD()<br/>SD.begin(SD_CS_PIN, SPI, 10000000)<br/>10MHz SPI clock (down from 25MHz)<br/>Creates /lifelog/ if missing<br/>sdDirCacheInit() — scans /lifelog + /photos"]
    E --> EA["startUploadTask()<br/>16KB stack, Core 1, pri=2<br/>Polls for queue (set by writerInit)"]
    EA --> EB["startUploadMonitorTask()<br/>12KB stack, Core 1, pri=1<br/>30s poll interval"]
    EB --> F["audioInit()<br/>writerInit() — creates uploadQueue<br/>Init I2S PDM (16kHz, mono)<br/>Init esp-sr AFE (NSNET2 + WebRTC VAD)<br/>Init Opus encoder (24kbps, 20ms frames)<br/>Init OGG mux<br/>Create ring buffer"]
    F --> G["setupOTA()<br/>ArduinoOTA init<br/>Hostname: lifelog"]
    G --> H["xTaskCreatePinnedToCore<br/>afe_feed → Core 0"]
    G --> I["xTaskCreatePinnedToCore<br/>afe_fetch → Core 1"]
    G --> J["xTaskCreatePinnedToCore<br/>writer → Core 1"]
    J --> P["photoTaskStart()<br/>8KB stack, Core 1, pri=2<br/>parked on notification"]
    P --> T["touchInputStart()<br/>3KB stack, Core 1, pri=1<br/>Button2 loop @50Hz"]
    H --> K["setWriterTaskHandle()"]
    I --> K
    J --> K
    K --> L["esp_task_wdt_delete(NULL)<br/>Remove loop + idle from WDT"]
    L --> M["bootConfirm()<br/>NVS: confirmed=1, boots=0"]
    M --> N["Log Ready! AFE active"]
```

## Opus/OGG Encoding

| Setting | Value |
|---------|-------|
| Codec | Opus (libopus via esp32_opus) |
| Container | OGG (libogg via codec-ogg) |
| Sample rate | 16 kHz (input) → 48 kHz (OGG granulepos) |
| Frame size | 20ms (320 samples at 16kHz) |
| Bitrate | 24 kbps |
| Complexity | 5 (0-10 scale) |
| Signal type | VOIP |
| Pre-skip | 3840 samples (80ms at 48kHz, per RFC 7845) |
| PSRAM buffer | 1MB initial, grows by 128KB up to 1MB max |
| SD flush threshold | 768KB (1MB − 256KB headroom for EOS encode) |

**OGG Stream Structure:**
1. OpusHead packet (19 bytes) — stream metadata
2. OpusTags packet (28 bytes) — vendor "LifeLog ESP32"
3. Opus audio packets — encoded frames, accumulated in PSRAM
4. EOS (End of Stream) page — flushed on voice end or buffer threshold

**Segment files**: Long recordings are split into segments at the SD flush threshold. Each segment is a complete OGG stream (`rec_<epoch>S<n>.opus`). The server stitches segments into a single recording via `recorded_at` + `utterance_start_ms` timestamps.

**Granulepos Calculation:** OGG granulepos is in 48kHz units. For 16kHz input:
```
granulepos += frame_size * 48000 / 16000  // = frame_size * 3
```

## Error Handling

```mermaid
flowchart TB
    Start(["start"])

    Start --> BR{NVS boots > MAX_BOOT<br/>AND not confirmed?}
    BR -->|"yes"| BR1["Stay in current state<br/>Don't run setup()"]
    BR -->|"no"| BR2["Proceed with setup()"]
    BR1 -.->|"Prevents boot loop<br/>after bad OTA"| AFE

    BR2 --> AFE
    AFE{Model partition<br/>missing or empty?}
    AFE -->|"yes"| AFE1["Log error 'AFE disabled'<br/>afeFeedTask + afeFetchTask<br/>self-delete"]
    AFE -->|"no"| AFE2["Initialize AFE pipeline"]
    AFE1 -.->|"Device still boots<br/>but no audio processing"| RBO
    AFE2 --> RBO

    RBO{ring_used next_head<br/>is true?}
    RBO -->|"yes"| RBO1["Drop oldest slot<br/>flushDropCount++<br/>Advance ring_tail"]
    RBO -->|"no"| RBO2["Write to ring buffer"]
    RBO1 -.->|"Graceful degradation<br/>lose old audio, keep new"| SD
    RBO2 --> SD

    SD{SD.begin<br/>fails?}
    SD -->|"yes"| SD1["Log error<br/>SD unavailable"]
    SD -->|"no"| SD2["SD ready<br/>sdDirCacheInit() scans /lifelog"]
    SD1 -.->|"Device continues<br/>without storage"| MON
    SD2 --> MON

    MON["uploadMonitorTask<br/>every 30s"]
    MON --> UP{WiFi up?<br/>Cache > 0?}
    UP -->|"no"| MONW["Wait 30s, retry"]
    UP -->|"yes"| MONS["Audio entries then photo entries:<br/>uploadFile() / uploadPhotoFile() → POST<br/>SD.remove() on 200<br/>sdDirCacheRemove()"]
    MONS --> SU{Success?}
    SU -->|"yes"| SUC["Delete file, next cache entry"]
    SU -->|"no"| FAIL["Log warn, stop cycle<br/>Retry next interval"]
    SUC --> MON

    style Start fill:#c8e6c9
    style Stop fill:#ffcdd2
```

## Configuration Reference

### Pin Assignments

| Pin | Function | Notes |
|-----|----------|-------|
| GPIO 21 | SD CS | SPI chip select |
| GPIO 42 | I2S PDM CLK | Sense built-in mic |
| GPIO 41 | I2S PDM DIN | Sense built-in mic |

### Audio Pipeline Settings

| Setting | Value | Location |
|---------|-------|----------|
| Sample rate | 16,000 Hz | `audio.h` |
| DMA buffers | 4 × 1024 samples | `audio.cpp` |
| Ring buffer slots | 32 | `audio.cpp` |
| Ring buffer chunk | 512 samples (32ms) | `audio.cpp` |
| PSRAM buffer initial | 1 MB | `writer.cpp` |
| PSRAM buffer max | 1 MB | `writer.cpp` |
| PSRAM buffer growth | 128 KB increments | `writer.cpp` |
| SD flush threshold | 768 KB | `writer.cpp` |
| Opus frame | 20ms (320 samples) | `config.h` |
| Opus bitrate | 24 kbps | `config.h` |
| Opus complexity | 5 | `config.h` |
| SD SPI clock | 10 MHz | `main.cpp` |
| Upload chunk size | 4 KB | `upload.cpp` |
| sdDirCache max entries | 64 | `upload.cpp` |

### AFE Configuration

| Setting | Value |
|---------|-------|
| Type | `AFE_TYPE_VC` (voice command) |
| Mode | `AFE_MODE_LOW_COST` |
| Noise suppression | NSNET2 |
| VAD | WebRTC (fallback via NULL model name) |
| AGC | Enabled — target: −12 dBFS, range: −12 to +45 dB, seed: +20 dB |
| WakeNet | Disabled (weak stubs) |
| Models | Loaded from `model` partition (mmap) |

### Upload Paths

`uploadTask` owns all in-memory uploads. `uploadMonitorTask` handles the SD orphan tier.

| Tier | Path | Notes |
|------|------|-------|
| In-memory (normal) | `uploadTask` → `uploadFileFromMemory()` | Writer's PSRAM copy; deleted from SD on HTTP 200 |
| SD fallback | `uploadTask` → `write_file_to_sd_from_buf()` | On HTTP failure; added to `sdDirCache` |
| SD orphans | `uploadMonitorTask` (30s cycle) | WiFi-down files; `sdDirCache` iteration |

### Server Connection

| Setting | Value |
|---------|-------|
| Host | `192.168.68.190` |
| Port | `8444` |
| Endpoint | `POST /api/v1/upload` |
| Auth | OAuth2 Bearer token (device code flow) |
| Protocol | HTTPS (cert bundle via `esp_crt_bundle_attach`) |

## Memory Layout

| Region | Address | Size | Content |
|--------|---------|------|---------|
| Bootloader | 0x0000 | ~12KB | ESP32-S3 bootloader |
| Partition table | 0x8000 | 4KB | Custom OTA partitions |
| NVS | 0x9000 | 20KB | WiFi config, boot counter |
| OTA data | 0xE000 | 8KB | Active app slot selector |
| app0 | 0x10000 | 3MB | Firmware (primary) |
| app1 | 0x310000 | 3MB | Firmware (OTA backup) |
| model | 0x610000 | 1.9MB | esp-sr models (nsnet2 + mn4q8_cn) |
| Free | 0x800000 | ~1.8MB | Available |

**Total flash used:** ~6.2MB of 8MB

## File Layout (SD Card)

```
/lifelog/
  rec_<epoch>S0.opus   ← segment 0 (first flush, or entire short recording)
  rec_<epoch>S1.opus   ← segment 1 (if buffer threshold hit mid-utterance)
  rec_<epoch>S2.opus   ← segment 2
  ...
```

- Segments are named `<epoch>S<n>` where `<epoch>` is the utterance start time and `<n>` is the zero-padded segment index.
- Segments are individual OGG streams (complete with OpusHead + OpusTags + audio + EOS).
- Deleted after successful upload by `uploadMonitorTask` or `uploadFile()` PSRAM tier.

```
/photos/
  photo_<epoch>.jpg    ← triple-tap capture, wall clock valid (epoch > 1.5e9)
  photo_boot<millis>.jpg ← capture taken before SNTP sync (clock at boot seconds)
```

- Written by `photoTask` on demand (TOUCH1 triple-tap): camera init → one UXGA JPEG → chunked write under `sdMutex` → camera deinit.
- Photos are deliberately **not** added to `sdDirCache` — they stay outside the upload pipeline until a future PR wires device-side photo upload.
- `photoFilename()` falls back to boot-relative names when `time(nullptr)` is not sane (< 1.5e9); SNTP syncs once via RisalDash's server start and is never retried.

## Dependencies

| Library | Version | Purpose |
|---------|---------|---------|
| `tzapu/WiFiManager` | ^2.0.17 | Captive portal WiFi setup |
| `sh123/esp32_opus` | ^1.0.3 | Opus encoder |
| `pschatzmann/codec-ogg` | GitHub HEAD | OGG container mux |
| `espressif/esp-sr` | Commit `4f1b5607` | AFE (NSNET2 + VAD) |
| `LennartHennigs/Button2` | ^2.5.0 | Touch pad input: virtual-button mode (`setButtonStateFunction` over `touchRead(T1)`), multi-click + long-press detection |
| `esp32-camera` | bundled with Arduino core (precompiled, linked by default) | OV2640 driver — `esp_camera_init`/`fb_get`/`fb_return`/`deinit`, no `lib_dep` needed |

Linked esp-sr precompiled libraries: `esp_audio_front_end`, `esp_audio_processor`, `dl_lib`, `vadnet`, `nsnet`, `c_speech_features`, `fst`, `hufzip`, `multinet`, `wakenet`

Weak stubs provided for: FFT symbols (`dl_rfft_*`), dotprod, WakeNet handle — these link against precompiled libs but never execute (AFE type VC + disabled wakenet).
