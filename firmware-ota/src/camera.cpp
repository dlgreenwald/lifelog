// OV2640 camera — init/capture/deinit wrappers around the esp32-camera driver.
// Called only from the photo task (single consumer) — no locking needed.

#include "camera.h"
#include "config.h"

static const char* TAG = "CAMERA";

static bool initialized = false;

bool cameraInit() {
    if (initialized) return true;

    camera_config_t config = {
        .pin_pwdn     = -1,        // no PWDN GPIO on this board
        .pin_reset    = -1,        // no RESET GPIO on this board
        .pin_xclk     = CAM_XCLK,
        .pin_sccb_sda = CAM_SIOD,
        .pin_sccb_scl = CAM_SIOC,
        .pin_d7       = CAM_Y9,
        .pin_d6       = CAM_Y8,
        .pin_d5       = CAM_Y7,
        .pin_d4       = CAM_Y6,
        .pin_d3       = CAM_Y5,
        .pin_d2       = CAM_Y4,
        .pin_d1       = CAM_Y3,
        .pin_d0       = CAM_Y2,
        .pin_vsync    = CAM_VSYNC,
        .pin_href     = CAM_HREF,
        .pin_pclk     = CAM_PCLK,

        .xclk_freq_hz = 20000000,
        .ledc_timer   = LEDC_TIMER_0,
        .ledc_channel = LEDC_CHANNEL_0,
        .pixel_format = PIXFORMAT_JPEG,
        .frame_size   = FRAMESIZE_UXGA,
        .jpeg_quality = 10,
        .fb_count     = 1,
        .fb_location  = CAMERA_FB_IN_PSRAM,
        .grab_mode    = CAMERA_GRAB_LATEST,
        .sccb_i2c_port = 0,        // default SCCB I2C port
    };

    esp_err_t err = esp_camera_init(&config);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "esp_camera_init failed: %s", esp_err_to_name(err));
        return false;
    }

    initialized = true;
    ESP_LOGI(TAG, "camera initialized (UXGA JPEG, fb in PSRAM)");
    return true;
}

void cameraDeinit() {
    if (!initialized) return;
    esp_camera_deinit();
    initialized = false;
}

camera_fb_t *cameraCaptureJpeg() {
    if (!initialized) return NULL;
    camera_fb_t *fb = esp_camera_fb_get();
    if (!fb) {
        ESP_LOGE(TAG, "frame buffer acquisition failed");
        return NULL;
    }
    return fb;
}

void cameraReturnFb(camera_fb_t *fb) {
    if (fb) esp_camera_fb_return(fb);
}
