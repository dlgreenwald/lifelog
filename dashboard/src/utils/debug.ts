/**
 * Debug affordances behind feature flags.
 *
 * RAW_TRANSCRIPT tooltip: when enabled, hovering a transcript segment whose
 * S1-mini cleanup changed the text shows the pre-cleanup ("raw") transcript
 * in a native tooltip. Enabled by default while the transcription stack is
 * under evaluation; turn off with
 * `localStorage.setItem("lifelog.debug.rawTranscript", "false")`.
 */
export const RAW_TRANSCRIPT_FLAG_KEY = "lifelog.debug.rawTranscript";

export function rawTranscriptDebugEnabled(): boolean {
  if (typeof window === "undefined") return true;
  try {
    return window.localStorage?.getItem(RAW_TRANSCRIPT_FLAG_KEY) !== "false";
  } catch {
    // localStorage can be unavailable (privacy mode, jsdom) — default on.
    return true;
  }
}
