#pragma once
// Pure business logic for filename generation and extension matching.
// Zero Arduino dependencies.

#include <cstdint>
#include <cstdio>
#include <cstring>
#include <ctime>

// Generate a recording filename like "rec_00042.opus" or "rec_00042.wav".
inline void generateFilename(char* buf, size_t len, uint32_t index, bool isOpus) {
    snprintf(buf, len, "rec_%05lu.%s", (unsigned long)index, isOpus ? "opus" : "wav");
}

// "rec_<epoch>_<index>.opus" — epoch seconds + per-stream index
inline void generateFilenameUtc(char* buf, size_t len, time_t utc_epoch, uint32_t index, bool isOpus) {
    snprintf(buf, len, "rec_%ld_%lu.%s",
             (long)utc_epoch,
             (unsigned long)index,
             isOpus ? "opus" : "wav");
}

// Check if a filename has the expected extension.
inline bool uploadExtensionMatches(const char* filename, bool expectOpus) {
    const char* dot = strrchr(filename, '.');
    if (!dot) return false;
    return (expectOpus && strcmp(dot, ".opus") == 0) ||
           (!expectOpus && strcmp(dot, ".wav") == 0);
}

// ── Photo capture filenames ─────────────────────────────────────────
// "/photos/photo_<epoch>.jpg" when the wall clock is sane, else
// "/photos/photo_boot<millis>.jpg" (unsynced clock — such photos must not be
// uploaded until the clock has synced: the server derives the recording
// association from the capture timestamp).

#define PHOTO_EPOCH_FLOOR 1500000000L

inline time_t photoCapturedAtOrZero(time_t now) {
    return now > PHOTO_EPOCH_FLOOR ? now : 0;
}

inline void generatePhotoFilename(char* buf, size_t len, time_t captured_epoch, uint32_t bootMs) {
    if (captured_epoch > PHOTO_EPOCH_FLOOR) {
        snprintf(buf, len, "/photos/photo_%ld.jpg", (long)captured_epoch);
    } else {
        snprintf(buf, len, "/photos/photo_boot%lu.jpg", (unsigned long)bootMs);
    }
}

// Captured epoch parsed from a photo filename (full path or basename).
// Returns 0 for boot-relative names or anything unparseable.
inline time_t photoEpochFromFilename(const char* path) {
    const char* base = strrchr(path, '/');
    base = base ? base + 1 : path;
    if (strncmp(base, "photo_", 6) != 0) return 0;
    if (strncmp(base + 6, "boot", 4) == 0) return 0;
    long v = strtol(base + 6, nullptr, 10);
    return v > PHOTO_EPOCH_FLOOR ? (time_t)v : 0;
}

// Photos live under /photos/; recordings under /lifelog/.
inline bool isPhotoPath(const char* path) {
    return path && strncmp(path, "/photos/", 8) == 0;
}
