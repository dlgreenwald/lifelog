import { useEffect, useState } from "react";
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

interface RenameSpeakerModalProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  /** Speaker row to rename (non-self speakers only). */
  speakerId: number;
  /** Name shown at click time; seeds the input when the dialog opens. */
  currentName: string;
  /** Called with the new name after a successful rename. */
  onRenamed: (name: string) => void;
}

export default function RenameSpeakerModal({
  open,
  onOpenChange,
  speakerId,
  currentName,
  onRenamed,
}: RenameSpeakerModalProps) {
  const [name, setName] = useState(currentName);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  // Re-seed the form each time the dialog opens for a (possibly) new speaker.
  useEffect(() => {
    if (open) {
      setName(currentName);
      setError(null);
    }
  }, [open, currentName]);

  const trimmed = name.trim();
  const unchanged = trimmed === currentName.trim();
  const canSave = trimmed.length > 0 && !unchanged && !saving;

  const handleSave = async () => {
    if (!canSave) return;
    setSaving(true);
    setError(null);
    try {
      await api.renameSpeaker(speakerId, trimmed);
      onOpenChange(false);
      onRenamed(trimmed);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to rename speaker.");
    } finally {
      setSaving(false);
    }
  };

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="sm:max-w-sm">
        <DialogHeader>
          <DialogTitle>Rename speaker</DialogTitle>
          <DialogDescription>
            The new name applies everywhere this speaker appears, including past
            recordings.
          </DialogDescription>
        </DialogHeader>
        <form
          onSubmit={(e) => {
            e.preventDefault();
            void handleSave();
          }}
        >
          <Input
            value={name}
            onChange={(e) => setName(e.target.value)}
            aria-label="Speaker name"
            autoFocus
            disabled={saving}
          />
          {error && (
            <p role="alert" className="mt-2 text-sm text-destructive">
              {error}
            </p>
          )}
          <DialogFooter className="mt-4">
            <Button
              type="button"
              variant="outline"
              onClick={() => onOpenChange(false)}
              disabled={saving}
            >
              Cancel
            </Button>
            <Button type="submit" disabled={!canSave}>
              {saving ? "Saving…" : "Save"}
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}
