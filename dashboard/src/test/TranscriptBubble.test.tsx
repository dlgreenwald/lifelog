import { describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import TranscriptBubble from "../components/TranscriptBubble";
import type { TranscriptSegment } from "../types";

describe("TranscriptBubble", () => {
  const segments: TranscriptSegment[] = [
    { speaker: "Alice", text: "First message" },
    { speaker: "Alice", text: "Second message" },
    { speaker: "Bob", text: "Third message" },
    { speaker: "Alice", text: "Fourth message" },
    { speaker: "Alice", text: "Fifth message" },
    { speaker: "Alice", text: "Sixth message" },
  ];

  it("renders all segments (consecutive same-speaker merged into one bubble)", () => {
    render(<TranscriptBubble segments={segments} />);
    // Consecutive same-speaker utterances are joined into one bubble per group
    expect(screen.getAllByText(/First message Second message/).length).toBeGreaterThan(0);
    expect(screen.getAllByText(/Third message/).length).toBeGreaterThan(0);
    expect(screen.getAllByText(/Fourth message Fifth message Sixth message/).length).toBeGreaterThan(0);
  });

  it("shows speaker label once per group", () => {
    render(<TranscriptBubble segments={segments} />);
    // Alice has 2 groups (merged): [First+Second], [Fourth+Fifth+Sixth], Bob has 1
    const aliceLabels = screen.getAllByText("Alice");
    expect(aliceLabels).toHaveLength(2);
    expect(screen.getByText("Bob")).toBeInTheDocument();
  });

  it("uses speakerLabel prop to transform label", () => {
    render(
      <TranscriptBubble
        segments={[{ speaker: "X", text: "Hi" }]}
        speakerLabel={(n) => `Speaker: ${n}`}
      />
    );
    expect(screen.getByText("Speaker: X")).toBeInTheDocument();
  });

  it("handles single segment", () => {
    render(
      <TranscriptBubble segments={[{ speaker: "Solo", text: "Only one" }]} />
    );
    expect(screen.getByText("Only one")).toBeInTheDocument();
    expect(screen.getByText("Solo")).toBeInTheDocument();
  });

  it("handles unknown speaker", () => {
    render(<TranscriptBubble segments={[{ text: "No speaker info" }]} />);
    expect(screen.getByText("No speaker info")).toBeInTheDocument();
    expect(screen.getByText("Unknown")).toBeInTheDocument();
  });

  it("hides speaker labels when hideSpeakerLabels is true", () => {
    render(
      <TranscriptBubble
        segments={[
          { speaker: "Alice", text: "Hello" },
          { speaker: "Alice", text: "World" },
        ]}
        hideSpeakerLabels
      />
    );
    // Consecutive Alice segments are merged into one bubble
    expect(screen.getAllByText(/Hello World/).length).toBeGreaterThan(0);
    expect(screen.queryByText("Alice")).not.toBeInTheDocument();
  });

  describe("rename affordance", () => {
    const identified: TranscriptSegment[] = [
      { speaker: "Alice", speaker_id: 3, text: "First" },
      { speaker: "Bob", speaker_id: 4, text: "Second" },
    ];

    it("renders a rename button per non-self speaker and reports the clicked speaker", async () => {
      const user = userEvent.setup();
      const onRenameSpeaker = vi.fn();
      render(
        <TranscriptBubble segments={identified} onRenameSpeaker={onRenameSpeaker} />
      );

      await user.click(screen.getByRole("button", { name: "Rename speaker Alice" }));
      expect(onRenameSpeaker).toHaveBeenCalledWith({ name: "Alice", speakerId: 3 });

      await user.click(screen.getByRole("button", { name: "Rename speaker Bob" }));
      expect(onRenameSpeaker).toHaveBeenCalledWith({ name: "Bob", speakerId: 4 });
    });

    it("omits the rename button for self speakers", () => {
      render(
        <TranscriptBubble
          segments={identified}
          selfSpeakerIds={[4]}
          onRenameSpeaker={vi.fn()}
        />
      );
      expect(
        screen.queryByRole("button", { name: "Rename speaker Bob" })
      ).not.toBeInTheDocument();
      expect(
        screen.getByRole("button", { name: "Rename speaker Alice" })
      ).toBeInTheDocument();
    });

    it("omits the rename button when the speaker has no resolved id", () => {
      render(
        <TranscriptBubble
          segments={[{ speaker: "Alice", text: "Hi" }]}
          onRenameSpeaker={vi.fn()}
        />
      );
      expect(
        screen.queryByRole("button", { name: /Rename speaker/ })
      ).not.toBeInTheDocument();
    });

    it("omits the rename button without the callback", () => {
      render(<TranscriptBubble segments={identified} />);
      expect(
        screen.queryByRole("button", { name: /Rename speaker/ })
      ).not.toBeInTheDocument();
    });
  });
});
