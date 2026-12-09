import { useEffect, useRef, useState } from 'react';
import { api } from '../api/client';

const QUEUE_KEYS = ['summary_regen', 'daily_regen', 'transcription', 'upload', 'refinalize'] as const;

type QueueKey = (typeof QUEUE_KEYS)[number];

export interface QueueStatus {
  key: QueueKey;
  pending: number;
  assigned: number;
  completed_count: number;
  last_completed_at: string | null;
}

interface QueueStatusResponse {
  queues: QueueStatus[];
}

const LABELS: Record<QueueKey, string> = {
  summary_regen: 'Summary regen',
  daily_regen: 'Daily regen',
  transcription: 'Transcription',
  upload: 'Upload queue',
  refinalize: 'Refinalize backlog',
};

interface Tracker {
  maxSeen: number;
  lastCompleted: number | null;
  lastTs: number | null;
  rate: number | null; // items/min
}

interface QueueView {
  key: QueueKey;
  depth: number;
  maxSeen: number;
  rate: number | null;
  lastCompletedAt: string | null;
}

const POLL_MS = 5000;

function formatEta(depth: number, rate: number | null): string {
  if (depth <= 0) return 'idle';
  if (rate === null) return '—';
  if (rate <= 0) return 'stalled';
  const minutes = depth / rate;
  if (minutes < 1) return `~${Math.max(1, Math.round(minutes * 60))}s`;
  if (minutes < 60) return `~${Math.round(minutes)} min`;
  return `~${(minutes / 60).toFixed(1)} hr`;
}

function formatRelative(iso: string | null): string {
  if (!iso) return '—';
  const t = new Date(iso).getTime();
  if (Number.isNaN(t)) return '—';
  const diffMs = Date.now() - t;
  if (diffMs < 60_000) return 'just now';
  const minutes = Math.floor(diffMs / 60_000);
  if (minutes < 60) return `${minutes}m ago`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return `${hours}h ago`;
  return `${Math.floor(hours / 24)}d ago`;
}

export default function QueueStatusSection() {
  const [views, setViews] = useState<QueueView[] | null>(null);
  const trackersRef = useRef<Record<QueueKey, Tracker>>(
    Object.fromEntries(
      QUEUE_KEYS.map((key) => [key, { maxSeen: 0, lastCompleted: null, lastTs: null, rate: null }]),
    ) as Record<QueueKey, Tracker>,
  );

  useEffect(() => {
    let alive = true;

    async function poll() {
      if (document.hidden) return;
      let data: QueueStatusResponse;
      try {
        data = await api.getQueueStatus();
      } catch {
        return; // transient failure — keep last snapshot
      }
      if (!alive) return;

      const trackers = trackersRef.current;
      const now = Date.now();
      setViews(
        QUEUE_KEYS.map((key) => {
          const q = data.queues.find((item) => item.key === key);
          const t = trackers[key];
          const depth = (q?.pending ?? 0) + (q?.assigned ?? 0);
          if (depth > t.maxSeen) t.maxSeen = depth;
          const completed = q?.completed_count ?? 0;
          if (t.lastTs !== null && now > t.lastTs) {
            t.rate = (completed - (t.lastCompleted ?? 0)) / ((now - t.lastTs) / 60_000);
          }
          t.lastCompleted = completed;
          t.lastTs = now;
          return {
            key,
            depth,
            maxSeen: t.maxSeen,
            rate: t.rate,
            lastCompletedAt: q?.last_completed_at ?? null,
          };
        }),
      );
    }

    poll();
    const interval = setInterval(poll, POLL_MS);
    const onVisibility = () => {
      if (!document.hidden) poll();
    };
    document.addEventListener('visibilitychange', onVisibility);
    return () => {
      alive = false;
      clearInterval(interval);
      document.removeEventListener('visibilitychange', onVisibility);
    };
  }, []);

  if (!views) return null;

  return (
    <div className="space-y-2">
      <h3 className="text-sm font-medium">Queue status</h3>
      {views.map((v) => {
        const pct = v.maxSeen > 0 ? ((v.maxSeen - v.depth) / v.maxSeen) * 100 : 0;
        const stalled = v.depth > 0 && v.rate !== null && v.rate <= 0;
        return (
          <div key={v.key} className="space-y-1">
            <div className="flex items-baseline justify-between gap-2 text-xs">
              <span>{LABELS[v.key]}</span>
              <span className="text-muted-foreground">
                <span data-testid={`queue-rate-${v.key}`}>
                  {v.rate === null ? '—' : `${v.rate.toFixed(1)}/min`}
                </span>
                {' · '}
                <span data-testid={`queue-eta-${v.key}`} className={stalled ? 'text-destructive' : undefined}>
                  {formatEta(v.depth, v.rate)}
                </span>
                {' · '}
                <span data-testid={`queue-last-${v.key}`}>{formatRelative(v.lastCompletedAt)}</span>
              </span>
            </div>
            <div data-testid={`queue-bar-${v.key}`} className="h-2 overflow-hidden rounded bg-muted">
              <div className="h-full bg-primary" style={{ width: `${pct}%` }} />
            </div>
          </div>
        );
      })}
    </div>
  );
}
