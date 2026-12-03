#pragma once
#include <freertos/FreeRTOS.h>

// Photo capture task — TOUCH1 triple-tap → camera → SD /photos/.
// Created by photoTaskStart(prio, core); parked on a task notification until
// photoRequestCapture() is called. Photos are SD-only in this PR: they are NOT
// registered with the upload pipeline (no sdDirCacheAdd — see photo_task.cpp).

void photoTaskStart(UBaseType_t prio, BaseType_t core);
void photoRequestCapture(void);   // xTaskNotifyGive, safe from any task context
bool photoCaptureBusy(void);
