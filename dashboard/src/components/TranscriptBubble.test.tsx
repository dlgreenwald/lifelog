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


describe("TranscriptBubble same-speaker bubble splitting on silence", () => {
  it("starts a new bubble when the gap between same-speaker turns exceeds 2s", () => {
    const { container } = render(
      <TranscriptBubble
        segments={[
          { start: 64.88, end: 66.72, text: "I can go down to leave so", name: "SPEAKER_00" },
          { start: 73.84, end: 76.72, text: "Your origin is Denmark", name: "SPEAKER_00" },
        ]}
      />,
    );
    expect(screen.getByText("I can go down to leave so")).toBeTruthy();
    expect(screen.getByText("Your origin is Denmark")).toBeTruthy();
    const bubbles = container.querySelectorAll('[data-slot="bubble-content"]');
    expect(bubbles.length).toBe(2);
  });

  it("keeps same-speaker turns in one bubble when the gap is under 2s", () => {
    const { container } = render(
      <TranscriptBubble
        segments={[
          { start: 64.88, end: 66.72, text: "I can go down to leave so", name: "SPEAKER_00" },
          { start: 67.02, end: 69.0, text: "Your origin is Denmark", name: "SPEAKER_00" },
        ]}
      />,
    );
    const bubbles = container.querySelectorAll('[data-slot="bubble-content"]');
    expect(bubbles.length).toBe(1);
  });

  it("does not break on missing timestamps (search-highlight mode)", () => {
    const { container } = render(
      <TranscriptBubble
        segments={[
          { text: "I can go down to leave so", name: "SPEAKER_00" },
          { text: "Your origin is Denmark", name: "SPEAKER_00" },
        ]}
      />,
    );
    const bubbles = container.querySelectorAll('[data-slot="bubble-content"]');
    expect(bubbles.length).toBe(1);
  });
});


describe("TranscriptBubble speaker-run label and spacing", () => {
  it("shows the speaker label only above the first bubble of a run", () => {
    render(
      <TranscriptBubble
        segments={[
          { start: 64.88, end: 66.72, text: "I can go down to leave so", name: "SPEAKER_00" },
          { start: 73.84, end: 76.72, text: "Your origin is Denmark", name: "SPEAKER_00" },
          { start: 80.0, end: 82.0, text: "Third comment", name: "SPEAKER_01" },
        ]}
      />,
    );
    expect(screen.getAllByText("SPEAKER_00").length).toBe(1);
    expect(screen.getAllByText("SPEAKER_01").length).toBe(1);
    expect(screen.getByText("Your origin is Denmark")).toBeTruthy();
  });

  it("renders continuation bubbles with the tight spacing class", () => {
    const { container } = render(
      <TranscriptBubble
        segments={[
          { start: 64.88, end: 66.72, text: "I can go down to leave so", name: "SPEAKER_00" },
          { start: 73.84, end: 76.72, text: "Your origin is Denmark", name: "SPEAKER_00" },
        ]}
      />,
    );
    const continuation = screen
      .getByText("Your origin is Denmark")
      .closest(".mt-1");
    expect(continuation).not.toBeNull();
    // The first bubble of the run has no top margin (nothing sits above it).
    const first = screen.getByText("I can go down to leave so").closest("div");
    expect(first?.className).not.toContain("mt-1");
    expect(first?.className).not.toContain("mt-4");
    void container;
  });

  it("hides labels entirely in live mode but keeps the tight spacing", () => {
    render(
      <TranscriptBubble
        hideSpeakerLabels
        segments={[
          { start: 64.88, end: 66.72, text: "First", name: "SPEAKER_00" },
          { start: 73.84, end: 76.72, text: "Second", name: "SPEAKER_00" },
        ]}
      />,
    );
    expect(screen.queryByText("SPEAKER_00")).toBeNull();
    expect(screen.getByText("Second").closest(".mt-1")).not.toBeNull();
  });
});
