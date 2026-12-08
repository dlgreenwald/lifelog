import { useEffect, useState } from 'react';
import ReactMarkdown from 'react-markdown';
import remarkGfm from 'remark-gfm';
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
  DialogFooter,
} from '@/components/ui/dialog';
import { Button } from '@/components/ui/button';
import { api } from '../api/client';
import { formatDateLabel } from '../utils/format';
import { preprocessMarkdown, walkAndFormat } from './SummaryCard';

interface DailySummaryModalProps {
  /** Date key (YYYY-MM-DD) whose daily summary to show; null = closed. */
  date: string | null;
  onClose: () => void;
}

type StoredSummary = {
  daily_summary?: string | Record<string, string>;
  /** LLM-written 1-3 sentence topic overview (preferred for the tooltip). */
  short_summary?: string;
} | null;

/** Tooltip preview for a stored daily summary: the LLM short summary when
 * present, otherwise a collapse of the long summary. */
export function shortPreview(summary: StoredSummary): string {
  const short = summary?.short_summary;
  if (typeof short === 'string' && short.trim()) {
    return short.replace(/\s+/g, ' ').trim();
  }
  const ds = summary?.daily_summary;
  if (!ds) return 'No summary for this day.';
  const text =
    typeof ds === 'string'
      ? ds
      : Object.values(ds)
          .filter((v): v is string => typeof v === 'string')
          .join(' ');
  const clean = text.replace(/\s+/g, ' ').trim();
  return clean || 'No summary for this day.';
}

export default function DailySummaryModal({ date, onClose }: DailySummaryModalProps) {
  const [summary, setSummary] = useState<StoredSummary>(null);
  const [loading, setLoading] = useState(false);
  const [queued, setQueued] = useState(false);

  useEffect(() => {
    if (!date) return;
    let cancelled = false;
    setLoading(true);
    api
      .getDailySummary(date)
      .then((data) => {
        if (!cancelled) setSummary(data as StoredSummary);
      })
      .catch(() => {
        if (!cancelled) setSummary(null);
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [date]);

  const ds = summary?.daily_summary;
  const sections: [string, string][] =
    typeof ds === 'string'
      ? [['', ds]]
      : ds
        ? Object.entries(ds).filter(([, v]) => typeof v === 'string' && v.trim() !== '')
        : [];

  const handleRegenerate = async () => {
    if (!date) return;
    try {
      await api.regenerateDailySummary(date);
      // The worker regenerates at the end of its next poll (an LLM call,
      // takes a bit) — the fresh summary appears when the modal is reopened;
      // no point polling here for a row that is still the stale one.
      setQueued(true);
    } catch {
      setQueued(false);
    }
  };

  return (
    <Dialog open={!!date} onOpenChange={(open) => !open && onClose()}>
      <DialogContent className="sm:max-w-lg max-h-[80vh] overflow-y-auto">
        <DialogHeader>
          <DialogTitle>
            Daily summary — {date ? formatDateLabel(date) : ''}
          </DialogTitle>
        </DialogHeader>
        {loading ? (
          <p className="text-sm text-muted-foreground">Loading…</p>
        ) : sections.length === 0 ? (
          <p className="text-sm text-muted-foreground">No summary for this day.</p>
        ) : (
          <div className="daily-summary">
            {sections.map(([section, text]) => (
              <div key={section || '_'} className="mb-3">
                {section && <h3 className="text-sm font-semibold mb-1">{section}</h3>}
                <ReactMarkdown
                  remarkPlugins={[remarkGfm]}
                  components={{
                    p: ({ children }) => <p className="text-sm">{walkAndFormat(children)}</p>,
                    li: ({ children }) => <li className="text-sm">{walkAndFormat(children)}</li>,
                  }}
                >
                  {preprocessMarkdown(text)}
                </ReactMarkdown>
              </div>
            ))}
          </div>
        )}
        <DialogFooter>
          <Button variant="outline" size="sm" onClick={handleRegenerate} disabled={queued}>
            Regenerate
          </Button>
          {queued && (
            <p className="text-xs text-muted-foreground">
              Regeneration queued — it will be regenerated within a minute or two; reopen this
              dialog to see the fresh summary.
            </p>
          )}
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
