import React from "react";
import { Pencil } from "lucide-react";
import { Bubble, BubbleContent, BubbleGroup } from "@/components/ui/bubble";
import type { TranscriptSegment } from "@/types";
import { rawTranscriptDebugEnabled } from "@/utils/debug";

interface TranscriptBubbleProps {
  segments: TranscriptSegment[];
  /** Hide speaker labels (used for live recordings). */
  hideSpeakerLabels?: boolean;
  /** Override speaker label display (shown outside the group). */
  speakerLabel?: (name: string) => string;
  /**
   * Speaker IDs marked as the owning user (is_self=true).
   * These bubbles are right-aligned and muted. Matching is by speaker_id
   * so speaker renames propagate automatically without re-identification.
   */
  selfSpeakerIds?: number[];
  /** Called when a speaker label is clicked (deep-links the participant search). */
  onSpeakerClick?: (name: string) => void;
  /**
   * Called when the user clicks a speaker's rename affordance. The affordance
   * renders only for non-self speakers with a resolved speaker_id.
   */
  onRenameSpeaker?: (speaker: { name: string; speakerId: number }) => void;
}

interface Group {
  name: string;
  /** Speaker ID of the group (from the first segment); undefined if not enrolled. */
  speaker_id?: number;
  /** Global indices into the original segments array. */
  indices: number[];
}

/**
 * Silence between two same-speaker turns that starts a new bubble, so
 * distinct comments separated by a pause don't render as one merged blob.
 */
const BUBBLE_GAP_THRESHOLD_S = 2.0;

/**
 * Group consecutive segments by speaker name, preserving order.
 * A same-speaker run also breaks when the silence between the previous
 * turn's end and the next turn's start exceeds BUBBLE_GAP_THRESHOLD_S
 * (only when both timestamps exist; search-highlight mode carries none
 * and keeps the old single-bubble behavior).
 */
function groupSegments(segments: TranscriptSegment[]): Group[] {
  const groups: Group[] = [];
  segments.forEach((seg, i) => {
    const name = seg.name ?? seg.speaker ?? "Unknown";
    const last = groups[groups.length - 1];
    const prev = i > 0 ? segments[i - 1] : undefined;
    const gapBreaks =
      prev !== undefined &&
      prev.end !== undefined &&
      seg.start !== undefined &&
      seg.start - prev.end > BUBBLE_GAP_THRESHOLD_S;
    if (last && last.name === name && !gapBreaks) {
      last.indices.push(i);
      // Carry speaker_id forward if not already set.
      if (last.speaker_id === undefined && seg.speaker_id !== undefined) {
        last.speaker_id = seg.speaker_id;
      }
    } else {
      groups.push({ name, speaker_id: seg.speaker_id, indices: [i] });
    }
  });
  return groups;
}

/**
 * Render a string containing [[hilite]]...[[/hilite]] markers as JSX.
 * Used for Meilisearch pre-rendered highlighted text.
 */
function renderFormatted(text: string): React.ReactNode {
  if (!text) return text;
  const parts = text.split(/(\[\[hilite\]\]|\[\[\/hilite\]\])/);
  if (parts.length === 1) return text;
  return (
    <>
      {parts.map((part, i) =>
        part === "[[hilite]]" ? null
        : part === "[[/hilite]]" ? null
        : parts[i - 1] === "[[hilite]]"
          ? <mark key={i} className="bg-yellow-200 dark:bg-yellow-700 rounded px-0.5">{part}</mark>
          : part
      )}
    </>
  );
}

const defaultLabel = (name: string) => name;

export default function TranscriptBubble({
  segments,
  hideSpeakerLabels,
  speakerLabel = defaultLabel,
  selfSpeakerIds = [],
  onSpeakerClick,
  onRenameSpeaker,
}: TranscriptBubbleProps) {
  const groups = groupSegments(segments);

  return (
    <div className="flex flex-col">
      {groups.map((group, gi) => {
        // A group continuing the previous group's speaker: label is shown
        // only on the first bubble of a speaker run, and the wrapper sits
        // closer to its predecessor.
        const isContinuation = gi > 0 && groups[gi - 1].name === group.name;
        // Match by speaker_id when available; falls back cleanly when
        // speaker_id is absent (pre-change or unresolved segments).
        const isSelf =
          group.speaker_id !== undefined
            ? selfSpeakerIds.includes(group.speaker_id)
            : false;

        return (
          <div
            key={gi}
            className={
              "flex flex-col gap-1 " +
              (isContinuation ? "mt-1" : gi > 0 ? "mt-4" : "")
            }
          >
            {/* Speaker label — only on the first bubble of a speaker run;
                right-aligned for self bubbles, left for others. */}
            {!hideSpeakerLabels && !isContinuation && (
              <div
                className={
                  "flex items-center gap-1 px-3 " + (isSelf ? "self-end" : "")
                }
              >
                <span
                  className={[
                    "text-xs font-medium text-muted-foreground",
                    onSpeakerClick
                      ? "cursor-pointer hover:text-foreground hover:underline"
                      : "",
                  ].join(" ")}
                  onClick={onSpeakerClick ? () => onSpeakerClick(group.name) : undefined}
                  title={
                    onSpeakerClick
                      ? `Search conversations with ${group.name}`
                      : undefined
                  }
                >
                  {speakerLabel(group.name)}
                </span>
                {onRenameSpeaker && group.speaker_id !== undefined && !isSelf && (
                  <button
                    type="button"
                    className="rounded p-0.5 text-muted-foreground hover:text-foreground"
                    aria-label={`Rename speaker ${group.name}`}
                    title={`Rename speaker ${group.name}`}
                    onClick={() =>
                      onRenameSpeaker({
                        name: group.name,
                        speakerId: group.speaker_id as number,
                      })
                    }
                  >
                    <Pencil size={11} strokeWidth={1.75} />
                  </button>
                )}
              </div>
            )}
            <BubbleGroup>
              <Bubble align={isSelf ? "end" : "start"} variant={isSelf ? "muted" : "default"}>
                <BubbleContent>
                  {group.indices.map((segIdx) => {
                    const seg = segments[segIdx];
                    const text = seg.text ?? "";
                    if (text.includes("[[hilite]]")) return renderFormatted(text);
                    // Debug affordance (feature-flagged): hover shows the
                    // pre-S1-mini transcript when cleanup changed the text.
                    const raw = seg.raw_text;
                    if (rawTranscriptDebugEnabled() && raw && raw !== text) {
                      return (
                        <React.Fragment key={segIdx}>
                          {segIdx > group.indices[0] ? " " : null}
                          <span
                            title={`S1-mini raw:\n${raw}\n\nCleaned:\n${text}`}
                            className="cursor-help underline decoration-dotted decoration-muted-foreground/50 underline-offset-4"
                          >
                            {text}
                          </span>
                        </React.Fragment>
                      );
                    }
                    return (
                      <React.Fragment key={segIdx}>
                        {segIdx > group.indices[0] ? " " : null}
                        {text}
                      </React.Fragment>
                    );
                  })}
                </BubbleContent>
              </Bubble>
            </BubbleGroup>
          </div>
        );
      })}
    </div>
  );
}
