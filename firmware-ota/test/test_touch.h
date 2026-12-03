// Touch baseline logic tests — pure-logic; touch_logic.h is header-only with
// zero Arduino/ESP dependencies, so no mocks are needed at all. All tests are
// deterministic: fixed timestamps, no sleeps, no RNG.

#include <unity.h>

#include "touch_logic.h"

// ── Helpers ──────────────────────────────────────────────────────

// Fresh baseline that has adopted idle value 1000 at t=0. quietSinceMs stays
// 0, so any later nowMs opens the quiet window + rate cap fully.
static TouchBaseline seededBaseline() {
    TouchBaseline b{};  // valid=false, touchedSinceMs=0
    baseline_update(b, 1000.0f, 0);
    return b;
}

// ── baseline_update ──────────────────────────────────────────────

void test_baseline_first_sample(void) {
    TouchBaseline b{};
    TEST_ASSERT_FALSE(b.valid);
    float v = baseline_update(b, 1000.0f, 5000);
    TEST_ASSERT_EQUAL_FLOAT(1000.0f, v);
    TEST_ASSERT_EQUAL_FLOAT(1000.0f, b.value);
    TEST_ASSERT_TRUE(b.valid);
    TEST_ASSERT_EQUAL_UINT32(0, b.touchedSinceMs);
}

void test_baseline_ema_converges(void) {
    TouchBaseline b = seededBaseline();
    // One bounded step: alpha = min(0.05, (60000-0)/60000) = 0.05 → 1000 + 0.05*200
    float v = baseline_update(b, 1200.0f, 60000);
    TEST_ASSERT_EQUAL_FLOAT(1010.0f, v);
    // Repeated idle samples 1s apart converge on 1200: alpha = min(0.05, 1000/60000)
    // each step → after 600 steps (~10 min simulated) the gap closes to <1 point.
    for (int i = 0; i < 600; i++) {
        baseline_update(b, 1200.0f, 60000 + (uint32_t)(i + 1) * 1000);
    }
    TEST_ASSERT_FLOAT_WITHIN(1.0f, 1200.0f, b.value);
}

void test_baseline_outlier_ignored(void) {
    TouchBaseline b = seededBaseline();
    // 2500 > 2.0 * 1000 → defensive guard leaves value untouched
    float v = baseline_update(b, 2500.0f, 60000);
    TEST_ASSERT_EQUAL_FLOAT(1000.0f, v);
    TEST_ASSERT_EQUAL_FLOAT(1000.0f, b.value);
}

void test_baseline_quiet_gate(void) {
    TouchBaseline b = seededBaseline();
    // Only 5s since quietSinceMs (0) → below TOUCH_QUIET_MS: no adaptation
    float v = baseline_update(b, 1100.0f, 5000);
    TEST_ASSERT_EQUAL_FLOAT(1000.0f, v);
    TEST_ASSERT_EQUAL_FLOAT(1000.0f, b.value);
    // Once quiet has lasted TOUCH_QUIET_MS, adaptation resumes
    v = baseline_update(b, 1100.0f, 10000);
    TEST_ASSERT_EQUAL_FLOAT(1005.0f, v);
}

void test_baseline_rate_cap(void) {
    TouchBaseline b = seededBaseline();
    // Enormous quiet gap → alpha capped at TOUCH_ALPHA_MAX: one step moves at
    // most ALPHA_MAX * delta (50 of the 1000-point gap)
    float v = baseline_update(b, 2000.0f, 600000);
    TEST_ASSERT_EQUAL_FLOAT(1050.0f, v);
    // Second step (60s later → alpha = min(0.05, 60000/60000) = 0.05) still
    // capped: cannot leap to 2000 in one update
    v = baseline_update(b, 2000.0f, 660000);
    TEST_ASSERT_FLOAT_WITHIN(0.1f, 1097.5f, v);
}

// ── baseline_is_touched ──────────────────────────────────────────

void test_touched_detection(void) {
    TouchBaseline b = seededBaseline();
    // 1300 - 1000 = 300 >= 200 → touched (S3 v2: touched value RISES)
    TEST_ASSERT_TRUE(baseline_is_touched(b, 1300, 1000));
    // Boundary: delta exactly TOUCH_TRIGGER_DELTA counts as touched
    TEST_ASSERT_TRUE(baseline_is_touched(b, 1200, 1100));
    // Below the delta threshold → not touched
    TEST_ASSERT_FALSE(baseline_is_touched(b, 1050, 1200));
}

void test_touched_false_below_baseline(void) {
    TouchBaseline b = seededBaseline();
    // Raw below the baseline → delta negative → never touched
    TEST_ASSERT_FALSE(baseline_is_touched(b, 900, 1000));
    // Idle polls do NOT re-stamp the quiet window (it only starts at a touch
    // end, and stays 0 here since no touch ever began)
    TEST_ASSERT_EQUAL_UINT32(0, b.quietSinceMs);
}

// ── baseline_stuck ───────────────────────────────────────────────

void test_stuck_timeout(void) {
    TouchBaseline b = seededBaseline();
    baseline_is_touched(b, 1300, 1000);           // touchedSinceMs = 1000
    // Held: 11000 - 1000 = 10000 >= TOUCH_STUCK_TIMEOUT_MS → stuck
    TEST_ASSERT_TRUE(baseline_stuck(b, 11000));
    TEST_ASSERT_TRUE(baseline_stuck(b, 20000));
}

void test_stuck_not_before_timeout(void) {
    TouchBaseline b = seededBaseline();
    baseline_is_touched(b, 1300, 1000);           // touchedSinceMs = 1000
    TEST_ASSERT_FALSE(baseline_stuck(b, 10999));  // 9999 < 10000
    TEST_ASSERT_FALSE(baseline_stuck(b, 1000));   // touch just started
    // A baseline that has never been touched is never stuck
    TouchBaseline c = seededBaseline();
    TEST_ASSERT_FALSE(baseline_stuck(c, 999999));
}

// ── transition bookkeeping ───────────────────────────────────────

void test_transition_marks_timestamp(void) {
    TouchBaseline b = seededBaseline();
    TEST_ASSERT_EQUAL_UINT32(0, b.touchedSinceMs);
    // idle→touched transition stamps the touch start
    TEST_ASSERT_TRUE(baseline_is_touched(b, 1300, 5000));
    TEST_ASSERT_EQUAL_UINT32(5000, b.touchedSinceMs);
    // Still touched later: the start timestamp is NOT overwritten
    TEST_ASSERT_TRUE(baseline_is_touched(b, 1350, 5100));
    TEST_ASSERT_EQUAL_UINT32(5000, b.touchedSinceMs);
}

void test_quiet_starts_at_touch_end(void) {
    TouchBaseline b = seededBaseline();  // value=1000, quietSinceMs=0
    TEST_ASSERT_TRUE(baseline_is_touched(b, 1300, 5000));  // touch starts
    // While touched: quietSinceMs untouched (still 0)
    TEST_ASSERT_TRUE(baseline_is_touched(b, 1300, 5100));
    TEST_ASSERT_EQUAL_UINT32(0, b.quietSinceMs);
    // Release: touched→idle stamps quietSinceMs at the END of the touch
    TEST_ASSERT_FALSE(baseline_is_touched(b, 1000, 5200));
    TEST_ASSERT_EQUAL_UINT32(5200, b.quietSinceMs);
    TEST_ASSERT_EQUAL_UINT32(0, b.touchedSinceMs);
    // Quiet window then ages: adaptation blocked until 5200 + TOUCH_QUIET_MS
    TEST_ASSERT_EQUAL_FLOAT(1000.0f, baseline_update(b, 1100.0f, 10000));
    TEST_ASSERT_EQUAL_FLOAT(1005.0f, baseline_update(b, 1100.0f, 15200));
}

void test_rebase_resets_state(void) {
    TouchBaseline b = seededBaseline();
    TEST_ASSERT_TRUE(baseline_is_touched(b, 1300, 5000));  // touch starts
    // Stuck-pad recovery: caller rebases with the released reading
    baseline_rebase(b, 1000.0f, 20000);
    TEST_ASSERT_EQUAL_FLOAT(1000.0f, b.value);
    TEST_ASSERT_TRUE(b.valid);
    TEST_ASSERT_EQUAL_UINT32(0, b.touchedSinceMs);
    TEST_ASSERT_EQUAL_UINT32(20000, b.quietSinceMs);
    TEST_ASSERT_EQUAL_UINT32(20000, b.lastUpdateMs);
    // Post-rebase: pad reads idle, no touch, quiet gate restarts cleanly
    TEST_ASSERT_FALSE(baseline_is_touched(b, 1000, 20100));
}
