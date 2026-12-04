// OAuth2 RFC 8628 Device Code Flow — implementation
// Wraps esp_http_client with transparent auth injection and token lifecycle.

#include "oauth2_device_flow.h"
#include <cstring>
#include <ctime>

// Polling-task PSRAM stack storage (see createPollingTask()). Defined
// unconditionally — harmless in test builds, required for the non-test link.
#define OAUTH2_POLL_STACK_SIZE 8192
StackType_t *OAuth2DeviceFlow::s_pollStack = NULL;
StaticTask_t OAuth2DeviceFlow::s_pollTCB;

#if !defined(OAUTH2_TESTING)
static const char* TAG = "OAUTH";
#endif

// ── Platform HTTP (esp_http_client or test mock) ───────────────────

#ifdef OAUTH2_TESTING
static bool mockHttpResponseReady = false;
static int mockHttpStatus = 0;
static char mockHttpBody[4096] = {};

void OAuth2DeviceFlow::_testSetHttpResponse(int status, const char* jsonBody) {
    mockHttpStatus = status;
    if (jsonBody) strlcpy(mockHttpBody, jsonBody, sizeof(mockHttpBody));
    else mockHttpBody[0] = '\0';
    mockHttpResponseReady = true;
}

void OAuth2DeviceFlow::pollOnce() {
    if (_state == AUTH_POLLING) {
        if (nowMs() - _flowStartTime > _config.timeoutMs) {
            strlcpy(_lastError, "Timed out", sizeof(_lastError));
            setState(AUTH_ERROR);
            return;
        }
        pollToken();
    } else if (_state == AUTH_DISPLAYING_CODE) {
        setState(AUTH_POLLING);
    } else if (_state == AUTH_REQUESTING_CODE) {
        requestDeviceCode();
    }
}
#else
#include <esp_http_client.h>
#include <esp_heap_caps.h>
// ESP-IDF cert bundle — the symbol is in precompiled libmbedtls.a
extern "C" esp_err_t esp_crt_bundle_attach(void *conf);
#endif

static const char* NS = "oauth2";

// Forward declaration
static uint32_t parseJwtExp(const char* jwt);

// ── Portable time source ───────────────────────────────────────────

uint32_t OAuth2DeviceFlow::nowMs() {
#ifdef OAUTH2_TESTING
    extern uint32_t _oauth2_test_mock_time;
    return _oauth2_test_mock_time;
#else
    return millis();
#endif
}

// ── Lifecycle ──────────────────────────────────────────────────────

void OAuth2DeviceFlow::begin(OAuth2Storage* storage) {
    _storage = storage;
    loadSavedState();
}

void OAuth2DeviceFlow::configure(const OAuth2Config& config) {
    // Copy into class-owned buffers — caller's pointers may be stack-local
    strlcpy(_cfgIssuer, config.issuer ? config.issuer : "", sizeof(_cfgIssuer));
    strlcpy(_cfgClientId, config.clientId ? config.clientId : "", sizeof(_cfgClientId));
    strlcpy(_cfgScope, config.scope ? config.scope : "", sizeof(_cfgScope));
    _config.issuer = _cfgIssuer;
    _config.clientId = _cfgClientId;
    _config.scope = _cfgScope;
    _config.timeoutMs = config.timeoutMs;

    if (_storage) {
        _storage->putString(NS, "issuer", _cfgIssuer);
        _storage->putString(NS, "client_id", _cfgClientId);
        _storage->putString(NS, "scope", _cfgScope);
        _storage->putUint32(NS, "timeout_ms", _config.timeoutMs);
    }
}

// ── State management ───────────────────────────────────────────────

// Read-only getters: safe without mutex on ESP32 (Xtensa).
// Single-writer (polling task) publishes these; main thread reads.
// Aligned 32-bit and pointer reads are atomic on Xtensa.
AuthState OAuth2DeviceFlow::getState() const { return _state; }
const char* OAuth2DeviceFlow::getUserCode() const { return _userCode; }
const char* OAuth2DeviceFlow::getVerificationUri() const { return _verificationUri; }
const char* OAuth2DeviceFlow::getVerificationUriComplete() const { return _verificationUriComplete; }
const char* OAuth2DeviceFlow::getLastError() const { return _lastError; }

bool OAuth2DeviceFlow::hasValidToken() const {
    if (!_hasTokens || _accessToken[0] == '\0') return false;
    return static_cast<uint32_t>(time(NULL)) < _tokenExpiry;
}

uint32_t OAuth2DeviceFlow::getTokenExpiresInSeconds() const {
    if (!_hasTokens || static_cast<uint32_t>(time(NULL)) >= _tokenExpiry) return 0;
    return _tokenExpiry - static_cast<uint32_t>(time(NULL));
}

uint32_t OAuth2DeviceFlow::getRefreshTokenExpiresInSeconds() const {
    if (!_hasTokens || _refreshToken[0] == '\0' || _refreshTokenExpiry == 0) return 0;
    uint32_t nowSec = static_cast<uint32_t>(time(NULL));
    if (nowSec >= _refreshTokenExpiry) return 0;
    return _refreshTokenExpiry - nowSec;
}

void OAuth2DeviceFlow::setState(AuthState s) {
    _state = s;
    if (_storage) _storage->putUint32(NS, "state", static_cast<uint32_t>(s));
}

// ── Start / Stop ───────────────────────────────────────────────────

void OAuth2DeviceFlow::start() {
    if (!_mutex) {
#ifdef OAUTH2_TESTING
        _mutex = reinterpret_cast<void*>(static_cast<intptr_t>(1));
#else
        _mutex = xSemaphoreCreateMutex();
#endif
    }
#ifndef OAUTH2_TESTING
    xSemaphoreTake(static_cast<SemaphoreHandle_t>(_mutex), portMAX_DELAY);
#endif
    if (_state == AUTH_POLLING || _state == AUTH_DISPLAYING_CODE || _state == AUTHENTICATED) {
        // If authenticated but no refresh token available, must restart device code flow.
        // If refresh token exists, the background task will refresh transparently.
        if (_state == AUTHENTICATED && (!_hasTokens || _refreshToken[0] == '\0')) {
#ifndef OAUTH2_TESTING
            ESP_LOGI(TAG, "Token expired/unavailable on startup, restarting device code flow");
#endif
            // Clear stale tokens directly (can't call clearTokens() — mutex already held)
            _accessToken[0] = '\0';
            _refreshToken[0] = '\0';
            _tokenExpiry = 0;
            _refreshTokenExpiry = 0;
            _hasTokens = false;
            if (_storage) {
                _storage->remove(NS, "access_token");
                _storage->remove(NS, "refresh_token");
                _storage->remove(NS, "token_expiry");
                _storage->remove(NS, "refresh_exp");
                _storage->putBool(NS, "has_tokens", false);
            }
            if (_config.issuer && _config.issuer[0]) {
                setState(AUTH_REQUESTING_CODE);
                _flowStartTime = nowMs();
            } else {
                setState(AUTH_IDLE);
            }
        }
        if (_pollingTaskHandle) {
#ifndef OAUTH2_TESTING
            xSemaphoreGive(static_cast<SemaphoreHandle_t>(_mutex));
            vTaskResume(static_cast<TaskHandle_t>(_pollingTaskHandle));
            ESP_LOGI(TAG, "Resumed polling task (state=%d)", _state);
#endif
        } else {
            // State restored from NVS but task was never created (e.g. boot with valid token)
#ifndef OAUTH2_TESTING
            int savedState = _state;
            xSemaphoreGive(static_cast<SemaphoreHandle_t>(_mutex));
            createPollingTask();
            ESP_LOGI(TAG, "Created polling task (state=%d)", savedState);
#endif
        }
        return;
    }
    // AUTH_IDLE or AUTH_ERROR — just ensure polling task exists, don't start device code flow.
    // Device code flow only starts when the user explicitly triggers authentication.
    _lastError[0] = '\0';
#ifndef OAUTH2_TESTING
    xSemaphoreGive(static_cast<SemaphoreHandle_t>(_mutex));
#endif
    if (!_pollingTaskHandle) {
#ifndef OAUTH2_TESTING
        xTaskCreatePinnedToCore(pollingTaskEntry, "oauth2_poll", 8192,
                                this, 2, reinterpret_cast<TaskHandle_t*>(&_pollingTaskHandle), 1);
        ESP_LOGI(TAG, "Created polling task (state=%d, idle)", _state);
#else
        pollingTaskLoop();
#endif
    }
}

void OAuth2DeviceFlow::requestAuth() {
    if (!_mutex) {
#ifdef OAUTH2_TESTING
        _mutex = reinterpret_cast<void*>(static_cast<intptr_t>(1));
#else
        _mutex = xSemaphoreCreateMutex();
#endif
    }
#ifndef OAUTH2_TESTING
    xSemaphoreTake(static_cast<SemaphoreHandle_t>(_mutex), portMAX_DELAY);
#endif
    // Clear any stale device code info from previous attempts
    _deviceCode[0] = '\0';
    _userCode[0] = '\0';
    _verificationUri[0] = '\0';
    _verificationUriComplete[0] = '\0';
    _deviceCodeExpiry = 0;
    if (_storage) {
        _storage->remove(NS, "device_code");
        _storage->remove(NS, "user_code");
        _storage->remove(NS, "ver_uri");
        _storage->remove(NS, "ver_uri_full");
    }
    setState(AUTH_REQUESTING_CODE);
    _lastError[0] = '\0';
    _flowStartTime = nowMs();
#ifndef OAUTH2_TESTING
    xSemaphoreGive(static_cast<SemaphoreHandle_t>(_mutex));
    if (_pollingTaskHandle) {
        vTaskResume(static_cast<TaskHandle_t>(_pollingTaskHandle));
    } else {
        xTaskCreatePinnedToCore(pollingTaskEntry, "oauth2_poll", 8192,
                                this, 2, reinterpret_cast<TaskHandle_t*>(&_pollingTaskHandle), 1);
    }
    ESP_LOGI(TAG, "User requested authentication — starting device code flow");
#endif
}

void OAuth2DeviceFlow::stop() {
#ifndef OAUTH2_TESTING
    xSemaphoreTake(static_cast<SemaphoreHandle_t>(_mutex), portMAX_DELAY);
#endif
    setState(AUTH_IDLE);
#ifndef OAUTH2_TESTING
    xSemaphoreGive(static_cast<SemaphoreHandle_t>(_mutex));
#endif
    if (_pollingTaskHandle) {
#ifndef OAUTH2_TESTING
        vTaskSuspend(static_cast<TaskHandle_t>(_pollingTaskHandle));
#endif
    }
}

// ── Storage persistence ────────────────────────────────────────────

void OAuth2DeviceFlow::saveTokens() {
    if (!_storage) return;
    _storage->putString(NS, "access_token", _accessToken);
    _storage->putString(NS, "refresh_token", _refreshToken);
    _storage->putUint32(NS, "token_expiry", _tokenExpiry);
    _storage->putUint32(NS, "refresh_exp", _refreshTokenExpiry);
    _storage->putBool(NS, "has_tokens", _hasTokens);
}

void OAuth2DeviceFlow::loadTokens() {
    if (!_storage) return;
    strlcpy(_accessToken, _storage->getString(NS, "access_token", ""), sizeof(_accessToken));
    strlcpy(_refreshToken, _storage->getString(NS, "refresh_token", ""), sizeof(_refreshToken));
    _tokenExpiry = _storage->getUint32(NS, "token_expiry", 0);
    _refreshTokenExpiry = _storage->getUint32(NS, "refresh_exp", 0);
    _hasTokens = _storage->getBool(NS, "has_tokens", false);
}

void OAuth2DeviceFlow::saveDeviceCodeInfo() {
    if (!_storage) return;
    _storage->putString(NS, "device_code", _deviceCode);
    _storage->putString(NS, "user_code", _userCode);
    _storage->putString(NS, "ver_uri", _verificationUri);
    _storage->putString(NS, "ver_uri_full", _verificationUriComplete);
    _storage->putUint32(NS, "poll_int", _pollInterval);
}

void OAuth2DeviceFlow::loadDeviceCodeInfo() {
    if (!_storage) return;
    strlcpy(_deviceCode, _storage->getString(NS, "device_code", ""), sizeof(_deviceCode));
    strlcpy(_userCode, _storage->getString(NS, "user_code", ""), sizeof(_userCode));
    strlcpy(_verificationUri, _storage->getString(NS, "ver_uri", ""), sizeof(_verificationUri));
    strlcpy(_verificationUriComplete, _storage->getString(NS, "ver_uri_full", ""), sizeof(_verificationUriComplete));
    _pollInterval = static_cast<uint16_t>(_storage->getUint32(NS, "poll_int", 5000));
}

void OAuth2DeviceFlow::loadSavedState() {
    if (!_storage) return;
    loadTokens();
    loadDeviceCodeInfo();

    // Copy each value into class-owned buffers — getString rotates shared static buffers
    strlcpy(_cfgIssuer, _storage->getString(NS, "issuer", ""), sizeof(_cfgIssuer));
    strlcpy(_cfgClientId, _storage->getString(NS, "client_id", ""), sizeof(_cfgClientId));
    strlcpy(_cfgScope, _storage->getString(NS, "scope", "openid offline_access"), sizeof(_cfgScope));
    _config.issuer = _cfgIssuer;
    _config.clientId = _cfgClientId;
    _config.scope = _cfgScope;
    _config.timeoutMs = _storage->getUint32(NS, "timeout_ms", 600000);
    _state = static_cast<AuthState>(_storage->getUint32(NS, "state", static_cast<uint32_t>(AUTH_IDLE)));

    // Parse JWT exp to get accurate token expiry
    if (_hasTokens && _accessToken[0] != '\0') {
        uint32_t jwtExp = parseJwtExp(_accessToken);
        if (jwtExp > 0) _tokenExpiry = jwtExp;
    }

    // Validate token state on boot — don't trust NVS blindly
    if (_state == AUTHENTICATED && _hasTokens && _accessToken[0] != '\0') {
        uint32_t nowSec = static_cast<uint32_t>(time(NULL));
        if (_tokenExpiry > 0 && nowSec >= _tokenExpiry) {
            // Access token expired — can we recover?
            if (_refreshToken[0] != '\0') {
                // Have refresh token → stay AUTHENTICATED, background task will refresh
#ifndef OAUTH2_TESTING
                ESP_LOGI(TAG, "Boot: access token expired, refresh token available");
#endif
            } else {
                // No refresh token → clear stale tokens, wait for user to authenticate
#ifndef OAUTH2_TESTING
                ESP_LOGI(TAG, "Boot: access token expired, no refresh token — waiting for user auth");
#endif
                _accessToken[0] = '\0';
                _tokenExpiry = 0;
                _refreshTokenExpiry = 0;
                _hasTokens = false;
                _storage->remove(NS, "access_token");
                _storage->remove(NS, "token_expiry");
                _storage->remove(NS, "refresh_exp");
                _storage->putBool(NS, "has_tokens", false);
                _state = AUTH_IDLE;
                _storage->putUint32(NS, "state", static_cast<uint32_t>(_state));
            }
        }
#ifndef OAUTH2_TESTING
        else if (_tokenExpiry > 0) {
            ESP_LOGI(TAG, "Boot: token valid for %lus",
                          _tokenExpiry - nowSec);
        }
#endif
    }
}

// ── Token management ───────────────────────────────────────────────

void OAuth2DeviceFlow::refreshToken() {
    if (_refreshToken[0] == '\0') {
        strlcpy(_lastError, "No refresh token", sizeof(_lastError));
        setState(AUTH_ERROR);
        return;
    }
    exchangeRefreshToken();
}

void OAuth2DeviceFlow::clearTokens() {
#ifndef OAUTH2_TESTING
    xSemaphoreTake(static_cast<SemaphoreHandle_t>(_mutex), portMAX_DELAY);
#endif
    _accessToken[0] = '\0';
    _refreshToken[0] = '\0';
    _tokenExpiry = 0;
    _refreshTokenExpiry = 0;
    _hasTokens = false;
    _deviceCode[0] = '\0';
    _userCode[0] = '\0';
    _verificationUri[0] = '\0';
    _verificationUriComplete[0] = '\0';
    _deviceCodeExpiry = 0;
    if (_storage) {
        _storage->remove(NS, "access_token");
        _storage->remove(NS, "refresh_token");
        _storage->remove(NS, "token_expiry");
        _storage->remove(NS, "refresh_exp");
        _storage->putBool(NS, "has_tokens", false);
        _storage->remove(NS, "device_code");
        _storage->remove(NS, "user_code");
        _storage->remove(NS, "ver_uri");
        _storage->remove(NS, "ver_uri_full");
    }
    setState(AUTH_IDLE);
#ifndef OAUTH2_TESTING
    xSemaphoreGive(static_cast<SemaphoreHandle_t>(_mutex));
#endif
}

void OAuth2DeviceFlow::clearConfig() {
#ifndef OAUTH2_TESTING
    xSemaphoreTake(static_cast<SemaphoreHandle_t>(_mutex), portMAX_DELAY);
#endif
    _config = {};
    _cfgIssuer[0] = '\0';
    _cfgClientId[0] = '\0';
    _cfgScope[0] = '\0';
    if (_storage) {
        _storage->remove(NS, "issuer");
        _storage->remove(NS, "client_id");
        _storage->remove(NS, "scope");
        _storage->remove(NS, "timeout_ms");
    }
#ifndef OAUTH2_TESTING
    xSemaphoreGive(static_cast<SemaphoreHandle_t>(_mutex));
#endif
}

// ── Background task ────────────────────────────────────────────────

void OAuth2DeviceFlow::pollingTaskEntry(void* param) {
    static_cast<OAuth2DeviceFlow*>(param)->pollingTaskLoop();
}

// Polling task stack in PSRAM: TLS token-refresh handshakes run in this task
// (HWM ~6KB of 8192). Frees 8KB of internal DRAM — writer-task precedent.
// The task is created at most once per boot (idle/suspend cycles reuse it),
// so a single static stack/TCB pair is safe.
bool OAuth2DeviceFlow::createPollingTask() {
#ifndef OAUTH2_TESTING
    if (!s_pollStack) {
        s_pollStack = (StackType_t *)heap_caps_malloc(OAUTH2_POLL_STACK_SIZE,
                                                      MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    }
    if (!s_pollStack) {
        ESP_LOGE(TAG, "oauth2_poll PSRAM stack allocation failed");
        return false;
    }
    _pollingTaskHandle = xTaskCreateStaticPinnedToCore(pollingTaskEntry, "oauth2_poll",
                                                       OAUTH2_POLL_STACK_SIZE, this, 2,
                                                       s_pollStack, &s_pollTCB, 1);
    return _pollingTaskHandle != NULL;
#else
    return false;  // test mode: no task is created
#endif
}

void OAuth2DeviceFlow::pollingTaskLoop() {
    for (;;) {
#ifndef OAUTH2_TESTING
        xSemaphoreTake(static_cast<SemaphoreHandle_t>(_mutex), portMAX_DELAY);
#endif
        switch (_state) {
            case AUTH_REQUESTING_CODE: requestDeviceCode(); break;
            case AUTH_DISPLAYING_CODE: setState(AUTH_POLLING); break;
            case AUTH_POLLING: {
                if (nowMs() - _flowStartTime > _config.timeoutMs ||
                    (_deviceCodeExpiry > 0 && nowMs() > _deviceCodeExpiry)) {
                    strlcpy(_lastError, "Timed out", sizeof(_lastError));
                    setState(AUTH_ERROR);
                    break;
                }
#ifndef OAUTH2_TESTING
                xSemaphoreGive(static_cast<SemaphoreHandle_t>(_mutex));
                vTaskDelay(pdMS_TO_TICKS(_pollInterval));
                xSemaphoreTake(static_cast<SemaphoreHandle_t>(_mutex), portMAX_DELAY);
#endif
                pollToken();
                break;
            }
            case AUTHENTICATED: {
                // _tokenExpiry is epoch seconds (from JWT exp claim or expires_in fallback)
                if (!_hasTokens) {
                    // Shouldn't happen — but guard against edge case
                    setState(AUTH_IDLE);
                    break;
                }
                if (_refreshToken[0] == '\0') {
                    // No refresh token — sleep until token expires, then wait for user re-auth
                    uint32_t nowSec = static_cast<uint32_t>(time(NULL));
                    uint32_t delayMs = 3600000;  // Default 1 hour
                    if (_tokenExpiry > 0 && _tokenExpiry > nowSec) {
                        delayMs = (_tokenExpiry - nowSec) * 1000;
#ifndef OAUTH2_TESTING
                        ESP_LOGI(TAG, "No refresh token, token expires in %lus",
                                     _tokenExpiry - nowSec);
#endif
                    } else {
                        // Token already expired — nothing to do, wait for dashboard re-auth
#ifndef OAUTH2_TESTING
                        ESP_LOGI(TAG, "Token expired, no refresh token — waiting for re-auth");
#endif
                        delayMs = 60000;  // Check again in 1 minute
                    }
#ifndef OAUTH2_TESTING
                    xSemaphoreGive(static_cast<SemaphoreHandle_t>(_mutex));
                    vTaskDelay(pdMS_TO_TICKS(delayMs));
                    xSemaphoreTake(static_cast<SemaphoreHandle_t>(_mutex), portMAX_DELAY);
#endif
                    break;
                }

                // Compute normal delay before checking retry — retry decision needs it
                uint32_t delayMs = 3600000;  // Default 1 hour
                {
                    uint32_t nowSec = static_cast<uint32_t>(time(NULL));
                    if (_tokenExpiry > nowSec) {
                        uint32_t remainingSec = _tokenExpiry - nowSec;
                        delayMs = (remainingSec / 2) * 1000;  // Wake at halfway
                        // Sanity check: if expiry is unreasonably far in the future,
                        // the stored token expiry is corrupted. Refresh in 30s.
                        if (remainingSec > 500) {
#ifndef OAUTH2_TESTING
                            ESP_LOGW(TAG, "Token expiry %lu is too far in future (%lu s) — refreshing in 30s",
                                     (unsigned long)_tokenExpiry, (unsigned long)remainingSec);
#endif
                            delayMs = 30000;
                        }
                    } else {
                        delayMs = 0;  // Already expired, refresh immediately
                    }
                }

                // Transient refresh failure: only retry if the normal delay is >= 30s.
                // If delay is already small, the token is near expiry — don't extend it;
                // let the access token run out and re-auth naturally.
                if (_refreshRetryMs > 0 && delayMs >= 30000) {
                    uint32_t retryMs = _refreshRetryMs;
                    _refreshRetryMs = 0;  // Consume it; next loop sees normal delay calc
#ifndef OAUTH2_TESTING
                    ESP_LOGI(TAG, "Transient refresh failure, sleeping %lu ms before retry", retryMs);
                    xSemaphoreGive(static_cast<SemaphoreHandle_t>(_mutex));
                    vTaskDelay(pdMS_TO_TICKS(retryMs));
                    xSemaphoreTake(static_cast<SemaphoreHandle_t>(_mutex), portMAX_DELAY);
#endif
                    // Fall through to attempt refresh immediately
                } else if (_refreshRetryMs > 0) {
                    // Delay was already small — don't retry, consume and let token expire
#ifndef OAUTH2_TESTING
                    ESP_LOGW(TAG, "Transient refresh failure but delay < 30s, not retrying");
#endif
                    _refreshRetryMs = 0;
                }

                // Sleep until halfway to expiry, then refresh
#ifndef OAUTH2_TESTING
                {
                    uint32_t nowSec = static_cast<uint32_t>(time(NULL));
                    if (_tokenExpiry > nowSec) {
                        uint32_t remainingSec = _tokenExpiry - nowSec;
                        ESP_LOGI(TAG, "Token valid for %lus, sleeping %lus before refresh",
                                     remainingSec, delayMs / 1000);
                    } else {
                        ESP_LOGI(TAG, "Token expired, refreshing now");
                    }
                }
                xSemaphoreGive(static_cast<SemaphoreHandle_t>(_mutex));
                vTaskDelay(pdMS_TO_TICKS(delayMs));
                xSemaphoreTake(static_cast<SemaphoreHandle_t>(_mutex), portMAX_DELAY);
                ESP_LOGI(TAG, "Background refresh starting");
                exchangeRefreshToken();
                if (_hasTokens) {
                    ESP_LOGI(TAG, "Background refresh succeeded");
                } else {
                    // Refresh failed — if transient, _refreshRetryMs is set and we retry in 60s;
                    // if fatal, we transition to AUTH_ERROR and loop will handle it
                    ESP_LOGW(TAG, "Refresh failed: %s", _lastError);
                }
                break;  // Loop back to re-evaluate state
#else
                return;
#endif
            }
            case AUTH_ERROR: {
                // Transient auth failure — attempt recovery with Fibonacci backoff.
                // The recovery delay table in minutes: 1,1,2,3,5,8,11,19,30,49, then 60.
                // After the 10th entry (49 min) recovery attempts repeat at 60-min intervals.
                static const uint32_t _recoveryDelaysMs[] = {
                    1 * 60 * 1000,   // attempt 0:  1 min
                    1 * 60 * 1000,   // attempt 1:  1 min
                    2 * 60 * 1000,   // attempt 2:  2 min
                    3 * 60 * 1000,   // attempt 3:  3 min
                    5 * 60 * 1000,   // attempt 4:  5 min
                    8 * 60 * 1000,   // attempt 5:  8 min
                    11 * 60 * 1000,  // attempt 6:  11 min
                    19 * 60 * 1000,  // attempt 7:  19 min
                    30 * 60 * 1000,  // attempt 8:  30 min
                    49 * 60 * 1000,  // attempt 9:  49 min
                };
                static constexpr size_t _recoveryNumDelayEntries =
                    sizeof(_recoveryDelaysMs) / sizeof(_recoveryDelaysMs[0]);
                static constexpr uint32_t _recoveryFinalDelayMs = 60 * 60 * 1000;  // 60 min steady-state

                if (_recoveryDelayMs == 0) {
                    // Arm delay on first entry this iteration
                    uint32_t delay = (_recoveryAttempt < _recoveryNumDelayEntries)
                                         ? _recoveryDelaysMs[_recoveryAttempt]
                                         : _recoveryFinalDelayMs;
                    _recoveryDelayMs = delay;
#ifndef OAUTH2_TESTING
                    ESP_LOGI(TAG, "AUTH_ERROR recovery: attempt %u, delay %lu ms", _recoveryAttempt, delay);
#endif
                } else {
                    // Delay already armed — this is a re-entry after the caller advanced mock time.
                    // Consume the delay and attempt refresh immediately (test mode only).
#ifndef OAUTH2_TESTING
                    xSemaphoreGive(static_cast<SemaphoreHandle_t>(_mutex));
                    vTaskDelay(pdMS_TO_TICKS(_recoveryDelayMs));
                    xSemaphoreTake(static_cast<SemaphoreHandle_t>(_mutex), portMAX_DELAY);
#endif
                    _recoveryDelayMs = 0;  // consumed
                    refreshToken();
                    if (_hasTokens) {
                        _recoveryAttempt = 0;
                        _recoveryDelayMs = 0;
#ifndef OAUTH2_TESTING
                        ESP_LOGI(TAG, "AUTH_ERROR recovery succeeded");
#endif
                        break;
                    }
                    if (_state == AUTH_PERMANENT_ERROR) {
                        _recoveryAttempt = 0;
                        _recoveryDelayMs = 0;
                        break;
                    }
                    _recoveryAttempt++;
                    break;
                }

                // Sleep then retry (non-test mode); test mode: return immediately so the
                // next pollOnce() call (after caller advances mock time) re-enters this
                // case with _recoveryDelayMs > 0 and attempts the refresh.
#ifndef OAUTH2_TESTING
                xSemaphoreGive(static_cast<SemaphoreHandle_t>(_mutex));
                vTaskDelay(pdMS_TO_TICKS(_recoveryDelayMs));
                xSemaphoreTake(static_cast<SemaphoreHandle_t>(_mutex), portMAX_DELAY);
#endif
                _recoveryDelayMs = 0;  // consumed
                refreshToken();
                if (_hasTokens) {
                    _recoveryAttempt = 0;
                    _recoveryDelayMs = 0;
#ifndef OAUTH2_TESTING
                    ESP_LOGI(TAG, "AUTH_ERROR recovery succeeded");
#endif
                    break;
                }
                if (_state == AUTH_PERMANENT_ERROR) {
                    _recoveryAttempt = 0;
                    _recoveryDelayMs = 0;
                    break;
                }
                _recoveryAttempt++;
                break;
            }
            case AUTH_PERMANENT_ERROR: {
                // Irreversible auth failure — idle indefinitely, require manual re-auth.
#ifndef OAUTH2_TESTING
                ESP_LOGI(TAG, "AUTH_PERMANENT_ERROR: waiting for manual re-auth");
                xSemaphoreGive(static_cast<SemaphoreHandle_t>(_mutex));
                vTaskDelay(pdMS_TO_TICKS(60000));
                xSemaphoreTake(static_cast<SemaphoreHandle_t>(_mutex), portMAX_DELAY);
#endif
                break;
            }
            default: break;
        }
#ifndef OAUTH2_TESTING
        xSemaphoreGive(static_cast<SemaphoreHandle_t>(_mutex));
        vTaskDelay(pdMS_TO_TICKS(100));
#else
        if (_state == AUTH_POLLING || _state == AUTHENTICATED ||
            _state == AUTH_ERROR || _state == AUTH_PERMANENT_ERROR || _state == AUTH_IDLE) return;
#endif
    }
}

// ── Device code request ────────────────────────────────────────────

void OAuth2DeviceFlow::requestDeviceCode() {
    char url[512];
    snprintf(url, sizeof(url), "%s/application/o/device/", _config.issuer);
    char body[512];
    snprintf(body, sizeof(body), "client_id=%s&scope=%s", _config.clientId, _config.scope);

#ifndef OAUTH2_TESTING
    ESP_LOGI(TAG, "Device code request: scope=%s", _config.scope);
#endif
    OAuth2HttpResponse resp = requestInternal("POST", url, nullptr, body);

#ifndef OAUTH2_TESTING
    ESP_LOGI(TAG, "Device code request: status=%d", resp.statusCode);
    char respBuf[512] = {};
    serializeJson(resp.body, respBuf, sizeof(respBuf));
    ESP_LOGI(TAG, "Response: %.400s", respBuf);
#endif

    if (resp.statusCode == 0) { strlcpy(_lastError, "Network error", sizeof(_lastError)); setState(AUTH_ERROR); return; }
    if (resp.statusCode != 200) { strlcpy(_lastError, "Device code request failed", sizeof(_lastError)); setState(AUTH_ERROR); return; }

    strlcpy(_deviceCode, resp.body["device_code"] | "", sizeof(_deviceCode));
    strlcpy(_userCode, resp.body["user_code"] | "", sizeof(_userCode));
    strlcpy(_verificationUri, resp.body["verification_uri"] | "", sizeof(_verificationUri));
    strlcpy(_verificationUriComplete, resp.body["verification_uri_complete"] | "", sizeof(_verificationUriComplete));
    int pollSec = resp.body["interval"] | 5; if (pollSec < 5) pollSec = 5; _pollInterval = static_cast<uint16_t>(pollSec) * 1000;
#ifndef OAUTH2_TESTING
    ESP_LOGI(TAG, "Poll interval: %dms (IdP: %ds)", _pollInterval, pollSec);
#endif
    int expires_in = resp.body["expires_in"] | 60;
    _deviceCodeExpiry = nowMs() + (expires_in * 1000);

    if (_deviceCode[0] == '\0' || _userCode[0] == '\0') {
        strlcpy(_lastError, "Invalid device code response", sizeof(_lastError));
        setState(AUTH_ERROR);
        return;
    }
    saveDeviceCodeInfo();
    setState(AUTH_DISPLAYING_CODE);
}

// ── Token polling ──────────────────────────────────────────────────

static void urlEncode(char* dest, size_t destLen, const char* src) {
    size_t j = 0;
    for (size_t i = 0; src[i] && j < destLen - 4; i++) {
        unsigned char c = (unsigned char)src[i];
        if (c == '-' || c == '_' || c == '.' || c == '~' ||
            (c >= 'A' && c <= 'Z') || (c >= 'a' && c <= 'z') || (c >= '0' && c <= '9')) {
            dest[j++] = c;
        } else {
            snprintf(dest + j, destLen - j, "%%%02X", c);
            j += 3;
        }
    }
    dest[j] = '\0';
}

void OAuth2DeviceFlow::pollToken() {
    char url[512];
    snprintf(url, sizeof(url), "%s/application/o/token/", _config.issuer);

    // URL-encode device_code — it contains special characters
    char encodedDeviceCode[512];
    urlEncode(encodedDeviceCode, sizeof(encodedDeviceCode), _deviceCode);

    char body[1536];
    snprintf(body, sizeof(body),
             "grant_type=urn%%3Aietf%%3Aparams%%3Aoauth%%3Agrant-type%%3Adevice_code"
             "&device_code=%s&client_id=%s", encodedDeviceCode, _config.clientId);

#ifndef OAUTH2_TESTING
    ESP_LOGI(TAG, "Token poll URL: %s", url);
    ESP_LOGI(TAG, "Token poll body: %.200s", body);
#endif

    OAuth2HttpResponse resp = requestInternal("POST", url, nullptr, body);

#ifndef OAUTH2_TESTING
    ESP_LOGI(TAG, "Token poll: status=%d", resp.statusCode);
    char respBuf[512] = {};
    serializeJson(resp.body, respBuf, sizeof(respBuf));
    ESP_LOGI(TAG, "Token response: %.400s", respBuf);
#endif

    if (resp.statusCode == 0) { strlcpy(_lastError, "Network error", sizeof(_lastError)); setState(AUTH_ERROR); return; }

    const char* error = resp.body["error"] | "";
    if (error[0] != '\0') {
        if (strcmp(error, "authorization_pending") == 0) return;
        if (strcmp(error, "slow_down") == 0) {
            _pollInterval += 5000;
            if (_storage) _storage->putUint32(NS, "poll_int", _pollInterval);
            return;
        }
        // Permanent failures: refresh token is invalid/revoked — no automatic recovery
        if (strcmp(error, "invalid_grant") == 0 ||
            strcmp(error, "token_revoked") == 0 ||
            strcmp(error, "invalid_token") == 0) {
            const char* errorDesc = resp.body["error_description"] | error;
            snprintf(_lastError, sizeof(_lastError), "%s: %s", error, errorDesc);
#ifndef OAUTH2_TESTING
            ESP_LOGW(TAG, "Permanent poll error %s — clearing tokens: %s", error, errorDesc);
#endif
            _hasTokens = false;
            _recoveryAttempt = 0;
            _recoveryDelayMs = 0;
            setState(AUTH_PERMANENT_ERROR);
            return;
        }
        // Transient errors — recoverable via re-auth
        strlcpy(_lastError, resp.body["error_description"] | error, sizeof(_lastError));
        setState(AUTH_ERROR);
        return;
    }

    const char* accessToken = resp.body["access_token"] | "";
    const char* refreshToken = resp.body["refresh_token"] | "";
    int expiresIn = resp.body["expires_in"] | 0;
    int refreshExpiresIn = resp.body["refresh_expires_in"] | 0;
    if (accessToken[0] == '\0') { strlcpy(_lastError, "No access token", sizeof(_lastError)); setState(AUTH_ERROR); return; }

    strlcpy(_accessToken, accessToken, sizeof(_accessToken));
    strlcpy(_refreshToken, refreshToken, sizeof(_refreshToken));

    // Validate JWT exp claim — prefer it over expires_in
    // Store as epoch seconds (not millis) to avoid uint32 overflow
    uint32_t jwtExp = parseJwtExp(accessToken);
    if (jwtExp > 0) {
        _tokenExpiry = jwtExp;
    } else {
        _tokenExpiry = static_cast<uint32_t>(time(NULL)) + expiresIn;
    }
    _refreshTokenExpiry = (refreshExpiresIn > 0)
        ? static_cast<uint32_t>(time(NULL)) + refreshExpiresIn : 0;
    _hasTokens = true;
#ifndef OAUTH2_TESTING
    if (_refreshToken[0] == '\0') {
        ESP_LOGI(TAG, "No refresh token in response — token will require re-auth on expiry");
    } else if (_refreshTokenExpiry > 0) {
        ESP_LOGI(TAG, "Refresh token received (expires in %ds)", refreshExpiresIn);
    } else {
        ESP_LOGI(TAG, "Refresh token received (no expiry)");
    }
#endif
    saveTokens();
    setState(AUTHENTICATED);
}

// ── Token refresh ──────────────────────────────────────────────────

void OAuth2DeviceFlow::exchangeRefreshToken() {
    char url[512];
    snprintf(url, sizeof(url), "%s/application/o/token/", _config.issuer);
    char body[1024];
    snprintf(body, sizeof(body), "grant_type=refresh_token&refresh_token=%s&client_id=%s",
             _refreshToken, _config.clientId);

#ifndef OAUTH2_TESTING
    ESP_LOGI(TAG, "Refreshing token via %s", url);
#endif

    while (true) {
        OAuth2HttpResponse resp = requestInternal("POST", url, nullptr, body);
#ifndef OAUTH2_TESTING
        // Always log the raw response body so we can see what the server actually sent
        char respBuf[1024] = {};
        serializeJson(resp.body, respBuf, sizeof(respBuf));
        ESP_LOGI(TAG, "Refresh response: status=%d body=%.900s", resp.statusCode, respBuf);
#endif

        // Transient failures: null body (status 200 but no access_token) or network error (status 0)
        // Retry with 60s backoff until the access token expires.
        bool nullBody = (resp.statusCode == 200 && resp.body["access_token"].isNull());
        if (resp.statusCode == 0 || nullBody) {
#ifndef OAUTH2_TESTING
            if (resp.statusCode == 0) {
                ESP_LOGW(TAG, "Token refresh network error — retrying in 60s");
            } else {
                ESP_LOGW(TAG, "Token refresh returned null body — retrying in 60s");
            }
#endif
            // Check if the access token has expired — if so, give up and clear tokens
            uint32_t nowSec = static_cast<uint32_t>(time(NULL));
            if (_tokenExpiry > 0 && nowSec >= _tokenExpiry) {
#ifndef OAUTH2_TESTING
                ESP_LOGW(TAG, "Access token expired, giving up on refresh");
#endif
                strlcpy(_lastError, nullBody ? "No token in refresh" : "Token refresh failed", sizeof(_lastError));
                _hasTokens = false;
                setState(AUTH_ERROR);
                return;
            }
            // Schedule retry in 60s — return early, no blocking
            _refreshRetryMs = 60000;
#ifndef OAUTH2_TESTING
            ESP_LOGW(TAG, "Token refresh returned null body — scheduling retry in 60s");
#endif
            return;
        }

        // Check for OAuth error responses — only non-200 statuses carry OAuth error codes.
        // Status 200 with no error field means success (handled below).
        const char* error = resp.body["error"] | "";
        if (resp.statusCode >= 400 && (
            strcmp(error, "invalid_grant") == 0 ||
            strcmp(error, "token_revoked") == 0 ||
            strcmp(error, "invalid_token") == 0)) {
            // Permanent failures — refresh token is invalid/revoked, no automatic recovery
            const char* errorDesc = resp.body["error_description"] | "";
            snprintf(_lastError, sizeof(_lastError), "%s: %s", error, errorDesc);
#ifndef OAUTH2_TESTING
            ESP_LOGW(TAG, "Permanent refresh error %s — clearing tokens: %s", error, errorDesc);
#endif
            _hasTokens = false;
            _recoveryAttempt = 0;
            _recoveryDelayMs = 0;
            setState(AUTH_PERMANENT_ERROR);
            return;
        }
        if (resp.statusCode >= 400 && strcmp(error, "token_expired") == 0) {
            // Transient: refresh token expired but may rotate — recoverable via retry.
            // _hasTokens stays true so exchangeRefreshToken() can be called again.
            const char* errorDesc = resp.body["error_description"] | "";
            snprintf(_lastError, sizeof(_lastError), "%s: %s", error, errorDesc);
#ifndef OAUTH2_TESTING
            ESP_LOGW(TAG, "Token expired — will retry: %s", errorDesc);
#endif
            setState(AUTH_ERROR);
            return;
        }

        // Any other non-200 response is transient — retry once per minute.
        if (resp.statusCode != 200) {
#ifndef OAUTH2_TESTING
            const char* errorDesc = resp.body["error_description"] | "";
            ESP_LOGW(TAG, "Token refresh HTTP %d, error=%s description=%s — retrying in 60s",
                     resp.statusCode, error, errorDesc);
#endif
            _refreshRetryMs = 60000;
            return;
        }

        // ── Token update (status 200, no error field) ──────────────
        const char* accessToken = resp.body["access_token"] | "";
        const char* newRefreshToken = resp.body["refresh_token"] | "";
        int expiresIn = resp.body["expires_in"] | 0;
        int refreshExpiresIn = resp.body["refresh_expires_in"] | 0;
#ifndef OAUTH2_TESTING
        ESP_LOGI(TAG, "Refresh token field in response: present=%d value_len=%d",
                 newRefreshToken[0] != '\0', (int)strlen(newRefreshToken));
#endif
        if (accessToken[0] == '\0') {
            // Guard for edge case where status 200 but no access_token despite nullBody being false
#ifndef OAUTH2_TESTING
            ESP_LOGW(TAG, "No access_token in refresh response — scheduling retry in 60s");
#endif
            uint32_t nowSec = static_cast<uint32_t>(time(NULL));
            if (_tokenExpiry > 0 && nowSec >= _tokenExpiry) {
                strlcpy(_lastError, "No token in refresh", sizeof(_lastError));
                _hasTokens = false;
                setState(AUTH_ERROR);
                return;
            }
            _refreshRetryMs = 60000;
            return;
        }

        strlcpy(_accessToken, accessToken, sizeof(_accessToken));
        if (newRefreshToken[0] != '\0') strlcpy(_refreshToken, newRefreshToken, sizeof(_refreshToken));

        // Validate JWT exp claim — prefer it over expires_in
        // Store as epoch seconds (not millis) to avoid uint32 overflow
        uint32_t jwtExp = parseJwtExp(accessToken);
        if (jwtExp > 0) {
            _tokenExpiry = jwtExp;
        } else {
            _tokenExpiry = static_cast<uint32_t>(time(NULL)) + expiresIn;
        }
        _refreshTokenExpiry = (refreshExpiresIn > 0)
            ? static_cast<uint32_t>(time(NULL)) + refreshExpiresIn : 0;
        _hasTokens = true;
#ifndef OAUTH2_TESTING
        uint32_t nowSec = static_cast<uint32_t>(time(NULL));
        uint32_t accessRemaining = _tokenExpiry > nowSec ? _tokenExpiry - nowSec : 0;
        uint32_t refreshRemaining = _refreshTokenExpiry > nowSec ? _refreshTokenExpiry - nowSec : 0;
        if (_refreshTokenExpiry > 0) {
            ESP_LOGI(TAG, "Token refreshed, access expires in %lus, refresh expires in %lus", accessRemaining, refreshRemaining);
        } else {
            ESP_LOGI(TAG, "Token refreshed, access expires in %lus", accessRemaining);
        }
#endif
        saveTokens();
        setState(AUTHENTICATED);
        return;
    }
}

// ── JWT exp claim parsing ──────────────────────────────────────────

static uint32_t parseJwtExp(const char* jwt) {
    // JWT format: header.payload.signature
    // Find the second '.' to isolate the payload
    const char* dot1 = strchr(jwt, '.');
    if (!dot1) return 0;
    const char* dot2 = strchr(dot1 + 1, '.');
    if (!dot2) return 0;

    // Base64url decode the payload
    const char* payloadB64 = dot1 + 1;
    int payloadB64Len = dot2 - payloadB64;

    // Base64url → base64: replace - with + and _ with /
    char* b64 = (char*)malloc(payloadB64Len + 4);
    if (!b64) return 0;
    memcpy(b64, payloadB64, payloadB64Len);
    b64[payloadB64Len] = '\0';
    for (int i = 0; i < payloadB64Len; i++) {
        if (b64[i] == '-') b64[i] = '+';
        else if (b64[i] == '_') b64[i] = '/';
    }
    // Add padding
    int pad = (4 - (payloadB64Len % 4)) % 4;
    for (int i = 0; i < pad; i++) b64[payloadB64Len + i] = '=';
    b64[payloadB64Len + pad] = '\0';

    // Decode
    int decodedLen = ((payloadB64Len + pad) * 3) / 4;
    uint8_t* decoded = (uint8_t*)malloc(decodedLen + 1);
    if (!decoded) { free(b64); return 0; }

    // Simple base64 decode
    static const char* tbl = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    int j = 0;
    for (int i = 0; i < payloadB64Len + pad; i += 4) {
        int a = strchr(tbl, b64[i]) - tbl;
        int b = strchr(tbl, b64[i+1]) - tbl;
        int c = (b64[i+2] == '=') ? 0 : (strchr(tbl, b64[i+2]) - tbl);
        int d = (b64[i+3] == '=') ? 0 : (strchr(tbl, b64[i+3]) - tbl);
        decoded[j++] = (a << 2) | (b >> 4);
        if (b64[i+2] != '=') decoded[j++] = ((b & 0xF) << 4) | (c >> 2);
        if (b64[i+3] != '=') decoded[j++] = ((c & 0x3) << 6) | d;
    }
    decoded[j] = '\0';
    free(b64);

    // Parse JSON to find "exp"
    JsonDocument doc;
    DeserializationError err = deserializeJson(doc, (const char*)decoded);
    free(decoded);
    if (err) return 0;

    uint32_t exp = doc["exp"] | 0U;
    return exp;
}

// Ensure token is valid — refresh if expired. Returns true if token available.
bool OAuth2DeviceFlow::ensureValidToken() {
    if (!_hasTokens || _accessToken[0] == '\0') return false;

    // Check stored expiry (epoch seconds)
    // Don't refresh here — the background polling task owns token lifecycle.
    return static_cast<uint32_t>(time(NULL)) < _tokenExpiry;
}

// ── esp_http_client proxy ──────────────────────────────────────────

void OAuth2DeviceFlow::setTransport(void* client) {
    _transport = client;
    _pendingStatus = 0;
}

int OAuth2DeviceFlow::open(int write_len) {
    _pendingStatus = 0;
#ifndef OAUTH2_TESTING
    auto client = static_cast<esp_http_client_handle_t>(_transport);
    if (client) {
        // Ensure token is valid before injecting
        ensureValidToken();

        if (_hasTokens && _accessToken[0] != '\0') {
            char authVal[2200];
            snprintf(authVal, sizeof(authVal), "Bearer %s", _accessToken);
            esp_http_client_set_header(client, "Authorization", authVal);
        }
        return esp_http_client_open(client, write_len);
    }
#endif
    return -1;
}

int OAuth2DeviceFlow::write(const void* data, int len) {
#ifndef OAUTH2_TESTING
    auto client = static_cast<esp_http_client_handle_t>(_transport);
    if (client) return esp_http_client_write(client, static_cast<const char*>(data), len);
#endif
    return -1;
}

int OAuth2DeviceFlow::fetch_headers() {
#ifndef OAUTH2_TESTING
    auto client = static_cast<esp_http_client_handle_t>(_transport);
    if (!client) return -1;
    esp_http_client_fetch_headers(client);
    int status = esp_http_client_get_status_code(client);

    if (status == 401) {
        // Don't refresh here — the background polling task owns token lifecycle.
        esp_http_client_close(client);
        _pendingStatus = -401;
        return -401;
    }
    return status;
#endif
    return -1;
}

int OAuth2DeviceFlow::get_status_code() {
    if (_pendingStatus != 0) return _pendingStatus;
#ifndef OAUTH2_TESTING
    auto client = static_cast<esp_http_client_handle_t>(_transport);
    if (client) return esp_http_client_get_status_code(client);
#endif
    return 0;
}

int OAuth2DeviceFlow::read(void* buf, int len) {
#ifndef OAUTH2_TESTING
    auto client = static_cast<esp_http_client_handle_t>(_transport);
    if (client) return esp_http_client_read(client, static_cast<char*>(buf), len);
#endif
    return -1;
}

void OAuth2DeviceFlow::close() {
    _pendingStatus = 0;
#ifndef OAUTH2_TESTING
    auto client = static_cast<esp_http_client_handle_t>(_transport);
    if (client) esp_http_client_close(client);
#endif
}

// ── One-shot convenience (internal use + auth server requests) ─────

OAuth2HttpResponse OAuth2DeviceFlow::doWithRetry(const char* method, const char* path,
                                                  const char* body) {
    OAuth2HttpResponse result;
    result.statusCode = 0;
    if (!_config.issuer || _config.issuer[0] == '\0') {
        strlcpy(_lastError, "Not configured", sizeof(_lastError));
        return result;
    }
    char url[512];
    snprintf(url, sizeof(url), "%s%s", _config.issuer, path);

    char authHeader[2200] = {};
    if (_hasTokens && _accessToken[0] != '\0')
        snprintf(authHeader, sizeof(authHeader), "Bearer %s", _accessToken);

    result = requestInternal(method, url, authHeader[0] ? authHeader : nullptr, body);

    // 401 on pass-through: return it to the caller (upload skips this chunk).
    // Don't refresh here — the background polling task owns token lifecycle.
    // Refreshing here races with the polling task and can clobber its state.
    return result;
}

OAuth2HttpResponse OAuth2DeviceFlow::get(const char* path) { return doWithRetry("GET", path, nullptr); }
OAuth2HttpResponse OAuth2DeviceFlow::post(const char* path, const char* body) { return doWithRetry("POST", path, body); }
OAuth2HttpResponse OAuth2DeviceFlow::put(const char* path, const char* body) { return doWithRetry("PUT", path, body); }
OAuth2HttpResponse OAuth2DeviceFlow::patch(const char* path, const char* body) { return doWithRetry("PATCH", path, body); }
OAuth2HttpResponse OAuth2DeviceFlow::del(const char* path) { return doWithRetry("DELETE", path, nullptr); }

// ── Internal HTTP (esp_http_client or test mock) ───────────────────

OAuth2HttpResponse OAuth2DeviceFlow::requestInternal(const char* method, const char* url,
                                                      const char* extraHeaders, const char* body) {
    OAuth2HttpResponse result;
    result.statusCode = 0;

#ifdef OAUTH2_TESTING
    if (mockHttpResponseReady) {
        result.statusCode = mockHttpStatus;
        if (mockHttpBody[0] != '\0') deserializeJson(result.body, mockHttpBody);
        mockHttpResponseReady = false;
    }
    return result;
#else
    // Retry once on empty-body bug: TLS read returns EAGAIN after HTTP headers are
    // received, leaving statusCode=200 with an empty body. Retrying gets a fresh TLS
    // connection and usually succeeds.
    for (int attempt = 0; attempt < 2; attempt++) {
        esp_http_client_method_t httpMethod = HTTP_METHOD_GET;
        if (strcmp(method, "POST") == 0) httpMethod = HTTP_METHOD_POST;
        else if (strcmp(method, "PUT") == 0) httpMethod = HTTP_METHOD_PUT;
        else if (strcmp(method, "PATCH") == 0) httpMethod = HTTP_METHOD_PATCH;
        else if (strcmp(method, "DELETE") == 0) httpMethod = HTTP_METHOD_DELETE;

        esp_http_client_config_t config = {};
        config.url = url;
        config.method = httpMethod;
        config.timeout_ms = 15000;
        config.buffer_size = 4096;
        config.crt_bundle_attach = esp_crt_bundle_attach;

        esp_http_client_handle_t client = esp_http_client_init(&config);
        if (!client) break;

        if (body && (httpMethod == HTTP_METHOD_POST || httpMethod == HTTP_METHOD_PUT || httpMethod == HTTP_METHOD_PATCH))
            esp_http_client_set_header(client, "Content-Type", "application/x-www-form-urlencoded");
        if (extraHeaders && extraHeaders[0] != '\0')
            esp_http_client_set_header(client, "Authorization", extraHeaders);

        esp_err_t err;
        if (body && (httpMethod == HTTP_METHOD_POST || httpMethod == HTTP_METHOD_PUT || httpMethod == HTTP_METHOD_PATCH)) {
            err = esp_http_client_open(client, strlen(body));
            if (err == ESP_OK) {
                esp_http_client_write(client, body, strlen(body));
                esp_http_client_fetch_headers(client);
                result.statusCode = esp_http_client_get_status_code(client);
            }
        } else {
            err = esp_http_client_open(client, 0);
            if (err == ESP_OK) {
                esp_http_client_fetch_headers(client);
                result.statusCode = esp_http_client_get_status_code(client);
            }
        }

        if (err == ESP_OK && result.statusCode > 0) {
            // Read response body — heap allocate to avoid stack overflow on FreeRTOS tasks
            char* buf = (char*)pvPortMalloc(4096);
            if (buf) {
                int totalRead = 0;
                while (totalRead < 4095) {
                    int n = esp_http_client_read(client, buf + totalRead, 4095 - totalRead);
                    if (n <= 0) break;
                    totalRead += n;
                }
                if (totalRead > 0) {
                    buf[totalRead] = '\0';
                    deserializeJson(result.body, buf);
#ifndef OAUTH2_TESTING
                    ESP_LOGI(TAG, "Read %d bytes of response", totalRead);
#endif
                }
                vPortFree(buf);
            }
        }

        esp_http_client_close(client);
        esp_http_client_cleanup(client);

        // Got a body — return it (even if body is an error JSON from the server)
        if (!result.body.isNull()) break;
        // Empty body despite valid status — retry once with a fresh connection.
        // On retry, log which attempt we're on so the failure is traceable.
        if (attempt == 0) {
#ifndef OAUTH2_TESTING
            ESP_LOGW(TAG, "requestInternal: empty body on attempt 1, retrying with fresh connection");
#endif
        }
    }

    return result;
#endif
}
