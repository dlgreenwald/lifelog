# Firmware-OTA Agent Guide

## ⚠️ Documentation Sync Rule

**When making changes to any aspect documented in this file (architecture, task model, pin assignments, audio settings, build commands, model partition, test counts, etc.), you MUST update this AGENTS.md to reflect the change.** Stale docs cause agents to make wrong assumptions. Treat this file as code — if it's wrong, fix it in the same change.

## Project Overview

ESP32-S3 firmware for the LifeLog wearable audio recorder. Captures audio via PDM mic, processes it through esp-sr AFE (noise suppression + VAD), encodes to Opus/OGG, stores on SD card, and uploads to the LifeLog server over WiFi.

**Hardware**: Seeed XIAO ESP32-S3 Sense (8MB flash, 8MB PSRAM, built-in PDM mic + SD slot)

## Architecture

### Audio Pipeline

```
PDM Mic (GPIO42 CLK, GPIO41 DIN)
  → I2S Driver (PDM, 16kHz, 16-bit mono, DMA: 4×1024)
  → afeFeedTask [Core 0, 8KB stack]
      i2s_read() → afe_handle->feed()
  → esp-sr AFE Pipeline (AFE_TYPE_VC, LOW_COST)
      WebRTC VAD + NSNET2 noise suppression
  → afeFetchTask [Core 1, 8KB stack]
      processAfeResult() → VAD state machine → ring buffer
  → writerTask [Core 1, 48KB stack]
      ring buffer → Opus encode → OGG mux → SD file
  → uploadWorkerTask [Core 1, 8KB stack]
      HTTP POST multipart → server → delete file
```

### FreeRTOS Tasks

| Task | Core | Stack | Priority | Role |
|---|---|---|---|---|
| `afe_feed` | 0 | 8192 | 5 | I2S DMA reads → AFE feed |
| `afe_fetch` | 1 | 8192 | 5 | AFE fetch → VAD → ring buffer |
| `writer` | 1 | 49152 in **PSRAM** (`xTaskCreateStatic`, stack from `heap_caps_malloc(MALLOC_CAP_SPIRAM)`) | 5 | Ring buffer → Opus → SD. Real stack usage ~48.9KB (stackHW 208B free; ~1.3KB our code, rest is precompiled libopus depth) — internal DRAM cannot afford it (fragmentation lottery lost the writer silently once; .bss reservation starved WiFi/afe_fetch instead). PSRAM stack frees 49KB internal for WiFi/camera-DMA/photo. Never allocate smaller: it would overflow. Enabled by `CONFIG_SPIRAM_ALLOW_STACK_EXTERNAL_MEMORY=y` in the precompiled framework |
| `uploader` | 1 | 16384 in **PSRAM** (xTaskCreateStatic) | 2 | Background HTTP uploads. HWM ~2.2KB of 16KB — PSRAM stack frees internal for TLS bursts (writer-task precedent) |
| `uploadMon` | 1 | 12288 in **PSRAM** (xTaskCreateStatic) | 1 | 30s orphan cycle: audio entries then photos. HWM ~2KB |
| `photo` | 1 | 8192 | 2 | Parked on notification; camera init → UXGA JPEG → `/photos/` save → deinit per triple-tap. Stack kept small — internal RAM must stay ≥16KB contiguous for cam_hal DMA |
| `touch` | 1 | 3072 | 1 | Button2 virtual-button loop @50Hz, adaptive `touchRead(T1)` baseline |
| `oauth2_poll` | 1 | 8192 internal | 2 | Token refresh lifecycle. **Internal stack is required** — it persists tokens to NVS (spi_flash); see pitfall 9 |
| `loop` (Arduino) | 1 | default | 1 | OTA, stats logging |

**Core 0**: Only `afe_feed` — keeps I2S DMA off core 1 where SD/WiFi run.
**Core 1**: Everything else — audio processing pipeline and I/O.

### Shared State

| Resource | Type | Guards |
|---|---|---|
| `sdMutex` | Recursive mutex | All SD SPI access (`sdTake()`/`sdGive()`) |
| `audioRingBuf` | `RingbufHandle_t` (RTOS NOSPLIT, 32KB PSRAM) | Thread-safe via RTOS xRingbuffer — no mutex needed |
| `recording` | `volatile bool` | VAD state, read by writerTask |
| `utteranceId`, `chunkIndex`, `isFinal` | `volatile` | Utterance metadata |
| `writerTaskHandle` | `TaskHandle_t` | Shared between i2s_fe.cpp (notifies) and writer.cpp (receives) |
| `flushDropCount`, `totalSamplesCaptured` | `uint32_t` | Buffer health counters (extern in audio.h) |
| `ogg_buf` | `uint8_t *` (PSRAM, 16KB) | Deferred SD open — OGG pages buffered until ≥4KB (writer.cpp) |
| `pages_flushed` | `bool` | True after first SD write; false = still buffering (writer.cpp) |
| `busy` | `volatile bool` (photo_task.cpp) | Capture-in-progress flag — touch task checks before requesting (photoCaptureBusy) |
| `photoTaskHandle` | `TaskHandle_t` (photo_task.cpp) | Photo task notify target; photoRequestCapture no-ops if NULL |
| `uploadQueue` | FreeRTOS queue (depth 8) | `UploadRequest` structs (writer.cpp) |

### Ring Buffer

- RTOS `xRingbufferCreateStatic` (NOSPLIT mode): 32 × (1024+16) bytes ≈ 33KB in PSRAM
- Producer: `processAfeResult()` (i2s_fe.cpp) sends chunks; drops oldest on overflow
- Consumer: `writerTask()` (writer.cpp) receives via `xRingbufferReceive()`; blocked via `ulTaskNotifyTake()`
- Thread-safe by design — no mutex needed for xRingbuffer

### Deferred SD Open

- OGG pages accumulate in `ogg_buf` (16KB PSRAM) before opening SD file
- SD file opens only when buffer ≥4KB (~1.3s of audio)
- Short utterances (<4KB) discarded without touching SD
- Pre-generated OGG headers (OpusHead + OpusTags) produced once at init, memcpy'd per stream

## Key Files

| File | Purpose |
|---|---|
| `src/config.h` | ESP log macro restoration (overrides Arduino hijacking), pin assignments, audio format selection, Opus settings |
| `src/settings.h` | Thin wrapper — delegates to `lib/lifelog_core/settings.h` (DeviceSettings, KnownNetwork, addKnownNetwork) |
| `src/main.cpp` | Entry point: setup(), loop(), WiFi, OTA, SD mount, task creation, runtime log levels |
| `src/audio.h` | Shared pipeline interface: ring buffer, extern globals, buffer health accessors |
| `src/audio.cpp` | Ring buffer + producer: audioInit, sdTake/sdGive, startRecording, toggleVAD (TAG="AUDIO") |
| `src/i2s_fe.h` | I2S + AFE public interface |
| `src/i2s_fe.cpp` | I2S PDM driver, AFE init, feed/fetch tasks, processAfeResult (TAG="AFE_FEED") |
| `src/writer.h` | Writer public interface: writerInit, writerTask, queue depth, sample count |
| `src/writer.cpp` | Consumer: Opus/OGG encode, SD write, upload queue, upload worker (TAG="WRITER") |
| `src/upload.cpp` | HTTP multipart upload, file streaming, bulk re-upload (TAG="UPLOAD") |
| `src/upload.h` | Public: uploadFile(), uploadAllRecordings() |
| `src/touch_logic.h` | Header-only pure logic: adaptive touch baseline (EMA, outlier reject, quiet gate, rate cap, stuck timeout), trigger decision — natively testable, zero Arduino deps |
| `src/touch_input.h` | Public: touchInputStart(prio, core) |
| `src/touch_input.cpp` | TOUCH1 input: Button2 virtual button over touchRead(T1), triple-click → photo request, NVS baseline persistence (TAG="TOUCH") |
| `src/camera.h` | Public: cameraInit/Deinit, cameraCaptureJpeg, cameraReturnFb |
| `src/camera.cpp` | OV2640 wrapper: lazy esp_camera_init, UXGA JPEG capture, PSRAM framebuffer, deinit per capture (TAG="CAMERA") |
| `src/photo_task.h` | Public: photoTaskStart(prio, core), photoRequestCapture(), photoCaptureBusy() |
| `src/photo_task.cpp` | Capture worker: notify-parked task, camera capture, whole-file sdMutex SD write to /photos/, registers in sdDirCache for monitor-path upload (TAG="PHOTO") |
| `src/oauth2_client.cpp` | ESP32 OAuth2 Preferences-backed storage for device flow |
| `src/oauth2_client.h` | Public: oauth2ClientInit(), oauth2Client() |
| `src/afe_stubs.h` | Weak stubs for esp-dl/FFT, wakenet, and dl/base symbols not in precompiled libs |
| `lib/lifelog_core/settings.h` | Pure business logic: DeviceSettings struct, KnownNetwork, addKnownNetwork() (zero Arduino deps) |
| `lib/lifelog_core/codec.h` | Opus/OGG codec helpers |
| `lib/lifelog_core/filename.h` | Recording filename generation |
| `test/mocks.h` | Complete ESP32/FreeRTOS/Arduino/Opus/OGG mock layer |
| `test/test_agc.h` | Fixed-point AGC unit tests (9 tests — inlined into test_all.cpp) |
| `test/test_touch.h` | Touch baseline pure-logic tests (12 tests) — header-only SUT, no mocks needed |
| `test/test_all.cpp` | 93 Unity tests across categories (+ 12 touch-baseline tests in `test/test_touch.h`) |
| `partitions/partitions_ota.csv` | OTA partition table with model partition |

## Development Commands

### Build

```bash
cd firmware-ota
pio run -e xiao_esp32s3          # Build only
```

### OTA Update (HTTP, preferred)

The device serves an OTA endpoint at `/update`. **Do not use `pio run -t upload`** — the device runs HTTP OTA, not ArduinoOTA.

```bash
# Build first, then upload via curl:
pio run -e xiao_esp32s3
curl -X POST -F "firmware=@.pio/build/xiao_esp32s3/firmware.bin" \
  http://<device-ip>/update
```

- Device IP: resolve via `avahi-resolve -n LifeLog.local` or check serial log
- Response: `OK, rebooting` on success
- The handler suspends audio tasks during flash write, reboots via a 500ms one-shot timer (not `delay()`) so the HTTP response flushes before restart

### USB Flash (when OTA unavailable)

**Full clean flash** — bootloader + partitions + firmware + models (4 files):

```bash
# 1. Erase entire flash (wipes everything including WiFi config and models)
esptool.py --chip esp32s3 --port /dev/ttyACM1 erase_flash

# 2. Flash bootloader + partition table + firmware
esptool.py --chip esp32s3 --port /dev/ttyACM1 --baud 921600 \
  write_flash \
    0x0 .pio/build/xiao_esp32s3/bootloader.bin \
    0x8000 .pio/build/xiao_esp32s3/partitions.bin \
    0x10000 .pio/build/xiao_esp32s3/firmware.bin

# 3. Pack and flash models (see Model Partition section)
# ... run packing script first ...
esptool.py --chip esp32s3 --port /dev/ttyACM1 --baud 921600 \
  write_flash 0x610000 \
  .pio/libdeps/xiao_esp32s3/esp-sr/model/srmodels.bin

# 4. Reset device — WiFi config portal will appear on first boot
```

**Firmware-only update** (models preserved):

```bash
# Only if models are already on the device and you're not changing them
esptool.py --chip esp32s3 --port /dev/ttyACM1 --baud 921600 \
  write_flash \
    0x0 .pio/build/xiao_esp32s3/bootloader.bin \
    0x8000 .pio/build/xiao_esp32s3/partitions.bin \
    0x10000 .pio/build/xiao_esp32s3/firmware.bin
```

**⚠️ Port must not be held by serial monitor.** Close `pio device monitor` before flashing.

### Tests

```bash
pio test -e test                  # Run all native tests (93 + 12 touch + 7 photo = 112)
```

### Serial Monitor

```bash
pio device monitor                # 115200 baud
```

### WiFi Config

Device creates AP `LifeLog-Setup` on first boot or connection failure. Connect and configure at `http://192.168.4.1`.

## Configuration

### Pin Assignments

| Pin | Function | Notes |
|---|---|---|
| GPIO 21 | SD CS + LED | **Shared** — LED toggle disabled to avoid bus contention |
| GPIO 42 | I2S PDM CLK | Sense built-in mic |
| GPIO 41 | I2S PDM DIN | Sense built-in mic |
| GPIO 1 | Touch pad T1 | Capacitive input, adaptive baseline (`touch_input.cpp`) |
| GPIO 10, 39, 40, 13–18, 38, 47, 48 | OV2640 camera bus | Sense expansion board (XCLK/SIOC/SIOD/PCLK/D0–D7/VSYNC/HREF); no PWDN/RESET pin — init/deinit is the power mechanism |

### Audio Settings

| Setting | Value | Source |
|---|---|---|
| Sample rate | 16000 Hz | `SAMPLE_RATE` |
| Opus frame | 20ms (320 samples) | `AUDIO_OPUS_FRAME_MS` |
| Opus bitrate | 24 kbps | `AUDIO_OPUS_BITRATE` |
| VAD pre-cache | 512ms | `vad_delay_ms` in `i2s_fe.cpp` |
| VAD mode | WebRTC | `vad_model_name = NULL` in `i2s_fe.cpp` |
| SD SPI clock | 10 MHz | `SD.begin(SD_CS_PIN, SPI, 10000000)` in `main.cpp` (down from 25 MHz for stability) |

### Server

| Setting | Value |
|---|---|
| Host | `192.168.68.190` |
| Port | `8444` |
| Endpoint | `POST /api/v1/upload` |
| Auth | OAuth2 Bearer token (device code flow) |

### Compile-Time Flags

| Flag | Effect |
|---|---|
| `-DAUDIO_FORMAT_OPUS` | Enables Opus encoder + OGG mux (current default) |
| `-DSLOW_BOOT` | Adds boot delay for serial monitor attachment |
| `-DBUILD_DEVELOPMENT` | Enables RisalDash web UI, taskman stats (dev env only) |
| `-DCONFIG_SPIRAM_MODE_OCT=y` | PSRAM Octal mode (required for 8MB PSRAM) |
| `-DCONFIG_SPIRAM_SPEED_80M=y` | PSRAM at 80MHz |
| `-DCONFIG_SPIRAM_BOOT_INIT=y` | Initialize PSRAM at boot |
| `-DCONFIG_SPIRAM_MALLOC_ALWAYSINTERNAL=16384` | Allocate small blocks from internal RAM |
| `-DCONFIG_SPIRAM_TRY_ALLOCATE_WIFI_LWIP=y` | Allow WiFi/LWIP to use PSRAM |
| `-Wl,--unresolved-symbols=ignore-all` | Allows linking with stubs for missing esp-sr symbols |

### Log Levels

ESP-IDF `esp_log.h` — runtime-adjustable per TAG via `esp_log_level_set()` in `setup()`:

- Default: `ESP_LOG_DEBUG` for all TAGs (`"*"`)
- Explicit overrides: `SD` → DEBUG, `AFE_FEED` → INFO, `WRITER` → INFO, `UPLOAD` → INFO, `TOUCH` → INFO, `CAMERA` → INFO, `PHOTO` → INFO, `WIFI` → INFO, `ASYNC_TCP` → ERROR
- TAGs: `BOOT`, `WIFI`, `OTA`, `SD`, `AFE_FEED`, `AUDIO`, `WRITER`, `UPLOAD`, `TOUCH`, `CAMERA`, `PHOTO`, `OAUTH`, `ASYNC_TCP`
- Format: `I (12345) AUDIO: message` with ANSI color on Serial

## Partition Table

| Name | Type | Offset | Size |
|---|---|---|---|
| `nvs` | data/nvs | 0x9000 | 20KB |
| `otadata` | data/ota | 0xe000 | 8KB |
| `app0` | app/ota_0 | 0x10000 | 3MB |
| `app1` | app/ota_1 | 0x310000 | 3MB |
| `model` | data/spiffs | 0x610000 | 1.9MB |

**⚠️ The `model` partition is NOT SPIFFS** — it's a raw binary packed by `pack_model.py` and memory-mapped via `esp_partition_mmap`. See [Model Partition](#model-partition) below.

## Model Partition

The `model` partition stores esp-sr models (nsnet2 + vadnet1_medium) as a packed binary.

### What's needed

- **nsnet2** — noise suppression (NS)
- **vadnet1_medium** — voice activity detection (VAD)
- WakeNet: disabled via weak stubs

### Binary format

```
uint32 model_count
For each model:
  char[32] model_name (null-padded)
  uint32 file_count
  For each file:
    char[32] file_name (null-padded)
    uint32 data_offset  (absolute from start)
    uint32 data_size
[data section]
```

### Rebuild (when models are lost after erase_flash)

**Step 1**: Pack the models into a binary blob:

```bash
cd firmware-ota
python3 -c "
import struct, os
MODEL_DIR = '.pio/libdeps/xiao_esp32s3/esp-sr/model'
STR_LEN = 32
def pack_string(s):
    b = s.encode('utf-8')[:STR_LEN]
    return b + b'\x00' * (STR_LEN - len(b))
needed = {
    'nsnet2': os.path.join(MODEL_DIR, 'nsnet_model/nsnet2'),
    'vadnet1_medium': os.path.join(MODEL_DIR, 'vadnet_model/vadnet1_medium'),
}
models = {}
for name, path in needed.items():
    files = {}
    for f in sorted(os.listdir(path)):
        fp = os.path.join(path, f)
        if os.path.isfile(fp):
            with open(fp, 'rb') as fh:
                files[f] = fh.read()
    if files: models[name] = files
file_count = sum(len(v) for v in models.values())
header_size = 4 + len(models) * (STR_LEN + 4) + file_count * (STR_LEN + 4 + 4)
data_offsets = {}
current_offset = header_size
for name in sorted(models.keys()):
    for fname in sorted(models[name].keys()):
        data_offsets[(name, fname)] = current_offset
        current_offset += len(models[name][fname])
out = struct.pack('I', len(models))
for name in sorted(models.keys()):
    out += pack_string(name)
    out += struct.pack('I', len(models[name]))
    for fname in sorted(models[name].keys()):
        out += pack_string(fname)
        out += struct.pack('I', data_offsets[(name, fname)])
        out += struct.pack('I', len(models[name][fname]))
for name in sorted(models.keys()):
    for fname in sorted(models[name].keys()):
        out += models[name][fname]
with open(os.path.join(MODEL_DIR, 'srmodels.bin'), 'wb') as f:
    f.write(out)
print(f'Packed {len(out)/1024:.0f} KB ({len(out)} bytes)')
"
```

**Step 2**: Flash the model binary to the device:

```bash
# Device must NOT have serial monitor open (port lock conflict)
esptool.py --chip esp32s3 --port /dev/ttyACM1 --baud 921600 \
  write_flash 0x610000 \
  .pio/libdeps/xiao_esp32s3/esp-sr/model/srmodels.bin
```

**Step 3**: Reset the device — it will load models via mmap on next boot.

**When models are needed**:

- After `erase_flash` (wipes entire flash including model partition)
- After `pio run -t upload` does NOT need models (only bootloader + partitions + firmware)
- If serial log shows `"esp_srmodel_init failed"` or `"Model partition empty"`

### Pitfalls

- Full `erase_flash` wipes model partition — must reflash after erase
- Upstream `pack_model.py` has a directory walk bug — use the script above
- OTA uploads don't include model partition

## Testing

### ⚠️ Critical Limitation: Tests Are Re-implementations

The test file (`test/test_all.cpp`) does **NOT** `#include` or link against the actual source files (`audio.cpp`, `upload.cpp`, etc.). Instead, it **re-implements** each function being tested from scratch. The comment in the test file says:

> "Functions under test (re-implemented from audio.cpp) — These match the source exactly. Tests verify correctness of the algorithm, not a copy — the source uses the same math."

**This means tests can pass while the real code has bugs.** If you change `audio.cpp` and don't update `test_all.cpp`, the tests still pass because they test the old re-implementation, not your changes. Treat these tests as algorithm specification verification, not regression tests.

To fix this properly: restructure tests to `#include` the actual `.cpp` files (with appropriate mocks), or use PlatformIO's `test_build_src = true` to compile source files into the test binary.

### Framework

- **Unity** (throwtheswitch/Unity@^2.5.2) — native platform, no hardware needed
- **112 tests** across 14 categories (LED state machine + fixed-point AGC added in 2026-Q3; touch baseline and photo filename helpers added with the photo-capture feature)

### Categories

| Category | Tests | Description |
|---|---|---|
| Touch baseline | 12 | EMA adaptation, outlier/quiet/rate-cap gates, trigger detection, stuck timeout, touch-end quiet stamp, rebase |
| Photo filenames | 7 | Epoch-gated naming, boot fallback, epoch parsing, path classification |
| WAV header | 13 | RIFF/WAVE magic, fmt chunk, sample rate, data chunk, sizes |
| Opus Head | 8 | Magic, version, channels, preskip, sample rate, gain, mapping, size |
| Opus Tags | 5 | Magic, vendor string, tag count, total size |
| Filename | 5 | Opus/WAV format, increment, large index, buffer size |
| Upload extension | 4 | Opus/WAV/mismatch/other extension matching |
| addKnownNetwork | 3 | New, update existing, max limit |
| PSRAM Buffering | 3 | uploadFileFromMemory mock, short-clip discard, overflow handler |
| OAuth2 state machine | 3 | Initial state, start transitions, stop sets idle |
| OAuth2 device code flow | 7 | Request success/failure, poll pending/slow_down/success/expired/denied/timeout |
| OAuth2 token management | 7 | Has valid token, clear tokens, token refresh, storage roundtrip, configure overwrites, get when not authenticated, load saved state, ensure valid token |
| OAuth2 HTTP proxy | 5 | Post injects auth header, post retries on 401, del injects auth header, put/patch when not authenticated, malformed JSON response |
| LED State Machine | 9 | Listen/record/idle transitions, blink cadence, 100ms guard, voice restart |
| Fixed-point AGC | 9 | agcInit, agcReset, agcProcessFrame (loud/quiet/passthrough/error cases) |

### Mock Layer (`test/mocks.h`)

Complete ESP32/FreeRTOS/Arduino mock for native compilation:

- FreeRTOS: queues, mutexes, tasks, notifications, delays
- Arduino: Serial, GPIO, millis/micros
- I2S: driver mocks
- esp-sr AFE: mock pipeline with configurable VAD state
- Opus: encoder that passes through frame count
- OGG: libogg mocks (ogg_stream_init, ogg_stream_packetin, ogg_stream_pageout)
- SD: file system mock with in-memory directory

### Running

```bash
pio test -e test
```

## Error Handling

### Boot Rollback

- `bootInit()` checks NVS `confirmed` flag and `boots` counter
- OTA start resets both to 0
- If `boots > MAX_BOOT (3)` and unconfirmed → device stays in current state
- `bootConfirm()` called after successful `setup()`

### Watchdog

- ESP task WDT enabled by default
- After setup: loop task and idle task removed from WDT
- AFE tasks yield via 100ms `i2s_read` timeouts

### AFE Failure

- Tasks check `afe_handle`/`afe_data` at start; if NULL, self-delete
- `afeInit()` logs and returns without crashing on any failure

### Ring Buffer Overflow

- Oldest slot dropped, `flushDropCount++`, logged as warning

### SD Failures

- Mount failure logged, SD unavailable (no retry)
- File open failure returns null/false

### Upload Failures

- Single attempt; file stays on SD on failure
- Queue full (depth 8): file skipped
- WiFi not connected: upload skipped silently

## Build Scripts

| Script | Steps |
|---|---|
| `build.sh` | pio compile → srmodels pack → native tests (112 tests) |

## Dependencies

| Library | Version | Purpose |
|---|---|---|
| `shaxzod/RisalDash` | ^0.13.0 | ESP32 web dashboard (captive portal, WiFi config, OTA UI) |
| `esp32async/ESPAsyncWebServer` | — | Async HTTP server for dashboard |
| `esp32async/AsyncTCP` | — | Async TCP for ESPAsyncWebServer |
| `bblanchon/ArduinoJson` | ^7.0.0 | JSON serialization for dashboard API |
| `sh123/esp32_opus` | ^1.0.3 | Opus encoder |
| `pschatzmann/codec-ogg` | GitHub HEAD | OGG container mux |
| `espressif/esp-sr` | Commit `4f1b5607` | Speech recognition (AFE, NSNET2) |
| `WiFiClientSecure` | — | TLS for server uploads |
| `LennartHennigs/Button2` | ^2.5.0 | Touch pad input: virtual-button mode, multi-click/long-press detection |
| `esp32-camera` | bundled with Arduino core | OV2640 driver — precompiled, linked by default, no `lib_dep` |

Linked esp-sr libs: `esp_audio_front_end`, `esp_audio_processor`, `dl_lib`, `vadnet`, `nsnet`, `c_speech_features`, `fst`, `hufzip`, `multinet`, `wakenet`

## Common Pitfalls

1. **GPIO 21 conflict**: LED and SD CS share pin 21. LED toggle code is commented out — never re-enable without resolving bus contention.
2. **SD SPI and I2S DMA share FSPI bus**: Writing to SD while I2S is actively streaming causes card errors. Solution: buffer audio in RAM first, write after recording stops.
3. **OGG granulepos**: Must be in 48kHz units (`frame_size × 48000 / 16kHz`), not sample count.
4. **Opus pre-skip**: 3840 samples (80ms at 48kHz) per RFC 7845 — affects playback sync.
5. **File index persists in RAM only**: Lost on reboot, may reuse filenames. Use `upload` command to clear old files.
6. **OTA protocol**: `platformio.ini` defaults to `esptool`. USB flash requires `esptool.py` directly with correct offsets (0x0, 0x8000, 0x10000, 0x610000).
7. **Model partition not SPIFFS**: Despite `data, spiffs` type, it's memory-mapped raw binary. Don't use SPIFFS API.
8. **esp-sr headers: framework stubs shadow libdeps**: the Arduino framework ships example-stub `espressif__esp-sr` headers (no `WAKENET_COEFF`); the real headers live per-env under `.pio/libdeps/<env>/esp-sr/`. Each env's `build_flags` must carry its OWN `-I.pio/libdeps/<env>/esp-sr/...` lines — a hardcoded base-env path silently misses in other envs (fresh dev-env checkouts failed on `WAKENET_COEFF` until the dev env got explicit flags). esp-sr is pinned to a commit SHA, not `#v2.0.0` — the upstream tag moved and a fresh clone once pulled a rewritten `library.json`.
9. **PSRAM-stacked tasks must never initiate spi_flash**: with flash caches disabled (any NVS commit, OTA/partition write), a PSRAM stack is unreadable — IDF asserts `esp_task_stack_is_sane_cache_disabled()` and crashes (seen: oauth2_poll refresh → saveTokens → NVS commit → assert → crash loop). Rule: only tasks with INTERNAL stacks may call NVS/spi_flash APIs. PSRAM-stacked today: writer (SD-card SPI only — safe, SD writes don't disable caches), uploader, uploadMonitor (token rotation is owned by oauth2_poll, never refreshed in their context). oauth2_poll uses an internal stack deliberately.
