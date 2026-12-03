# ADR-0002: SD stall during photo capture

## Status

Accepted (v1)

## Context

The photo-capture feature (TOUCH1 triple-tap → OV2640 JPEG → SD save, `src/photo_task.cpp`)
writes ~200–400 KB to the SD card while holding `sdMutex` for the whole
open→write→flush→close sequence (the `write_file_to_sd_from_buf()` idiom,
`firmware-ota/src/writer.cpp:305-341`).

`sdMutex` guards all SD access on the device. The audio writer task (`writerTask`,
pri=5) takes the same mutex for every SD-tier flush and orphan cleanup. While the
photo task holds the lock, the writer blocks.

At the current SD SPI clock (10 MHz, `src/main.cpp` `setupSD()`), a 64 KB chunk takes
roughly 50–60 ms; a full JPEG save is therefore an estimated **100–300 ms** of
audio-path SD stall per capture.

## Decision

Accept the whole-file lock for v1:

- The camera save runs in `photoTask` (core 1, pri=2), strictly below the audio
  tasks (pri=5) — the stall only occurs while the lock is held, and the user
  triggered it deliberately with a triple-tap.
- The alternative — per-chunk lock/release (the `uploadFile()` pattern,
  `firmware-ota/src/upload.cpp:305-328`, 64 KB chunks with `sdTake()`/`sdGive()`
  around each read) — was considered and deferred. It re-opens the lock window per
  chunk and interleaves audio-path writes into the photo file's lifetime, adding
  failure modes for a stall that may not be observable.

## Revisit trigger

Rework to the per-chunk pattern if **measured** evidence shows:

- audible artifacts or dropped ring-buffer items during a capture (check taskman
  dashboard in dev builds + `logStats()` high-water marks), or
- `writerTask` buffer pressure (`mem_buf` near its 1 MB flush threshold) coinciding
  with captures.

## Notes

- The photo task always yields between chunks (`vTaskDelay(pdMS_TO_TICKS(1))`) so
  the stall is bounded by chunk size, and same-priority/lower tasks still run when
  the lock is not held.
- Photos never call `sdDirCacheAdd()` — they are invisible to the upload pipeline
  (separate `/photos/` tree; server/device upload is a later PR).
