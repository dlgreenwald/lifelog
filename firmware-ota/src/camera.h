#pragma once
#include <esp_camera.h>   // esp32-camera driver, already linked by the Arduino core

// OV2640 camera (XIAO ESP32-S3 Sense expansion board) — init/capture/deinit.
// No PWDN/RESET GPIO on this board: init/deinit is the power mechanism
// (see pin map in config.h).

bool cameraInit(void);                 // esp_camera_init; false on any error
void cameraDeinit(void);               // esp_camera_deinit (no-op if not initialized)
camera_fb_t *cameraCaptureJpeg(void);  // esp_camera_fb_get; NULL on failure
void cameraReturnFb(camera_fb_t *fb);  // esp_camera_fb_return (NULL-guarded)
