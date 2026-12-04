// Photo capture task — triple-tap request → camera JPEG → SD /photos/.
// Mirrors the writer.cpp whole-file SD lock idiom (writer.cpp:305–334, ADR-0002).
// Successful captures register in the SD dir cache (sdDirCacheAdd); the
// upload monitor uploads them after audio entries and deletes the file on
// success. uploadAllRecordings() still only enumerates /lifelog — photos
// ride the monitor path exclusively, never the live queue.

#include "photo_task.h"
#include "camera.h"
#include "audio.h"
#include "config.h"
#include <Arduino.h>
#include <esp_heap_caps.h>
#include "upload.h"
#include "FS.h"
#include "SD.h"
#include "esp_log.h"

static const char* TAG = "PHOTO";

static TaskHandle_t photoTaskHandle = NULL;
static volatile bool busy = false;

// Camera DMA seat: a 16384-byte internal DMA-capable block reserved at boot
// (pristine heap) and freed only around cameraInit/deinit. Without it, the
// DMA buffer freed by each capture is the heap's largest free block, and
// best-fit nibbles it with small allocations until the camera no longer fits
// (16372 free vs 16384 required after a few captures; 14324 after 12h uptime).
// Free seat → init → capture → deinit → re-seat keeps the region owned by the
// camera pipeline between captures.
#define CAM_DMA_SEAT_SIZE 16384
static void *s_dmaSeat = NULL;

static void dmaSeatAlloc(void) {
    if (!s_dmaSeat) {
        s_dmaSeat = heap_caps_malloc(CAM_DMA_SEAT_SIZE,
                                     MALLOC_CAP_DMA | MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT);
    }
    if (!s_dmaSeat) {
        ESP_LOGE(TAG, "camera DMA seat allocation failed — fragmentation; retry next capture");
    }
}

static void dmaSeatFree(void) {
    if (s_dmaSeat) {
        heap_caps_free(s_dmaSeat);
        s_dmaSeat = NULL;
    }
}

// Returns the capture epoch used (0 = clock unsynced — photo named
// photo_boot<millis>.jpg via generatePhotoFilename, filename.h).
static time_t photoFilename(char *buf, size_t len) {
    time_t capturedAt = photoCapturedAtOrZero(time(nullptr));
    generatePhotoFilename(buf, len, capturedAt, millis());
    return capturedAt;
}

static void photoTask(void *pvParameters) {
    for (;;) {
        // Parked forever when idle — wakes on photoRequestCapture()
        ulTaskNotifyTake(pdTRUE, portMAX_DELAY);

        busy = true;

        // Diagnostic: cam_hal needs a contiguous 16 KB INTERNAL (DMA-capable)
        // block for its DMA buffer; task stacks also live in internal RAM, so
        // this is the number to watch if init fails with "DMA buffer malloc
        // failed".
        ESP_LOGI(TAG, "internal heap: free=%u largest=%u (DMA 16KB required)",
                 (unsigned)heap_caps_get_free_size(MALLOC_CAP_8BIT | MALLOC_CAP_INTERNAL),
                 (unsigned)heap_caps_get_largest_free_block(MALLOC_CAP_8BIT | MALLOC_CAP_INTERNAL));

        // Free the DMA seat so esp_camera_init's best-fit malloc lands in a
        // guaranteed-clean 16KB region.
        dmaSeatFree();

        if (!cameraInit()) {
            ESP_LOGE(TAG, "cameraInit failed — capture skipped, task stays alive");
            dmaSeatAlloc();
            busy = false;
            continue;
        }

        camera_fb_t *fb = cameraCaptureJpeg();
        if (!fb) {
            ESP_LOGE(TAG, "cameraCaptureJpeg failed — capture skipped");
            cameraDeinit();
            dmaSeatAlloc();
            busy = false;
            continue;
        }

        char path[64];
        time_t capturedAt = photoFilename(path, sizeof(path));

        // Whole-file sdMutex hold (~100–300 ms at SD SPI clock) — ADR-0002.
        uint32_t t0 = millis();
        sdTake();
        SD.mkdir("/photos");  // idempotent, cheap after first call
        File f = SD.open(path, FILE_WRITE);
        if (!f) {
            sdGive();
            ESP_LOGE(TAG, "failed to open %s — capture skipped", path);
            cameraReturnFb(fb);
            cameraDeinit();
            busy = false;
            continue;
        }

        uint32_t written = 0;
        bool writeFailed = false;
        while (written < fb->len) {
            uint32_t chunk = fb->len - written;
            if (chunk > 65536) chunk = 65536;
            if (f.write(fb->buf + written, chunk) != chunk) {
                writeFailed = true;
                break;
            }
            written += chunk;
            vTaskDelay(pdMS_TO_TICKS(1));  // yield to avoid watchdog
        }

        f.flush();
        f.close();
        sdGive();
        if (writeFailed) {
            // Truncated JPEG left on SD — caller-inspectable, log-only feedback.
            ESP_LOGE(TAG, "SD write failed at %lu/%lu bytes: %s",
                     (unsigned long)written, (unsigned long)fb->len, path);
        } else {
            ESP_LOGI(TAG, "saved %s (%lu bytes in %lums)", path,
                     (unsigned long)written, (unsigned long)(millis() - t0));
            // Photos join the upload pipeline via the SD dir cache: the
            // upload monitor uploads them after audio entries (audio first),
            // then deletes the file on success. Unsynced-clock photos carry
            // epoch 0 — the monitor holds them on SD until the clock syncs.
            sdDirCacheAdd(path, capturedAt);
        }

        cameraReturnFb(fb);
        cameraDeinit();
        dmaSeatAlloc();  // grab the just-freed DMA block back for the next capture
        busy = false;
    }
}

void photoTaskStart(UBaseType_t prio, BaseType_t core) {
    // Reserve the DMA seat from the pristine boot heap — guarantees a clean
    // 16KB DMA region for cameraInit regardless of later fragmentation.
    dmaSeatAlloc();
    TaskHandle_t handle;
    // 8KB stack (internal RAM is precious: cam_hal needs a contiguous 16KB
    // DMA block). Raised from the plan's 16KB after cam_dma_config OOM on
    // hardware — task stacks are internal-RAM consumers too.
    BaseType_t created = xTaskCreatePinnedToCore(photoTask, "photo", 8192, NULL, prio, &handle, core);
    if (created == pdPASS) {
        ESP_LOGI(TAG, "Photo task started (core %d, stack 8192)", (int)core);
        photoTaskHandle = handle;
    } else {
        ESP_LOGE(TAG, "Photo task failed to start");
    }
}

void photoRequestCapture(void) {
    if (photoTaskHandle) {
        xTaskNotifyGive(photoTaskHandle);
    }
}

bool photoCaptureBusy(void) {
    return busy;
}
