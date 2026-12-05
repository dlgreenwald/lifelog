/**
 * Apply Meilisearch `_matchesPosition` highlight locations to transcript
 * segments, using the same render rules as a direct page arrival.
 *
 * The search index stores each recording's transcript as a single string
 * built by ingest.py `_build_full_transcript`: segments with non-empty text
 * joined by a single space, each prefixed with its raw speaker label
 * ("SPEAKER_00: ..."). `_matchesPosition.text` offsets point into that
 * string, so translating them back is a matter of rebuilding the same
 * concatenation client-side and clipping each offset range to the segment
 * it overlaps.
 *
 * The raw labels are not the resolved names the dashboard normally shows
 * (recording detail overwrites `speaker` with the enrolled name) — the
 * server preserves the index-time label as `raw_speaker` for exactly this
 * purpose.
 */
import type { TranscriptSegment } from "@/types";

export type MatchRange = { start: number; length: number };

/** Merge sorted/overlapping ranges and clip to [0, textLength]. */
export function mergeRanges(
  ranges: MatchRange[],
  textLength: number,
): Array<{ start: number; end: number }> {
  const sorted = [...ranges].sort((a, b) => a.start - b.start);
  const merged: Array<{ start: number; end: number }> = [];
  for (const r of sorted) {
    const start = Math.max(0, r.start);
    const end = Math.min(r.start + r.length, textLength);
    if (end <= start) continue;
    const last = merged[merged.length - 1];
    if (last && start <= last.end) last.end = Math.max(last.end, end);
    else merged.push({ start, end });
  }
  return merged;
}

/** Wrap each range of `text` in [[hilite]]...[[/hilite]] markers. */
export function applyHilite(text: string, ranges: MatchRange[]): string {
  const merged = mergeRanges(ranges, text.length);
  if (!merged.length) return text;
  let out = "";
  let pos = 0;
  for (const { start, end } of merged) {
    out += text.slice(pos, start);
    out += `[[hilite]]${text.slice(start, end)}[[/hilite]]`;
    pos = end;
  }
  return out + text.slice(pos);
}

/**
 * Return the same segments with `text` carrying [[hilite]] markers for the
 * matched ranges, or the segments unchanged when there is nothing to
 * highlight. The mapping is positional — unmatched ranges are ignored, so
 * a stale index never breaks rendering.
 */
export function segmentsWithHilite(
  segments: TranscriptSegment[],
  matches: Record<string, MatchRange[]> | null,
  fieldKey = "text",
): TranscriptSegment[] {
  if (!matches) return segments;
  const docRanges = matches[fieldKey] ?? [];
  if (!docRanges.length) return segments;

  // Rebuild the indexed document: skip empty segments (the indexer does),
  // prefix with the raw speaker label, join with single spaces. Track each
  // segment's text span within the document.
  type Span = { start: number; end: number; idx: number };
  const spans: Span[] = [];
  let pos = 0;
  segments.forEach((seg, idx) => {
    const text = (seg.text ?? "").trim();
    if (!text) return;
    const rawSpeaker = seg.raw_speaker ?? seg.speaker ?? seg.name ?? "";
    const prefix = rawSpeaker ? `${rawSpeaker}: ` : "";
    if (spans.length > 0) pos += 1; // separator space between parts
    const start = pos + prefix.length;
    spans.push({ start, end: start + text.length, idx });
    pos += prefix.length + text.length;
  });
  if (!spans.length) return segments;

  const sorted = [...docRanges].sort((a, b) => a.start - b.start);
  const out = segments.map(seg => ({ ...seg }));
  let ri = 0;
  for (const span of spans) {
    while (
      ri < sorted.length &&
      sorted[ri].start + sorted[ri].length <= span.start
    ) {
      ri += 1;
    }
    const local: MatchRange[] = [];
    for (let j = ri; j < sorted.length; j += 1) {
      const range = sorted[j];
      const rangeEnd = range.start + range.length;
      if (range.start >= span.end) break;
      const lo = Math.max(range.start, span.start) - span.start;
      const hi = Math.min(rangeEnd, span.end) - span.start;
      if (hi > lo) local.push({ start: lo, length: hi - lo });
    }
    if (local.length) {
      const idx = span.idx;
      const trimmed = (out[idx].text ?? "").trim();
      out[idx].text = applyHilite(trimmed, local);
    }
  }
  return out;
}
