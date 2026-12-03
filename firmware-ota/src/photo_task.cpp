// Photo capture task — triple-tap request → camera JPEG → SD /photos/.
// Mirrors the writer.cpp whole-file SD lock idiom (writer.cpp:305–334, ADR-0002).
// Photos are deliberately NOT added to the upload pipeline's directory cache:
// sdDirCacheAdd() would make them visible to uploadAllRecordings(), and photo
// upload is a separate PR. Photos stay invisible to the upload pipeline.

#include "photo_task.h"
#include "camera.h"
#include "audio.h"
#include "config.h"
#include <Arduino.h>
#include "FS.h"
#include "SD.h"
#include "esp_log.h"

static const char* TAG = "PHOTO";

static TaskHandle_t photoTaskHandle = NULL;
static volatile bool busy = false;

// "photo_<epoch>.jpg" when the clock is sane, else "photo_boot<millis>.jpg"
// (millis() since boot). generateFilenameUtc() hardcodes rec_*.opus names
// (filename.h) and is not reusable here. No String class — char buffer only.
static void photoFilename(char *buf, size_t len) {
    time_t now = time(nullptr);
    if (now > 1500000000) {
        snprintf(buf, len, "/photos/photo_%ld.jpg", (long)now);
    } else {
        snprintf(buf, len, "/photos/photo_boot%lu.jpg", (unsigned long)millis());
    }
}

static void photoTask(void *pvParameters) {
    for (;;) {
        // Parked forever when idle — wakes on photoRequestCapture()
        ulTaskNotifyTake(pdTRUE, portMAX_DELAY);

        busy = true;

        if (!cameraInit()) {
            ESP_LOGE(TAG, "cameraInit failed — capture skipped, task stays alive");
            busy = false;
            continue;
        }

        camera_fb_t *fb = cameraCaptureJpeg();
        if (!fb) {
            ESP_LOGE(TAG, "cameraCaptureJpeg failed — capture skipped");
            cameraDeinit();
            busy = false;
            continue;
        }

        char path[64];
        photoFilename(path, sizeof(path));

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
        }

        // Deliberately NOT calling sdDirCacheAdd(): photos must stay invisible
        // to the upload pipeline (uploadAllRecordings enumerates the /lifelog
        // directory directly, not this cache). Photo upload to server is a
        // separate PR.

        cameraReturnFb(fb);
        cameraDeinit();
        busy = false;
    }
}

void photoTaskStart(UBaseType_t prio, BaseType_t core) {
    TaskHandle_t handle;
    BaseType_t created = xTaskCreatePinnedToCore(photoTask, "photo", 16384, NULL, prio, &handle, core);
    if (created == pdPASS) {
        ESP_LOGI(TAG, "Photo task started (core %d, stack 16384)", (int)core);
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
