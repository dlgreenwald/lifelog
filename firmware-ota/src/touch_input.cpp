// TOUCH1 input: Button2 virtual button over touchRead(T1) with an adaptive
// baseline (EMA of idle readings, quiet-window gated, rate-capped, persisted
// to NVS). See src/touch_logic.h for the pure logic and docs/adr/0002 for the
// design record. (TAG="TOUCH")

#include "touch_input.h"

#include <Arduino.h>
#include <Preferences.h>
#include <freertos/FreeRTOS.h>
#include <freertos/task.h>

#include <Button2.h>

#include "config.h"
#include "photo_task.h"
#include "touch_logic.h"

static const char *TAG = "TOUCH";

static Button2 btn;
static TouchBaseline s_baseline;
static TaskHandle_t s_touchTaskHandle = NULL;
static uint32_t s_lastPersistMs = 0;
static uint8_t s_consecutiveOutliers = 0;

// ── NVS persistence ───────────────────────────────────────────────

static void loadPersistedBaseline() {
    Preferences p;
    p.begin("device", true);
    float saved = p.getFloat(TOUCH_NVS_KEY, 0.0f);
    p.end();
    if (saved <= 0.0f) {
        return;  // first boot: baseline adopted from first live sample
    }
    s_baseline.value = saved;
    s_baseline.valid = true;
    s_baseline.touchedSinceMs = 0;
    s_baseline.quietSinceMs = millis();
    s_baseline.lastUpdateMs = millis();
    ESP_LOGI(TAG, "restored baseline %.1f from NVS", saved);
}

static void persistBaseline(uint32_t nowMs) {
    if (!s_baseline.valid || nowMs - s_lastPersistMs < 3600000) {
        return;  // hourly max — flash wear
    }
    s_lastPersistMs = nowMs;
    Preferences p;
    p.begin("device", false);
    p.putFloat(TOUCH_NVS_KEY, s_baseline.value);
    p.end();
    ESP_LOGD(TAG, "persisted baseline %.1f", s_baseline.value);
}

// ── Button2 state function (called from btn.loop() at 50 Hz) ─────

static byte touchStateHandler() {
    uint32_t nowMs = millis();
    uint16_t raw = touchRead(TOUCH_PAD);

    // Calibration aid: 1 Hz raw sample for the on-hardware threshold run
    // (docs/plans/touch-camera-capture.md §3). DEBUG level — silent in prod.
    {
        static uint32_t s_lastCalMs = 0;
        if (nowMs - s_lastCalMs >= 1000) {
            s_lastCalMs = nowMs;
            ESP_LOGD(TAG, "cal: raw=%u baseline=%.1f valid=%d touched=%d",
                     raw, s_baseline.value, (int)s_baseline.valid,
                     (int)(s_baseline.touchedSinceMs != 0));
        }
    }

    if (!s_baseline.valid) {
        // First live sample adopts the baseline; report released until then.
        baseline_update(s_baseline, (float)raw, nowMs);
        return HIGH;
    }

    // Stuck pad (leaned on / pocket contact): report not touched regardless,
    // and once the pad reads as released again, re-baseline from it.
    if (baseline_stuck(s_baseline, nowMs)) {
        if ((float)raw <= s_baseline.value + TOUCH_TRIGGER_DELTA * 0.5f) {
            baseline_rebase(s_baseline, (float)raw, nowMs);
            s_consecutiveOutliers = 0;
            ESP_LOGW(TAG, "stuck pad released; re-baselined to %u", raw);
        }
        persistBaseline(nowMs);
        return HIGH;
    }

    bool touched = baseline_is_touched(s_baseline, (uint32_t)raw, nowMs);
    if (touched) {
        s_consecutiveOutliers = 0;
        return LOW;
    }

    // Idle poll: track consecutive extreme readings so a badly stale NVS
    // baseline self-heals instead of waiting out the EMA (~1%/min).
    if (raw > TOUCH_OUTLIER_FACTOR * s_baseline.value ||
        raw < s_baseline.value / TOUCH_OUTLIER_FACTOR) {
        if (++s_consecutiveOutliers >= 10) {
            ESP_LOGW(TAG, "baseline far from live readings (%.1f vs %u); re-adopting",
                     s_baseline.value, raw);
            s_baseline.valid = false;
            s_consecutiveOutliers = 0;
            return HIGH;
        }
    } else {
        s_consecutiveOutliers = 0;
    }

    // Quiet window is maintained by baseline_is_touched (stamped at touch end);
    // baseline_update applies its own quiet gate + rate cap.
    baseline_update(s_baseline, (float)raw, nowMs);
    persistBaseline(nowMs);

    // Polarity: ESP32-S3 touch sensor v2 reports values that RISE above the
    // idle baseline on touch (esp32-hal-touch-ng.h: "value rises by given
    // increment"); baseline_is_touched assumes that direction. The first
    // hardware calibration run should confirm the delta — if it shows the
    // opposite, invert here: raw = 2 * value - raw.
    return HIGH;
}

// ── Click handlers ────────────────────────────────────────────────

static void onTripleClick(Button2 &b) {
    (void)b;
    if (photoCaptureBusy()) {
        ESP_LOGI(TAG, "triple-tap while capture busy — ignored");
        return;
    }
    ESP_LOGI(TAG, "triple-tap → photo capture");
    photoRequestCapture();
}

// Reserved for future gestures — no-ops for now (decision Q6).
static void onGestureStub(Button2 &b) {
    (void)b;
    ESP_LOGD(TAG, "gesture stub");
}

// ── Task + start ──────────────────────────────────────────────────

static void touchTask(void *) {
    for (;;) {
        btn.loop();
        vTaskDelay(pdMS_TO_TICKS(TOUCH_POLL_MS));
    }
}

void touchInputStart(UBaseType_t prio, BaseType_t core) {
    loadPersistedBaseline();

    btn.setDebounceTime(TOUCH_DEBOUNCE_MS);
    btn.setButtonStateFunction(touchStateHandler);
    btn.setClickHandler(onGestureStub);
    btn.setDoubleClickHandler(onGestureStub);
    btn.setLongClickHandler(onGestureStub);
    btn.setTripleClickHandler(onTripleClick);
    btn.begin(BTN_VIRTUAL_PIN);

    BaseType_t created = xTaskCreatePinnedToCore(touchTask, "touch", 3072, NULL,
                                                 prio, &s_touchTaskHandle, core);
    if (created != pdPASS) {
        ESP_LOGE(TAG, "failed to create touch task");
        return;
    }
    ESP_LOGI(TAG, "touch task started on core %d pri %u", (int)core, (unsigned)prio);
}
