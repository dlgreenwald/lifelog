#pragma once

#include <freertos/FreeRTOS.h>

// TOUCH1 (T1, GPIO1) multifunction input.
//
// Button2 virtual-button mode: the state function polls touchRead(TOUCH_PAD)
// against an adaptive baseline (src/touch_logic.h) and reports LOW while the
// pad is touched. Button2 owns debouncing, multi-click counting and long-press
// timing; a triple click requests a photo capture (src/photo_task.h).
// Single/double/long handlers are stubs reserved for future gestures.
//
// The task runs at PRIO_TOUCH (1) on core 1 — audio (pri 5) always preempts,
// and the poll loop keeps running while a capture is in progress so taps
// during capture are detected (and ignored by the busy check).
void touchInputStart(UBaseType_t prio, BaseType_t core);
