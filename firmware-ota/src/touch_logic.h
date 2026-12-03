// Touch baseline pure logic — header-only, no Arduino/FreeRTOS/ESP includes so
// it compiles both in the firmware build and the native Unity test environment.
//
// Polarity: ESP32-S3 touch sensor v2 reports touchRead() values that RISE above
// the idle baseline when the pad is touched (esp32-hal-touch-ng.h: "Set
// function to be called if touch pad value rises by given increment";
// TOUCH_SENSOR_VERSION 2 uses active_thresh = increment above benchmark).
// All comparisons here assume that direction.

#ifndef TOUCH_LOGIC_H
#define TOUCH_LOGIC_H

#include <stdint.h>

// Tuning constants — this header is the single source of truth. config.h
// duplicates the same names and values; the #ifndef guards let a config.h (or
// -D) definition win when both end up in the same translation unit.
#ifndef TOUCH_TRIGGER_DELTA
#define TOUCH_TRIGGER_DELTA 200.0f  // rise above baseline counted as a touch
#endif
#ifndef TOUCH_OUTLIER_FACTOR
#define TOUCH_OUTLIER_FACTOR 2.0f   // idle samples beyond factor*value are rejected
#endif
#ifndef TOUCH_QUIET_MS
#define TOUCH_QUIET_MS 10000        // baseline adapts only after this much quiet
#endif
#ifndef TOUCH_RATE_CAP_MS
#define TOUCH_RATE_CAP_MS 60000     // full EMA step takes >= this long (~1%/min)
#endif
#ifndef TOUCH_ALPHA_MAX
#define TOUCH_ALPHA_MAX 0.05f       // per-update EMA ceiling
#endif
#ifndef TOUCH_STUCK_TIMEOUT_MS
#define TOUCH_STUCK_TIMEOUT_MS 10000  // prolonged contact forces re-baseline
#endif

// State carried by the touch task:
struct TouchBaseline {
    float    value;           // EMA of idle touchRead samples (raw sensor values)
    uint32_t quietSinceMs;    // ms timestamp of last detected touch END (or first sample)
    uint32_t lastUpdateMs;    // ms timestamp of last baseline_update() step
    uint32_t touchedSinceMs;  // 0 = not touched; else start of current touch
    bool     valid;           // false until first sample arrives
};

// Feed one already-judged-idle sample into the EMA baseline. Returns the
// (possibly unchanged) baseline value.
//   - First call on a fresh state adopts the sample directly (no EMA step).
//   - Defensive outlier guard: a sample far above the idle baseline never
//     drags the baseline up.
//   - Quiet gate: no adaptation until TOUCH_QUIET_MS has elapsed since the
//     last detected touch end.
//   - Bounded EMA step toward the sample: the per-update alpha is
//     min(TOUCH_ALPHA_MAX, dtSinceLastUpdateMs / TOUCH_RATE_CAP_MS), so at the
//     production 50 Hz poll rate the EMA time constant is TOUCH_RATE_CAP_MS —
//     the baseline drifts to match mounting/temperature over ~1 minute while
//     single touches (gated out by the quiet window) never contaminate it.
inline float baseline_update(TouchBaseline &b, float idle_sample, uint32_t nowMs) {
    if (!b.valid) {
        b.value = idle_sample;
        b.valid = true;
        b.quietSinceMs = nowMs;
        b.lastUpdateMs = nowMs;
        return b.value;
    }
    if (b.value > 0.0f && idle_sample > TOUCH_OUTLIER_FACTOR * b.value) {
        return b.value;  // touched-range sample: ignore, never re-baseline from it
    }
    if (nowMs - b.quietSinceMs < (uint32_t)TOUCH_QUIET_MS) {
        return b.value;  // not quiet long enough yet
    }
    float alpha = (float)(nowMs - b.lastUpdateMs) / (float)TOUCH_RATE_CAP_MS;
    if (alpha > TOUCH_ALPHA_MAX) {
        alpha = TOUCH_ALPHA_MAX;
    }
    b.value += alpha * (idle_sample - b.value);
    b.lastUpdateMs = nowMs;
    return b.value;
}

// Judge one raw sample against the baseline. Mutates b so the touch lifecycle
// lives here, not in the caller:
//   - idle→touched transition stamps touchedSinceMs (once per touch)
//   - touched→idle transition stamps quietSinceMs = nowMs (quiet window starts
//     at the END of a touch and then ages freely while the pad stays idle)
inline bool baseline_is_touched(TouchBaseline &b, uint32_t raw, uint32_t nowMs) {
    if (!b.valid) {
        return false;
    }
    bool touched = ((float)raw - b.value) >= TOUCH_TRIGGER_DELTA;
    if (touched) {
        if (b.touchedSinceMs == 0) {
            b.touchedSinceMs = nowMs;
        }
        return true;
    }
    if (b.touchedSinceMs != 0) {
        b.touchedSinceMs = 0;
        b.quietSinceMs = nowMs;
    }
    return false;
}

// Force a re-baseline from the current raw reading (stuck-pad recovery: after
// a touch longer than TOUCH_STUCK_TIMEOUT_MS the old baseline can no longer be
// trusted; the caller calls this once the pad reads as released again).
inline void baseline_rebase(TouchBaseline &b, float raw, uint32_t nowMs) {
    b.value = raw;
    b.valid = true;
    b.touchedSinceMs = 0;
    b.quietSinceMs = nowMs;
    b.lastUpdateMs = nowMs;
}

// True when the current touch has been held at least TOUCH_STUCK_TIMEOUT_MS.
inline bool baseline_stuck(const TouchBaseline &b, uint32_t nowMs) {
    return b.touchedSinceMs != 0 && (nowMs - b.touchedSinceMs) >= TOUCH_STUCK_TIMEOUT_MS;
}

#endif  // TOUCH_LOGIC_H
