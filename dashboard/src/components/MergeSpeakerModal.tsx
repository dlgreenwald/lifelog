import { useEffect, useMemo, useState } from "react";
import { api } from "@/api/client";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import type { SpeakerSummary } from "@/types";

interface MergeSpeakerModalProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  /** Surviving speaker — the merge target. */
  target: SpeakerSummary | null;
  /** All of the user's speakers; sources are picked from this list. */
  speakers: SpeakerSummary[];
  /** Called after the merges settle (even partially) so the list refreshes. */
  onMerged: () => void;
}

export default function MergeSpeakerModal({
  open,
  onOpenChange,
  target,
  speakers,
  onMerged,
}: MergeSpeakerModalProps) {
  const [query, setQuery] = useState("");
  const [selectedIds, setSelectedIds] = useState<number[]>([]);
  const [merging, setMerging] = useState(false);
  const [error, setError] = useState<string | null>(null);

  // Re-seed each time the dialog opens for a (possibly) different target.
  useEffect(() => {
    if (open) {
      setQuery("");
      setSelectedIds([]);
      setError(null);
    }
  }, [open, target?.id]);

  const candidates = useMemo(() => {
    const q = query.trim().toLowerCase();
    return speakers
      .filter(s => s.id !== target?.id && !s.is_self)
      .filter(s => !q || s.name.toLowerCase().includes(q))
      .sort((a, b) => b.sample_count - a.sample_count);
  }, [speakers, target, query]);

  const toggle = (id: number) => {
    setSelectedIds(prev =>
      prev.includes(id) ? prev.filter(x => x !== id) : [...prev, id],
    );
  };

  const handleMerge = async () => {
    if (!target || selectedIds.length === 0 || merging) return;
    setMerging(true);
    setError(null);
    let merged = 0;
    try {
      for (const sourceId of selectedIds) {
        try {
          await api.mergeSpeakers(sourceId, target.id);
          merged += 1;
        } catch (err) {
          const failedName =
            speakers.find(s => s.id === sourceId)?.name ?? `speaker ${sourceId}`;
          const done = merged > 0 ? `${merged} of ${selectedIds.length} merged. ` : "";
          setError(
            `${done}'${failedName}' could not be merged: ${
              err instanceof Error ? err.message : "unknown error"
            }`,
          );
          setSelectedIds(prev => prev.filter(id => id !== sourceId));
          return;
        }
      }
      onOpenChange(false);
    } finally {
      setMerging(false);
      // Partial progress is persisted server-side; let the parent refresh
      // either way so merged-away speakers disappear from the table.
      onMerged();
    }
  };

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="sm:max-w-md">
        <DialogHeader>
          <DialogTitle>Merge into {target?.name ?? ""}</DialogTitle>
          <DialogDescription>
            Pick one or more speakers to fold into{" "}
            <span className="font-medium">{target?.name}</span>. Their recordings,
            voiceprints, and labels move here; the merged speakers are removed.
            This cannot be undone.
          </DialogDescription>
        </DialogHeader>
        <Input
          value={query}
          onChange={e => setQuery(e.target.value)}
          placeholder="Filter speakers…"
          aria-label="Filter speakers"
          autoFocus
          disabled={merging}
        />
        <div data-testid="merge-candidates" className="max-h-64 overflow-y-auto rounded-md border border-input">
          {candidates.length === 0 ? (
            <p className="p-3 text-sm text-muted-foreground">
              No other speakers match.
            </p>
          ) : (
            candidates.map(s => (
              <label
                key={s.id}
                className="flex items-center gap-2 px-3 py-1.5 text-sm hover:bg-accent cursor-pointer"
              >
                <input
                  type="checkbox"
                  checked={selectedIds.includes(s.id)}
                  onChange={() => toggle(s.id)}
                  disabled={merging}
                  aria-label={`Merge ${s.name} into ${target?.name ?? ""}`}
                />
                <span className="flex-1">{s.name}</span>
                <span className="text-xs text-muted-foreground">
                  {s.recording_count} recordings
                </span>
              </label>
            ))
          )}
        </div>
        {error && (
          <p role="alert" className="text-sm text-destructive">
            {error}
          </p>
        )}
        <DialogFooter className="mt-2">
          <Button
            type="button"
            variant="outline"
            onClick={() => onOpenChange(false)}
            disabled={merging}
          >
            Cancel
          </Button>
          <Button
            type="button"
            variant="destructive"
            onClick={() => void handleMerge()}
            disabled={selectedIds.length === 0 || merging}
          >
            {merging
              ? "Merging…"
              : `Merge ${selectedIds.length || ""} speaker${
                  selectedIds.length === 1 ? "" : "s"
                }`}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
