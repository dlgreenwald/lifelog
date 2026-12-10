#include "upload.h"
#include <WiFi.h>
#include <SD.h>
#include <esp_http_client.h>
extern "C" esp_err_t esp_crt_bundle_attach(void *conf);
#include "config.h"
#include "settings.h"
#include "audio.h"
#include "writer.h"
#include "oauth2_client.h"

static const char* TAG = "UPLOAD";

// Task stacks in PSRAM: the TLS handshakes run in these tasks, yet HWM shows
// only ~2KB of each ever used — PSRAM latency is irrelevant at their cadence
// and frees 28KB of internal DRAM (writer-task precedent, src/main.cpp).
#define UPLOAD_TASK_STACK_SIZE 16384
static StackType_t *s_uploadTaskStack = NULL;
static StaticTask_t s_uploadTaskTCB;
#define UPLOAD_MON_STACK_SIZE 12288
static StackType_t *s_uploadMonStack = NULL;
static StaticTask_t s_uploadMonTCB;

static StackType_t *psramStackAlloc(size_t bytes, const char *what) {
    StackType_t *p = (StackType_t *)heap_caps_malloc(bytes, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    if (!p) ESP_LOGE(TAG, "%s PSRAM stack allocation failed", what);
    return p;
}

// Forward declaration — defined later in this file
static time_t _parse_epoch_from_filename(const char *filename);
static bool uploadPhotoFile(const char *path, time_t capturedAt);

// ── Offline session tracking ────────────────────────────────────────

// Cached offline session ID across a batch upload burst.
// 0 means no active offline session (first file of burst or after burst-end).
static uint32_t s_offlineSessionId = 0;

// Parse "session_id":N from a JSON response body (simple substring scan, no library).
static uint32_t _parse_session_id_from_json(const char *body, size_t body_len) {
    // Look for "session_id":<number>
    const char *key = "\"session_id\":";
    size_t key_len = strlen(key);
    const char *p = body;
    for (size_t i = 0; i + key_len < body_len; i++) {
        if (strncmp(p + i, key, key_len) == 0) {
            const char *val = p + i + key_len;
            // Skip whitespace
            while (*val == ' ' || *val == '\t') val++;
            // Parse unsigned integer
            char *end = nullptr;
            uint32_t id = strtoul(val, &end, 10);
            if (end != val && id != 0) {
                return id;
            }
        }
    }
    return 0;
}

// Forward declaration — defined later in this file
static bool burstEndOfflineSession(uint32_t sessionId);

// ── SD directory cache — populated once, served from PSRAM ──────────

#define SD_CACHE_MAX_ENTRIES 64

struct SdCacheEntry {
    char filename[64];
    time_t epoch;
};

// PSRAM-allocated at sdDirCacheInit (~4.6KB) — populated once, read-only
// lookups afterwards. Static RAM is too scarce for a cold-path lookup table.
static struct Cache {
    SdCacheEntry entries[SD_CACHE_MAX_ENTRIES];
    uint16_t count;
    bool valid;
    bool wasFull;  // true if cache hit 64-entry limit at any point
} *sdDirCache = NULL;

// Alphanumeric qsort comparison — rec_<epoch>_<index>.opus filenames sort chronologically
static int _cache_cmp(const void *a, const void *b) {
    return strcmp(((const SdCacheEntry *)a)->filename, ((const SdCacheEntry *)b)->filename);
}

void sdDirCacheInit() {
    if (!sdDirCache) {
        sdDirCache = (struct Cache *)heap_caps_malloc(sizeof(struct Cache),
                                                      MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
        if (!sdDirCache) {
            // PSRAM unavailable — fall back to internal so the pipeline still works
            sdDirCache = (struct Cache *)malloc(sizeof(struct Cache));
        }
        if (!sdDirCache) {
            ESP_LOGE(TAG, "sdDirCache allocation failed");
            return;
        }
    }
    memset(sdDirCache, 0, sizeof(*sdDirCache));

    File root = SD.open("/lifelog");
    if (!root) {
        ESP_LOGW(TAG, "sdDirCache: failed to open /lifelog");
        return;
    }

    uint16_t n = 0;
    while (n < SD_CACHE_MAX_ENTRIES) {
        File f = root.openNextFile();
        if (!f) break;
#ifdef AUDIO_FORMAT_OPUS_ACTIVE
        if (!String(f.name()).endsWith(".opus")) { f.close(); continue; }
#else
        if (!String(f.name()).endsWith(".wav")) { f.close(); continue; }
#endif
        const char *name = f.name();
        if (strncmp(name, "lifelog/", 8) == 0) name += 8;
        snprintf(sdDirCache->entries[n].filename, sizeof(sdDirCache->entries[n].filename),
                 "/lifelog/%s", name);
        sdDirCache->entries[n].epoch = _parse_epoch_from_filename(name);
        n++;
        f.close();
    }
    root.close();

    // Photos live in /photos/ and ride the same cache (epoch parsed from the
    // filename; boot-relative names → 0 = held on SD until the clock syncs).
    File photoRoot = SD.open("/photos");
    if (photoRoot) {
        while (n < SD_CACHE_MAX_ENTRIES) {
            File f = photoRoot.openNextFile();
            if (!f) break;
            if (!String(f.name()).endsWith(".jpg")) { f.close(); continue; }
            const char *name = f.name();
            if (strncmp(name, "photos/", 7) == 0) name += 7;
            snprintf(sdDirCache->entries[n].filename, sizeof(sdDirCache->entries[n].filename),
                     "/photos/%s", name);
            sdDirCache->entries[n].epoch = photoEpochFromFilename(name);
            n++;
            f.close();
        }
        photoRoot.close();
    }

    // Sort alphanumerically — stable, fast, zero allocation. Also puts
    // /lifelog before /photos, matching the audio-first monitor walk.
    if (n > 1) {
        qsort(sdDirCache->entries, n, sizeof(SdCacheEntry), _cache_cmp);
    }
    sdDirCache->count = n;
    sdDirCache->valid = true;
    // Preserve wasFull across rebuilds: only true if we hit the entry limit,
    // meaning there are likely more files on SD we haven't picked up yet.
    // Once we scan and find fewer than 64 entries, wasFull stays false
    // and the cache will correctly drain to 0 without another rebuild.
    if (n == SD_CACHE_MAX_ENTRIES) {
        sdDirCache->wasFull = true;
    }

    ESP_LOGI(TAG, "sdDirCache: scanned %u entries from /lifelog + /photos%s", n,
             sdDirCache->wasFull ? " (more files on SD)" : "");
}

const char *sdDirCacheGetEntry(uint16_t i, time_t *outEpoch) {
    if (!sdDirCache->valid || i >= sdDirCache->count) return nullptr;
    if (outEpoch) *outEpoch = sdDirCache->entries[i].epoch;
    return sdDirCache->entries[i].filename;
}

uint16_t sdDirCacheGetCount() {
    return sdDirCache->valid ? sdDirCache->count : 0;
}

void sdDirCacheRemove(const char *filename) {
    if (!sdDirCache->valid || sdDirCache->count == 0) return;
    for (uint16_t i = 0; i < sdDirCache->count; i++) {
        if (strcmp(sdDirCache->entries[i].filename, filename) == 0) {
            // Shift remaining entries down
            for (uint16_t j = i; j < sdDirCache->count - 1; j++) {
                sdDirCache->entries[j] = sdDirCache->entries[j + 1];
            }
            sdDirCache->count--;
            ESP_LOGD(TAG, "sdDirCache: removed %s (%u remaining)", filename, sdDirCache->count);

            // If cache drained after being full, rebuild to pick up overflow files
            if (sdDirCache->count == 0 && sdDirCache->wasFull) {
                ESP_LOGI(TAG, "sdDirCache: drained after overflow, rebuilding in 5s");
                vTaskDelay(pdMS_TO_TICKS(5000));
                sdDirCache->wasFull = false;
                sdDirCacheInit();
                vTaskDelay(pdMS_TO_TICKS(5000));
            }
            return;
        }
    }
}

void sdDirCacheInvalidate() {
    sdDirCache->valid = false;
    sdDirCache->count = 0;
}

bool sdDirCacheAdd(const char *fullPath, time_t epoch) {
    if (!sdDirCache->valid) return false;
    if (sdDirCache->count >= SD_CACHE_MAX_ENTRIES) {
        sdDirCache->wasFull = true;  // mark for rebuild when cache drains
        return false;
    }
    snprintf(sdDirCache->entries[sdDirCache->count].filename,
             sizeof(sdDirCache->entries[0].filename), "%s", fullPath);
    sdDirCache->entries[sdDirCache->count].epoch = epoch;
    sdDirCache->count++;
    return true;
}

bool uploadFile(const char* filename, uint32_t uttId, uint32_t chunkIdx, bool isFinal,
                time_t recordedAt, uint32_t startMs, uint32_t endMs) {
    if (WiFi.status() != WL_CONNECTED) {
        ESP_LOGW(TAG, "No WiFi connection");
        return false;
    }

    // Quick size check — single lock
    sdTake();
    File probe = SD.open(filename, FILE_READ);
    if (!probe) { sdGive(); ESP_LOGE(TAG, "Failed to open %s", filename); return false; }
    uint32_t fileSize = probe.size();
    probe.close();
    sdGive();

    uint32_t uploadStart = millis();
    ESP_LOGD(TAG, "Upload start: %s %luKB", filename, (unsigned long)(fileSize / 1024));

    // Tier 1: If file fits in PSRAM, read entire file with one lock, delegate
    size_t freePsram = heap_caps_get_free_size(MALLOC_CAP_SPIRAM);
    if (fileSize <= freePsram / 2) {
        sdTake();
        uint8_t *buf = (uint8_t *)ps_malloc(fileSize);
        if (buf) {
            File file = SD.open(filename, FILE_READ);
            if (file) {
                file.read(buf, fileSize);
                file.close();
                sdGive();
                bool ok = uploadFileFromMemory(buf, fileSize, filename, uttId, chunkIdx, isFinal, recordedAt, startMs, endMs);

                if (ok) {
                    SD.remove(filename);
                    sdDirCacheRemove(filename);
                }

                free(buf);
                return ok;
            }
        }
        sdGive();
        ESP_LOGD(TAG, "PSRAM alloc failed, falling back to SD streaming");
    }

    // Tier 2: Stream from SD in 64KB chunks, one lock per chunk
    if (!oauth2Client().hasValidToken()) {
        ESP_LOGW(TAG, "No valid OAuth token, skipping upload");
        return false;
    }

    // Build multipart metadata prefix — offline endpoint only needs file + recorded_at + session_id
    String boundary = "----LifeLogBoundary" + String(millis());
    String prefix = "";
    // session_id: omit on first file of burst (s_offlineSessionId==0)
    if (s_offlineSessionId != 0) {
        prefix += "--" + boundary + "\r\n";
        prefix += "Content-Disposition: form-data; name=\"session_id\"\r\n\r\n";
        prefix += String(s_offlineSessionId) + "\r\n";
    }
    if (recordedAt > 0) {
        char recordedAtStr[32];
        snprintf(recordedAtStr, sizeof(recordedAtStr), "%ld", (long)recordedAt);
        prefix += "--" + boundary + "\r\n";
        prefix += "Content-Disposition: form-data; name=\"recorded_at\"\r\n\r\n";
        prefix += recordedAtStr;
        prefix += "\r\n";
        // Explicit voice window (#223): recorded_at is the voice-START epoch;
        // voice end = recorded_at + (end_ms − start_ms). Unambiguous chunk
        // placement — the job-audio assembler places audio by content start.
        if (endMs > startMs) {
            char voiceStartStr[32];
            char voiceEndStr[32];
            snprintf(voiceStartStr, sizeof(voiceStartStr), "%ld", (long)recordedAt);
            snprintf(voiceEndStr, sizeof(voiceEndStr), "%ld",
                     (long)(recordedAt + (endMs - startMs) / 1000));
            prefix += "--" + boundary + "\r\n";
            prefix += "Content-Disposition: form-data; name=\"voice_start\"\r\n\r\n";
            prefix += voiceStartStr;
            prefix += "\r\n";
            prefix += "--" + boundary + "\r\n";
            prefix += "Content-Disposition: form-data; name=\"voice_end\"\r\n\r\n";
            prefix += voiceEndStr;
            prefix += "\r\n";
        }
    }

    // File part header
    String fileHeader = "--" + boundary + "\r\n";
    fileHeader += "Content-Disposition: form-data; name=\"file\"; filename=\"" + String(filename) + "\"\r\n";
    fileHeader += "Content-Type: application/octet-stream\r\n\r\n";
    String suffix = "\r\n--" + boundary + "--\r\n";
    uint32_t contentLength = prefix.length() + fileHeader.length() + fileSize + suffix.length();

    // Build URL — use /api/v1/upload for live recordings (instant transcription + session grouping)
    char url[256];
    bool useTls = false;
    if (strncmp(deviceSettings.serverHost, "https://", 8) == 0) {
        useTls = true;
        snprintf(url, sizeof(url), "%s:%u/api/v1/upload",
                 deviceSettings.serverHost, deviceSettings.serverPort);
    } else if (strncmp(deviceSettings.serverHost, "http://", 7) == 0) {
        snprintf(url, sizeof(url), "%s:%u/api/v1/upload",
                 deviceSettings.serverHost, deviceSettings.serverPort);
    } else {
        // Plain IP or hostname — default to http
        snprintf(url, sizeof(url), "http://%s:%u/api/v1/upload",
                 deviceSettings.serverHost, deviceSettings.serverPort);
    }

    esp_http_client_config_t config = {};
    config.url = url;
    config.method = HTTP_METHOD_POST;
    config.timeout_ms = 30000;
    config.buffer_size = 4096;
    config.buffer_size_tx = 4096;
    if (useTls) {
        config.skip_cert_common_name_check = true;
    }

    esp_http_client_handle_t client = esp_http_client_init(&config);
    if (!client) {
        ESP_LOGE(TAG, "Failed to init HTTP client");
        return false;
    }

    // Set Content-Type
    char contentType[128];
    snprintf(contentType, sizeof(contentType), "multipart/form-data; boundary=%s", boundary.c_str());
    esp_http_client_set_header(client, "Content-Type", contentType);

    // Attach to OAuth proxy (handles Bearer injection + 401 retry)
    oauth2Client().setTransport(client);

    // Allocate 64KB chunk buffer
    uint8_t *chunkBuf = (uint8_t *)ps_malloc(64 * 1024);
    if (!chunkBuf) chunkBuf = (uint8_t *)malloc(64 * 1024);
    if (!chunkBuf) {
        ESP_LOGE(TAG, "Failed to alloc upload buffer");
        esp_http_client_cleanup(client);
        return false;
    }

    // Open connection — proxy injects Bearer header
    int retryLimit = 2;
    int httpStatus = 0;

    for (int attempt = 0; attempt < retryLimit; attempt++) {
        oauth2Client().open(contentLength);

        // Write metadata prefix
        oauth2Client().write(prefix.c_str(), prefix.length());

        // Write file part header
        oauth2Client().write(fileHeader.c_str(), fileHeader.length());

        // Stream file from SD in 64KB chunks — one lock per chunk
        sdTake();
        File file = SD.open(filename, FILE_READ);
        sdGive();
        if (!file) {
            ESP_LOGE(TAG, "Failed to open %s for reading", filename);
            free(chunkBuf);
            oauth2Client().close();
            esp_http_client_cleanup(client);
            return false;
        }

        uint32_t totalSent = 0;
        while (totalSent < fileSize) {
            sdTake();
            int n = file.read(chunkBuf, 64 * 1024);
            sdGive();
            if (n <= 0) break;
            oauth2Client().write(chunkBuf, n);
            totalSent += n;
            vTaskDelay(pdMS_TO_TICKS(1));
        }
        sdTake();
        file.close();
        sdGive();

        // Write suffix
        oauth2Client().write(suffix.c_str(), suffix.length());

        // Fetch response
        oauth2Client().fetch_headers();
        httpStatus = oauth2Client().get_status_code();

        if (httpStatus == -401) {
            // Token was refreshed, retry
            ESP_LOGD(TAG, "Auth failed, retrying with new token");
            continue;
        }
        // Parse session_id from response body before closing the connection
        if (httpStatus == 200) {
            char respBuf[256];
            int respLen = 0;
            int n;
            while (respLen < (int)sizeof(respBuf) - 1) {
                n = oauth2Client().read(respBuf + respLen, sizeof(respBuf) - 1 - respLen);
                if (n <= 0) break;
                respLen += n;
            }
            if (respLen > 0) {
                respBuf[respLen] = '\0';
                uint32_t newSid = _parse_session_id_from_json(respBuf, respLen);
                if (newSid != 0 && newSid != s_offlineSessionId) {
                    ESP_LOGI(TAG, "Offline session: %lu -> %lu",
                             (unsigned long)s_offlineSessionId, (unsigned long)newSid);
                    s_offlineSessionId = newSid;
                }
            }
        }
        break;  // Got final status
    }

    free(chunkBuf);
    oauth2Client().close();
    esp_http_client_cleanup(client);

    uint32_t elapsed = millis() - uploadStart;
    if (httpStatus == 200) {
        uint32_t rate = (elapsed > 0) ? (fileSize * 1000) / elapsed : 0;
        ESP_LOGI(TAG, "Upload done: %s %lums %luB/s q=%lu voice=%lu-%lums",
                   filename, (unsigned long)elapsed, (unsigned long)rate,
                   (unsigned long)getUploadQueueDepth(),
                   (unsigned long)startMs, (unsigned long)endMs);

        // Delete file from SD and cache on successful upload
        sdTake();
        SD.remove(filename);
        sdGive();
        sdDirCacheRemove(filename);

        return true;
    } else {
        ESP_LOGE(TAG, "Upload failed: %s %lums q=%lu status=%d", filename,
                   (unsigned long)elapsed, (unsigned long)getUploadQueueDepth(), httpStatus);
        return false;
    }
}

void uploadAllRecordings() {
    sdTake();
    File root = SD.open("/lifelog");
    sdGive();
    if (!root) { ESP_LOGE(TAG, "Failed to open /lifelog"); return; }

    char paths[64][64];
    int count = 0;
    while (count < 64) {
        sdTake();
        File f = root.openNextFile();
        sdGive();
        if (!f) break;
#ifdef AUDIO_FORMAT_OPUS_ACTIVE
        if (String(f.name()).endsWith(".opus")) {
#else
        if (String(f.name()).endsWith(".wav")) {
#endif
            // Strip "lifelog/" prefix if present (ESP32 SD returns full relative paths)
            const char *fname = f.name();
            if (strncmp(fname, "lifelog/", 8) == 0) fname += 8;
            snprintf(paths[count], sizeof(paths[count]), "/lifelog/%s", fname);
            count++;
        }
    }
    sdTake();
    root.close();
    sdGive();

    uint32_t orphanId = 0x80000000;
    int uploaded = 0;
    for (int i = 0; i < count; i++) {
        // uploadFile deletes the file and cache entry internally on success.
        if (uploadFile(paths[i], orphanId++, 0, true, 0, 0, 0)) {
            uploaded++;
        }
    }
    ESP_LOGI(TAG, "Done: %d files uploaded", uploaded);

    // Signal end of offline upload burst
    if (s_offlineSessionId != 0) {
        burstEndOfflineSession(s_offlineSessionId);
        s_offlineSessionId = 0;
    }
}
// Parse epoch from filename like "rec_1726926612_042.opus" → returns 1726926612, or 0 if invalid
static time_t _parse_epoch_from_filename(const char *filename) {
    // Strip path prefix
    const char *base = strrchr(filename, '/');
    base = base ? base + 1 : filename;
    // Expected format: rec_<epoch>_<index>.opus
    if (strncmp(base, "rec_", 4) != 0) return 0;
    char *end = nullptr;
    time_t epoch = strtoll(base + 4, &end, 10);
    if (end == base + 4 || epoch <= 0) return 0;
    return epoch;
}

static TaskHandle_t uploadMonitorTaskHandle = NULL;

// ── Upload monitor: logs WiFi + cache status, uploads files when WiFi up ──

static void uploadMonitorTask(void *pvParameters) {
    const TickType_t interval = pdMS_TO_TICKS(30000);  // 30 seconds
    uint32_t orphanId = 0x80000000;

    while (true) {
        vTaskDelay(interval);

        bool wifi = WiFi.status() == WL_CONNECTED;
        uint16_t cached = sdDirCacheGetCount();

        ESP_LOGI(TAG, "uploadMonitor: WiFi=%s cache=%u", wifi ? "up" : "DOWN", cached);

        if (!wifi || cached == 0) continue;

        // Upload cached files in two passes: audio first, then photos —
        // recovery of the core product is never queued behind a photo, and a
        // repeatedly failing photo can't starve audio retries. Each pass
        // always processes index 0 of its class since remove() shifts the array.
        bool failed = false;

        // Pass 1 — audio (/lifelog)
        while (!failed && sdDirCacheGetCount() > 0 && WiFi.status() == WL_CONNECTED) {
            time_t epoch = 0;
            char pathCopy[64];
            const char *path = nullptr;
            uint16_t n = sdDirCacheGetCount();
            for (uint16_t i = 0; i < n; i++) {
                const char *p = sdDirCacheGetEntry(i, &epoch);
                if (p && !isPhotoPath(p)) {
                    path = p;
                    // Stable copy: uploadFile's internal success-cleanup
                    // removes the cache entry, shifting the array — the
                    // entry pointer must not be used after the call.
                    snprintf(pathCopy, sizeof(pathCopy), "%s", p);
                    break;
                }
            }
            if (!path) break;  // no audio entries left → photos pass

            ESP_LOGI(TAG, "uploadMonitor: attempting %s", pathCopy);

            // uploadFile deletes the file and removes the cache entry
            // internally on success. The monitor must NOT repeat that: a
            // second sdDirCacheRemove(path) after the shift would name the
            // NEXT entry and delete its file unuploaded (data loss).
            if (uploadFile(pathCopy, orphanId++, 0, true, epoch, 0, 0)) {
                ESP_LOGI(TAG, "uploadMonitor: uploaded and deleted %s", pathCopy);
                vTaskDelay(pdMS_TO_TICKS(500));  // brief delay between files
            } else {
                ESP_LOGW(TAG, "uploadMonitor: upload failed, stopping");
                failed = true;
            }
        }

        // Pass 2 — photos (/photos). Unsynced-clock photos (epoch 0 from
        // photo_boot* names) stay on SD: the server derives the recording
        // association from the capture timestamp, so they are never uploaded
        // with a guessed time. They are skipped here and picked up once a
        // cache rebuild re-registers them with a real epoch.
        while (!failed && sdDirCacheGetCount() > 0 && WiFi.status() == WL_CONNECTED) {
            time_t capEpoch = 0;
            const char *path = nullptr;
            uint16_t n = sdDirCacheGetCount();
            for (uint16_t i = 0; i < n; i++) {
                const char *p = sdDirCacheGetEntry(i, &capEpoch);
                if (p && isPhotoPath(p) && capEpoch > PHOTO_EPOCH_FLOOR) { path = p; break; }
            }
            if (!path) break;  // no uploadable photo entries left

            ESP_LOGI(TAG, "uploadMonitor: attempting photo %s", path);

            if (uploadPhotoFile(path, capEpoch)) {
                sdTake();
                SD.remove(path);
                sdGive();
                // Log BEFORE sdDirCacheRemove(): `path` points into the cache
                // array and remove() shifts entries over it.
                ESP_LOGI(TAG, "uploadMonitor: photo uploaded and deleted %s", path);
                sdDirCacheRemove(path);
                vTaskDelay(pdMS_TO_TICKS(500));  // brief delay between files
            } else {
                ESP_LOGW(TAG, "uploadMonitor: photo upload failed, stopping");
                failed = true;
            }
        }

        // If we drained all files (cache now empty), signal burst-end to close the session
        if (sdDirCacheGetCount() == 0 && s_offlineSessionId != 0) {
            ESP_LOGI(TAG, "uploadMonitor: burst complete, calling burst-end session=%lu",
                     (unsigned long)s_offlineSessionId);
            burstEndOfflineSession(s_offlineSessionId);
            s_offlineSessionId = 0;  // clear until next batch
        }
    }
}

void startUploadMonitorTask() {
    if (!s_uploadMonStack) {
        s_uploadMonStack = psramStackAlloc(UPLOAD_MON_STACK_SIZE, "uploadMon");
    }
    TaskHandle_t h = NULL;
    if (s_uploadMonStack) {
        h = xTaskCreateStaticPinnedToCore(uploadMonitorTask, "uploadMon", UPLOAD_MON_STACK_SIZE,
                                          NULL, 1, s_uploadMonStack, &s_uploadMonTCB, 1);
    }
    if (h) {
        uploadMonitorTaskHandle = h;
        ESP_LOGI(TAG, "Upload monitor task started (every 30s, core 1, PSRAM stack %d)",
                 UPLOAD_MON_STACK_SIZE);
    } else {
        ESP_LOGE(TAG, "Upload monitor task failed to start");
    }
}

// ── Burst-end helper: signal end of offline upload burst ────────────

static bool burstEndOfflineSession(uint32_t sessionId) {
    if (WiFi.status() != WL_CONNECTED) {
        ESP_LOGW(TAG, "burst-end: no WiFi");
        return false;
    }
    if (!oauth2Client().hasValidToken()) {
        ESP_LOGW(TAG, "burst-end: no valid OAuth token");
        return false;
    }

    // Build URL
    char url[256];
    bool useTls = false;
    if (strncmp(deviceSettings.serverHost, "https://", 8) == 0) {
        useTls = true;
        snprintf(url, sizeof(url), "%s:%u/api/v1/upload/offline/burst-end",
                 deviceSettings.serverHost, deviceSettings.serverPort);
    } else if (strncmp(deviceSettings.serverHost, "http://", 7) == 0) {
        snprintf(url, sizeof(url), "%s:%u/api/v1/upload/offline/burst-end",
                 deviceSettings.serverHost, deviceSettings.serverPort);
    } else {
        snprintf(url, sizeof(url), "http://%s:%u/api/v1/upload/offline/burst-end",
                 deviceSettings.serverHost, deviceSettings.serverPort);
    }

    // Build form data: session_id
    String body = "session_id=" + String(sessionId);

    esp_http_client_config_t config = {};
    config.url = url;
    config.method = HTTP_METHOD_POST;
    config.timeout_ms = 15000;
    if (useTls) {
        config.skip_cert_common_name_check = true;
    }

    esp_http_client_handle_t client = esp_http_client_init(&config);
    if (!client) {
        ESP_LOGE(TAG, "burst-end: failed to init HTTP client");
        return false;
    }

    esp_http_client_set_header(client, "Content-Type", "application/x-www-form-urlencoded");
    oauth2Client().setTransport(client);

    int httpStatus = 0;
    bool ok = false;

    for (int attempt = 0; attempt < 2; attempt++) {
        oauth2Client().open(body.length());
        oauth2Client().write(body.c_str(), body.length());
        oauth2Client().fetch_headers();
        httpStatus = oauth2Client().get_status_code();

        if (httpStatus == -401) {
            ESP_LOGD(TAG, "burst-end: auth failed, retrying");
            continue;
        }
        ok = (httpStatus == 200);
        break;
    }

    oauth2Client().close();
    esp_http_client_cleanup(client);

    if (ok) {
        ESP_LOGI(TAG, "burst-end: session %lu ended OK", (unsigned long)sessionId);
    } else {
        ESP_LOGW(TAG, "burst-end: session %lu failed status=%d",
                  (unsigned long)sessionId, httpStatus);
    }
    return ok;
}

bool uploadFileFromMemory(const uint8_t *data, uint32_t size,
                          const char* filename, uint32_t uttId,
                          uint32_t chunkIdx, bool isFinal, time_t recordedAt,
                          uint32_t startMs, uint32_t endMs) {
    if (WiFi.status() != WL_CONNECTED) {
        ESP_LOGW(TAG, "No WiFi connection");
        return false;
    }

    uint32_t uploadStart = millis();
    ESP_LOGD(TAG, "Upload from memory: %s %luKB", filename, (unsigned long)(size / 1024));

    // Check auth — OAuth token required
    if (!oauth2Client().hasValidToken()) {
        ESP_LOGW(TAG, "No valid OAuth token, skipping upload");
        return false;
    }

    // Build multipart metadata prefix — use /upload for live endpoint
    String boundary = "----LifeLogBoundary" + String(millis());
    String prefix = "";
    // utterance_id
    prefix += "--" + boundary + "\r\n";
    prefix += "Content-Disposition: form-data; name=\"utterance_id\"\r\n\r\n";
    prefix += String(uttId) + "\r\n";
    // chunk_index
    prefix += "--" + boundary + "\r\n";
    prefix += "Content-Disposition: form-data; name=\"chunk_index\"\r\n\r\n";
    prefix += String(chunkIdx) + "\r\n";
    // is_final
    prefix += "--" + boundary + "\r\n";
    prefix += "Content-Disposition: form-data; name=\"is_final\"\r\n\r\n";
    prefix += isFinal ? "true" : "false";
    prefix += "\r\n";
    if (recordedAt > 0) {
        char recordedAtStr[32];
        snprintf(recordedAtStr, sizeof(recordedAtStr), "%ld", (long)recordedAt);
        prefix += "--" + boundary + "\r\n";
        prefix += "Content-Disposition: form-data; name=\"recorded_at\"\r\n\r\n";
        prefix += recordedAtStr;
        prefix += "\r\n";
        // Explicit voice window (#223) — same rule as the burst path above.
        if (endMs > startMs) {
            char voiceStartStr[32];
            char voiceEndStr[32];
            snprintf(voiceStartStr, sizeof(voiceStartStr), "%ld", (long)recordedAt);
            snprintf(voiceEndStr, sizeof(voiceEndStr), "%ld",
                     (long)(recordedAt + (endMs - startMs) / 1000));
            prefix += "--" + boundary + "\r\n";
            prefix += "Content-Disposition: form-data; name=\"voice_start\"\r\n\r\n";
            prefix += voiceStartStr;
            prefix += "\r\n";
            prefix += "--" + boundary + "\r\n";
            prefix += "Content-Disposition: form-data; name=\"voice_end\"\r\n\r\n";
            prefix += voiceEndStr;
            prefix += "\r\n";
        }
    }

    // File part header (file field must be last before suffix per HTTP spec)
    String fileHeader = "--" + boundary + "\r\n";
    fileHeader += "Content-Disposition: form-data; name=\"file\"; filename=\"" + String(filename) + "\"\r\n";
    fileHeader += "Content-Type: application/octet-stream\r\n\r\n";

    String suffix = "\r\n--" + boundary + "--\r\n";
    uint32_t contentLength = prefix.length() + fileHeader.length() + size + suffix.length();

    // Build URL — use /api/v1/upload for live recordings
    char url[256];
    bool useTls = false;
    if (strncmp(deviceSettings.serverHost, "https://", 8) == 0) {
        useTls = true;
        snprintf(url, sizeof(url), "%s:%u/api/v1/upload",
                 deviceSettings.serverHost, deviceSettings.serverPort);
    } else if (strncmp(deviceSettings.serverHost, "http://", 7) == 0) {
        snprintf(url, sizeof(url), "%s:%u/api/v1/upload",
                 deviceSettings.serverHost, deviceSettings.serverPort);
    } else {
        snprintf(url, sizeof(url), "http://%s:%u/api/v1/upload",
                 deviceSettings.serverHost, deviceSettings.serverPort);
    }

    esp_http_client_config_t config = {};
    config.url = url;
    config.method = HTTP_METHOD_POST;
    config.timeout_ms = 30000;
    config.buffer_size = 4096;
    config.buffer_size_tx = 4096;
    if (useTls) {
        config.skip_cert_common_name_check = true;
    }

    esp_http_client_handle_t client = esp_http_client_init(&config);
    if (!client) {
        ESP_LOGE(TAG, "Failed to init HTTP client");
        return false;
    }

    // Set Content-Type
    char contentType[128];
    snprintf(contentType, sizeof(contentType), "multipart/form-data; boundary=%s", boundary.c_str());
    esp_http_client_set_header(client, "Content-Type", contentType);

    // Attach to OAuth proxy (handles Bearer injection + 401 retry)
    oauth2Client().setTransport(client);

    // Open connection — proxy injects Bearer header
    int retryLimit = 2;
    int httpStatus = 0;

    for (int attempt = 0; attempt < retryLimit; attempt++) {
        oauth2Client().open(contentLength);

        // Write metadata prefix
        oauth2Client().write(prefix.c_str(), prefix.length());

        // Write file part header
        oauth2Client().write(fileHeader.c_str(), fileHeader.length());

        // Stream data from memory (no SD, no sdMutex)
        uint32_t totalSent = 0;
        while (totalSent < size) {
            uint32_t chunk = size - totalSent;
            if (chunk > 4096) chunk = 4096;
            oauth2Client().write(data + totalSent, chunk);
            totalSent += chunk;
            vTaskDelay(pdMS_TO_TICKS(1));
        }

        // Write suffix
        oauth2Client().write(suffix.c_str(), suffix.length());

        // Fetch response
        oauth2Client().fetch_headers();
        httpStatus = oauth2Client().get_status_code();

        if (httpStatus == -401) {
            // Token was refreshed, retry
            ESP_LOGD(TAG, "Auth failed, retrying with new token");
            continue;
        }
        break;  // Got final status
    }

    oauth2Client().close();
    esp_http_client_cleanup(client);

    uint32_t elapsed = millis() - uploadStart;
    if (httpStatus == 200) {
        uint32_t rate = (elapsed > 0) ? (size * 1000) / elapsed : 0;
        ESP_LOGI(TAG, "Upload done: %s %lums %luB/s q=%lu voice=%lu-%lums",
                   filename, (unsigned long)elapsed, (unsigned long)rate,
                   (unsigned long)getUploadQueueDepth(),
                   (unsigned long)startMs, (unsigned long)endMs);
        return true;
    } else {
        ESP_LOGE(TAG, "Upload failed: %s %lums q=%lu status=%d", filename,
                   (unsigned long)elapsed, (unsigned long)getUploadQueueDepth(), httpStatus);
        return false;
    }
}

// ── Photo upload ────────────────────────────────────────────────────

// Upload captured photo bytes to POST /api/v1/photos. Multipart fields:
// captured_at (epoch seconds, required by the server) + file (JPEG bytes —
// the server validates by magic bytes and ignores declared types/filenames).
// Server-side sha256 dedup makes retries idempotent: 200 means accepted,
// whether fresh ({"status":"ok"}) or duplicate ({"duplicate":true}).
bool uploadPhotoFromMemory(const uint8_t *data, uint32_t size,
                           const char* filename, time_t capturedAt) {
    if (WiFi.status() != WL_CONNECTED) {
        ESP_LOGW(TAG, "No WiFi connection");
        return false;
    }

    if (!oauth2Client().hasValidToken()) {
        ESP_LOGW(TAG, "No valid OAuth token, skipping photo upload");
        return false;
    }

    uint32_t uploadStart = millis();

    String boundary = "----LifeLogBoundary" + String(millis());
    String prefix = "--" + boundary + "\r\n";
    prefix += "Content-Disposition: form-data; name=\"captured_at\"\r\n\r\n";
    char capturedAtStr[32];
    snprintf(capturedAtStr, sizeof(capturedAtStr), "%ld", (long)capturedAt);
    prefix += capturedAtStr;
    prefix += "\r\n";

    String fileHeader = "--" + boundary + "\r\n";
    fileHeader += "Content-Disposition: form-data; name=\"file\"; filename=\"" + String(filename) + "\"\r\n";
    fileHeader += "Content-Type: image/jpeg\r\n\r\n";

    String suffix = "\r\n--" + boundary + "--\r\n";
    uint32_t contentLength = prefix.length() + fileHeader.length() + size + suffix.length();

    // Build URL — /api/v1/photos
    char url[256];
    bool useTls = false;
    if (strncmp(deviceSettings.serverHost, "https://", 8) == 0) {
        useTls = true;
        snprintf(url, sizeof(url), "%s:%u/api/v1/photos",
                 deviceSettings.serverHost, deviceSettings.serverPort);
    } else if (strncmp(deviceSettings.serverHost, "http://", 7) == 0) {
        snprintf(url, sizeof(url), "%s:%u/api/v1/photos",
                 deviceSettings.serverHost, deviceSettings.serverPort);
    } else {
        snprintf(url, sizeof(url), "http://%s:%u/api/v1/photos",
                 deviceSettings.serverHost, deviceSettings.serverPort);
    }

    esp_http_client_config_t config = {};
    config.url = url;
    config.method = HTTP_METHOD_POST;
    config.timeout_ms = 30000;
    config.buffer_size = 4096;
    config.buffer_size_tx = 4096;
    if (useTls) {
        config.skip_cert_common_name_check = true;
    }

    esp_http_client_handle_t client = esp_http_client_init(&config);
    if (!client) {
        ESP_LOGE(TAG, "Failed to init HTTP client for photo upload");
        return false;
    }

    char contentType[128];
    snprintf(contentType, sizeof(contentType), "multipart/form-data; boundary=%s", boundary.c_str());
    esp_http_client_set_header(client, "Content-Type", contentType);

    // Attach to OAuth proxy (handles Bearer injection + 401 retry)
    oauth2Client().setTransport(client);

    int retryLimit = 2;
    int httpStatus = 0;

    for (int attempt = 0; attempt < retryLimit; attempt++) {
        oauth2Client().open(contentLength);
        oauth2Client().write(prefix.c_str(), prefix.length());
        oauth2Client().write(fileHeader.c_str(), fileHeader.length());

        uint32_t totalSent = 0;
        while (totalSent < size) {
            uint32_t chunk = size - totalSent;
            if (chunk > 4096) chunk = 4096;
            oauth2Client().write(data + totalSent, chunk);
            totalSent += chunk;
            vTaskDelay(pdMS_TO_TICKS(1));
        }

        oauth2Client().write(suffix.c_str(), suffix.length());

        oauth2Client().fetch_headers();
        httpStatus = oauth2Client().get_status_code();

        if (httpStatus == -401) {
            ESP_LOGD(TAG, "Auth failed, retrying photo with new token");
            continue;
        }
        break;
    }

    oauth2Client().close();
    esp_http_client_cleanup(client);

    uint32_t elapsed = millis() - uploadStart;
    if (httpStatus == 200) {
        ESP_LOGI(TAG, "Photo upload done: %s %lums (%lub, captured_at=%ld)",
                 filename, (unsigned long)elapsed, (unsigned long)size, (long)capturedAt);
        return true;
    }
    ESP_LOGE(TAG, "Photo upload failed: %s %lums status=%d", filename,
             (unsigned long)elapsed, httpStatus);
    return false;
}

// SD-tier photo upload: read the JPEG into PSRAM under a short lock, then
// POST. Returns true when the server accepted the photo (fresh or
// duplicate); the monitor then deletes the local file. Log-only failures.
static bool uploadPhotoFile(const char *path, time_t capturedAt) {
    if (capturedAt <= PHOTO_EPOCH_FLOOR) {
        ESP_LOGW(TAG, "photo %s has no valid capture time (unsynced clock) — not uploading", path);
        return false;
    }

    sdTake();
    File f = SD.open(path, FILE_READ);
    if (!f) {
        sdGive();
        ESP_LOGE(TAG, "photo open failed: %s", path);
        return false;
    }
    size_t size = f.size();
    uint8_t *buf = size ? (uint8_t *)ps_malloc(size) : nullptr;
    bool readOk = false;
    if (buf) {
        readOk = (f.read(buf, size) == (int)size);
    }
    f.close();
    sdGive();

    if (!buf) {
        ESP_LOGE(TAG, "photo ps_malloc(%u) failed", (unsigned)size);
        return false;
    }
    if (!readOk) {
        free(buf);
        ESP_LOGE(TAG, "photo short read: %s", path);
        return false;
    }

    bool ok = uploadPhotoFromMemory(buf, size, path, capturedAt);
    free(buf);
    return ok;
}

// ── Async upload task — receives UploadRequests from writer, uploads, frees buffer ─

// uploadQueue is owned by upload.cpp — writer.cpp calls setUploadQueueHandle() to register it.
// This avoids cross-TU extern linkage issues on ESP32.
static QueueHandle_t s_uploadQueue = NULL;

void setUploadQueueHandle(QueueHandle_t q) {
    s_uploadQueue = q;
}

QueueHandle_t getUploadQueueHandle() {
    return s_uploadQueue;
}

// Forward declaration — SD fallback writes using the same mem_buf position as the original job
extern void write_file_to_sd_from_buf(uint8_t *mem_buf, uint32_t mem_buf_pos,
                                       time_t utterance_epoch, uint32_t segment);

static void uploadTask(void *pvParameters) {
    // Wait for writerInit() to call setUploadQueueHandle() (it runs after scheduler starts).
    // writerInit() is called from audioInit() in main setup, so this is typically <1s.
    uint32_t wait_ticks = 0;
    while (s_uploadQueue == NULL) {
        vTaskDelay(pdMS_TO_TICKS(100));
        wait_ticks++;
        if (wait_ticks % 50 == 0) {  // every ~5s
            ESP_LOGW(TAG, "uploadTask: waiting for uploadQueue (writerInit not yet called)...");
        }
    }
    ESP_LOGI(TAG, "uploadTask: queue ready (waited %lu ticks)", (unsigned long)wait_ticks);

    UploadRequest job;
    uint32_t peak = 0;

    for (;;) {
        if (xQueueReceive(s_uploadQueue, &job, portMAX_DELAY) != pdTRUE) continue;

        // Track high-water mark
        uint32_t qlen = uxQueueMessagesWaiting(s_uploadQueue);
        if (qlen > peak) {
            peak = qlen;
            ESP_LOGI(TAG, "uploadTask: queue high-water mark: %lu", (unsigned long)peak);
        }

        // Generate filename from epoch + segment
        char filename[64];
        generateFilenameUtc(filename, sizeof(filename), job.recorded_at, job.chunkIndex, true);

        bool ok = false;
        if (job.mem_ptr && job.mem_size > 0) {
            // In-memory upload — upload task owns the buffer
            ok = uploadFileFromMemory(job.mem_ptr, job.mem_size,
                                      filename, job.utteranceId,
                                      job.chunkIndex, job.isFinal,
                                      job.recorded_at, job.start_ms, job.end_ms);
            if (!ok) {
                // Upload failed — fall back to SD write
                ESP_LOGW(TAG, "uploadTask: upload failed, writing to SD");
                write_file_to_sd_from_buf(job.mem_ptr, job.mem_size,
                                          job.recorded_at, job.chunkIndex);
            }
            free(job.mem_ptr);  // always free — owns the buffer
        }

        ESP_LOGD(TAG, "uploadTask: done %s %s", filename, ok ? "uploaded" : "SD fallback");
    }
}

void startUploadTask(TaskHandle_t *outHandle) {
    if (!s_uploadTaskStack) {
        s_uploadTaskStack = psramStackAlloc(UPLOAD_TASK_STACK_SIZE, "uploadTask");
    }
    TaskHandle_t handle = NULL;
    if (s_uploadTaskStack) {
        handle = xTaskCreateStaticPinnedToCore(uploadTask, "uploadTask", UPLOAD_TASK_STACK_SIZE,
                                               NULL, 2, s_uploadTaskStack, &s_uploadTaskTCB, 1);
    }
    if (handle) {
        ESP_LOGI(TAG, "Upload task started (core 1, PSRAM stack %d)", UPLOAD_TASK_STACK_SIZE);
        if (outHandle) *outHandle = handle;
    } else {
        ESP_LOGE(TAG, "Upload task failed to start");
    }
}
