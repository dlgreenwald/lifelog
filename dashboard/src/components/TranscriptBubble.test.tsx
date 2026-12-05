import { render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import TranscriptBubble from "./TranscriptBubble";
import type { TranscriptSegment } from "@/types";

const { rawTranscriptDebugEnabled } = vi.hoisted(() => ({
  rawTranscriptDebugEnabled: vi.fn(() => true),
}));
vi.mock("@/utils/debug", () => ({
  RAW_TRANSCRIPT_FLAG_KEY: "lifelog.debug.rawTranscript",
  rawTranscriptDebugEnabled,
}));

const RAW = "Please can I just give daddy fifty dollars on the fifty dollars?";
const CLEAN = "Please, can I just give $50 on the $50?";

function segments(raw?: string, text = CLEAN): TranscriptSegment[] {
  return [
    {
      start: 0,
      end: 5,
      text,
      name: "SPEAKER_00",
      ...(raw ? { raw_text: raw } : {}),
    },
  ];
}

beforeEach(() => {
  rawTranscriptDebugEnabled.mockReturnValue(true);
});

describe("TranscriptBubble raw-transcript debug tooltip", () => {
  it("shows raw vs cleaned in the title when cleanup changed the text", () => {
    render(<TranscriptBubble segments={segments(RAW)} />);
    const el = screen.getByText(CLEAN);
    expect(el.tagName).toBe("SPAN");
    const title = el.getAttribute("title");
    expect(title).toContain(RAW);
    expect(title).toContain(CLEAN);
    expect(title).toContain("S1-mini raw:");
  });

  it("renders plain text (no tooltip) when raw matches cleaned", () => {
    render(<TranscriptBubble segments={segments(CLEAN)} />);
    const el = screen.getByText(CLEAN);
    expect(el.getAttribute("title")).toBeNull();
  });

  it("renders plain text when raw_text is absent", () => {
    render(<TranscriptBubble segments={segments(undefined)} />);
    const el = screen.getByText(CLEAN);
    expect(el.getAttribute("title")).toBeNull();
  });

  it("renders plain text when the flag is disabled", () => {
    rawTranscriptDebugEnabled.mockReturnValue(false);
    render(<TranscriptBubble segments={segments(RAW)} />);
    const el = screen.getByText(CLEAN);
    expect(el.tagName).not.toBe("SPAN");
    expect(el.getAttribute("title")).toBeNull();
  });
});
