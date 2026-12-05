import { describe, expect, it } from "vitest";
import {
  applyHilite,
  mergeRanges,
  segmentsWithHilite,
} from "./highlight";
import type { TranscriptSegment } from "@/types";
import type { MatchRange } from "./highlight";

describe("mergeRanges", () => {
  it("sorts, merges overlaps, and clips to the text length", () => {
    const ranges: MatchRange[] = [
      { start: 10, length: 5 },
      { start: 0, length: 4 },
      { start: 3, length: 10 },
      { start: 50, length: 20 },
    ];
    // textLength = 20 clips the trailing range entirely.
    expect(mergeRanges(ranges, 20)).toEqual([
      { start: 0, end: 15 },
    ]);
  });
});

describe("applyHilite", () => {
  it("wraps each range in markers", () => {
    expect(applyHilite("hello world", [{ start: 6, length: 5 }])).toBe(
      "hello [[hilite]]world[[/hilite]]",
    );
  });

  it("merges adjacent and overlapping ranges", () => {
    expect(
      applyHilite("abcdef", [
        { start: 0, length: 3 },
        { start: 2, length: 4 },
      ]),
    ).toBe("[[hilite]]abcdef[[/hilite]]");
  });
});

describe("segmentsWithHilite", () => {
  // Mirrors ingest.py _build_full_transcript:
  // "SPEAKER_00: So you just got a weaver. SPEAKER_00: I'll tell you."
  //  ^0          12                                38  ^50
  const segments: TranscriptSegment[] = [
    {
      start: 0,
      text: "So you just got a weaver.",
      speaker: "Dad",
      raw_speaker: "SPEAKER_00",
    },
    {
      start: 10,
      text: "I'll tell you.",
      speaker: "Dad",
      raw_speaker: "SPEAKER_00",
    },
  ];

  it("applies offsets to the right segment using raw_speaker prefixes", () => {
    const out = segmentsWithHilite(segments, {
      text: [{ start: 30, length: 6 }], // "weaver" in the doc string
    });
    expect(out[0].text).toBe("So you just got a [[hilite]]weaver[[/hilite]].");
    expect(out[1].text).toBe("I'll tell you.");
  });

  it("keeps other fields (name, speaker, raw_text) untouched", () => {
    const withRaw = [{ ...segments[0], raw_text: "raw words" }];
    const out = segmentsWithHilite(withRaw, {
      text: [{ start: 30, length: 6 }],
    });
    expect(out[0].raw_text).toBe("raw words");
    expect(out[0].speaker).toBe("Dad");
    expect(out[0].raw_speaker).toBe("SPEAKER_00");
  });

  it("clips a range that spans a segment boundary", () => {
    // Doc range covers "weaver. SPEAKER_00: I'll" (30..54): the tail of
    // segment 0 and the head of segment 1.
    const out = segmentsWithHilite(segments, {
      text: [{ start: 30, length: 24 }],
    });
    expect(out[0].text).toBe(
      "So you just got a [[hilite]]weaver.[[/hilite]]",
    );
    expect(out[1].text).toBe("[[hilite]]I'll[[/hilite]] tell you.");
  });

  it("skips empty segments when rebuilding the offset base", () => {
    const withEmpty: TranscriptSegment[] = [
      { start: 0, text: "First.", raw_speaker: "SPEAKER_00" },
      { start: 5, text: "", speaker: "SPEAKER_01" },
      { start: 10, text: "Second.", raw_speaker: "SPEAKER_01" },
    ];
    // Doc: "SPEAKER_00: First. SPEAKER_01: Second." — "Second" starts at 31.
    const out = segmentsWithHilite(withEmpty, {
      text: [{ start: 31, length: 6 }],
    });
    expect(out[2].text).toBe("[[hilite]]Second[[/hilite]].");
    expect(out[0].text).toBe("First.");
  });

  it("falls back to speaker/name when raw_speaker is absent", () => {
    const legacy: TranscriptSegment[] = [
      { start: 0, text: "Hello.", speaker: "SPEAKER_02" },
    ];
    // Doc prefix "SPEAKER_02: " = 12 chars; range hits "Hello".
    const out = segmentsWithHilite(legacy, {
      text: [{ start: 12, length: 5 }],
    });
    expect(out[0].text).toBe("[[hilite]]Hello[[/hilite]].");
  });

  it("returns segments unchanged when there are no text ranges", () => {
    const out = segmentsWithHilite(segments, { summary: [{ start: 0, length: 3 }] });
    expect(out[0].text).toBe("So you just got a weaver.");
  });

  it("returns segments unchanged when matches is null", () => {
    const out = segmentsWithHilite(segments, null);
    expect(out).toEqual(segments);
  });

  it("ignores stale offsets beyond the document", () => {
    const out = segmentsWithHilite(segments, {
      text: [{ start: 5000, length: 10 }],
    });
    expect(out[0].text).toBe("So you just got a weaver.");
  });
});
