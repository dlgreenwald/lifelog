import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, act } from '@testing-library/react';
import QueueStatusSection from '../components/QueueStatusSection';
import { api } from '../api/client';

vi.mock('../api/client', () => ({
  api: {
    getQueueStatus: vi.fn(),
  },
}));

const mockApi = vi.mocked(api);

type QueuePatch = {
  pending?: number;
  assigned?: number;
  completed_count?: number;
  last_completed_at?: string | null;
};

function queueResponse(overrides: Record<string, QueuePatch> = {}) {
  const base = {
    summary_regen: { key: 'summary_regen', pending: 0, assigned: 0, completed_count: 0, last_completed_at: null },
    daily_regen: { key: 'daily_regen', pending: 0, assigned: 0, completed_count: 0, last_completed_at: null },
    transcription: { key: 'transcription', pending: 0, assigned: 0, completed_count: 0, last_completed_at: null },
    upload: { key: 'upload', pending: 0, assigned: 0, completed_count: 0, last_completed_at: null },
    refinalize: { key: 'refinalize', pending: 0, assigned: 0, completed_count: 0, last_completed_at: null },
  };
  for (const [key, patch] of Object.entries(overrides)) {
    Object.assign(base[key as keyof typeof base], patch);
  }
  return { queues: Object.values(base) };
}

function setHidden(hidden: boolean) {
  Object.defineProperty(document, 'hidden', { value: hidden, configurable: true, writable: true });
}

async function flushPolls(ms: number) {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });
}

function barFill(key: string): HTMLElement {
  return document.querySelector(`[data-testid="queue-bar-${key}"] > div`) as HTMLElement;
}

describe('QueueStatusSection', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date('2026-12-09T10:10:00Z'));
    vi.clearAllMocks();
    setHidden(false);
  });

  afterEach(() => {
    setHidden(false);
    vi.useRealTimers();
  });

  it('renders all five queue rows in order', async () => {
    mockApi.getQueueStatus.mockResolvedValue(queueResponse());
    render(<QueueStatusSection />);
    await flushPolls(0);

    const labels = ['Summary regen', 'Daily regen', 'Transcription', 'Upload queue', 'Refinalize backlog'];
    labels.forEach((label) => expect(screen.getByText(label)).toBeInTheDocument());
    // Rows appear in contract order
    const texts = screen.getAllByText(/^(Summary regen|Daily regen|Transcription|Upload queue|Refinalize backlog)$/);
    expect(texts.map((el) => el.textContent)).toEqual(labels);
  });

  it('progress fill reflects completed fraction and grows as depth drops; maxSeen sticks', async () => {
    // depth 4 (3 pending + 1 assigned), maxSeen 4 → 0% fill
    mockApi.getQueueStatus.mockResolvedValueOnce(
      queueResponse({ summary_regen: { pending: 3, assigned: 1, completed_count: 5 } }),
    );
    const { unmount } = render(<QueueStatusSection />);
    await flushPolls(0);
    expect(barFill('summary_regen').style.width).toBe('0%');

    // depth drops to 2, maxSeen still 4 → 50% fill
    mockApi.getQueueStatus.mockResolvedValueOnce(
      queueResponse({ summary_regen: { pending: 1, assigned: 1, completed_count: 5 } }),
    );
    await flushPolls(5000);
    expect(barFill('summary_regen').style.width).toBe('50%');

    // depth jumps to 6 → maxSeen sticks forward to 6, fill resets to 0%
    mockApi.getQueueStatus.mockResolvedValueOnce(
      queueResponse({ summary_regen: { pending: 5, assigned: 1, completed_count: 5 } }),
    );
    await flushPolls(5000);
    expect(barFill('summary_regen').style.width).toBe('0%');

    // depth 3 against maxSeen 6 → 50% fill
    mockApi.getQueueStatus.mockResolvedValueOnce(
      queueResponse({ summary_regen: { pending: 2, assigned: 1, completed_count: 5 } }),
    );
    await flushPolls(5000);
    expect(barFill('summary_regen').style.width).toBe('50%');
    unmount();
  });

  it('computes rate from completed_count deltas between polls', async () => {
    mockApi.getQueueStatus.mockResolvedValueOnce(
      queueResponse({ transcription: { pending: 2, assigned: 0, completed_count: 10 } }),
    );
    const { unmount } = render(<QueueStatusSection />);
    await flushPolls(0);
    // First poll has no baseline → rate not computable
    expect(screen.getByTestId('queue-rate-transcription').textContent).toBe('—');

    // +2 completions in 5s → 24/min
    mockApi.getQueueStatus.mockResolvedValueOnce(
      queueResponse({ transcription: { pending: 2, assigned: 0, completed_count: 12 } }),
    );
    await flushPolls(5000);
    expect(screen.getByTestId('queue-rate-transcription').textContent).toBe('24.0/min');
    unmount();
  });

  it('shows stalled when depth > 0 and rate is zero', async () => {
    mockApi.getQueueStatus.mockResolvedValueOnce(
      queueResponse({ refinalize: { pending: 4, completed_count: 0 } }),
    );
    const { unmount } = render(<QueueStatusSection />);
    await flushPolls(0);
    expect(screen.queryByText('stalled')).not.toBeInTheDocument();

    // Same completed_count on second poll → rate 0 with depth 4
    mockApi.getQueueStatus.mockResolvedValueOnce(
      queueResponse({ refinalize: { pending: 4, completed_count: 0 } }),
    );
    await flushPolls(5000);
    const stalled = screen.getByTestId('queue-eta-refinalize');
    expect(stalled).toHaveTextContent('stalled');
    expect(stalled).toHaveClass('text-destructive');
    unmount();
  });

  it('shows idle when depth is 0', async () => {
    mockApi.getQueueStatus.mockResolvedValue(
      queueResponse({ daily_regen: { pending: 0, assigned: 0, completed_count: 3 } }),
    );
    const { unmount } = render(<QueueStatusSection />);
    await flushPolls(0);
    expect(screen.getByTestId('queue-eta-daily_regen').textContent).toBe('idle');
    // drained queue: full green "all clear" bar
    expect(barFill('daily_regen').style.width).toBe('100%');
    expect(barFill('daily_regen').className).toContain('bg-emerald-500');
    unmount();
  });

  it('resets the high-water mark after a drain, then re-grows on new work', async () => {
    // busy: depth 10 → drained: 0 → new small batch: depth 2
    mockApi.getQueueStatus.mockResolvedValueOnce(
      queueResponse({ summary_regen: { pending: 10, assigned: 0, completed_count: 0 } }),
    );
    mockApi.getQueueStatus.mockResolvedValueOnce(
      queueResponse({ summary_regen: { pending: 0, assigned: 0, completed_count: 10 } }),
    );
    mockApi.getQueueStatus.mockResolvedValueOnce(
      queueResponse({ summary_regen: { pending: 2, assigned: 0, completed_count: 10 } }),
    );
    const { unmount } = render(<QueueStatusSection />);

    await flushPolls(0);
    expect(barFill('summary_regen').style.width).toBe('0%'); // full queue

    await flushPolls(5000);
    expect(barFill('summary_regen').style.width).toBe('100%'); // drained
    expect(barFill('summary_regen').className).toContain('bg-emerald-500');

    await flushPolls(5000);
    // max reset to 0 by the drain; new max = 2 → fully caught up again
    expect(barFill('summary_regen').style.width).toBe('0%'); // depth 2 of max 2
    expect(barFill('summary_regen').className).not.toContain('bg-emerald-500');
    unmount();
  });

  it('shows last_completed_at as relative time', async () => {
    mockApi.getQueueStatus.mockResolvedValue(
      queueResponse({
        upload: { pending: 0, assigned: 0, completed_count: 1, last_completed_at: '2026-12-09T10:06:00Z' },
        refinalize: { pending: 1, completed_count: 0, last_completed_at: null },
      }),
    );
    const { unmount } = render(<QueueStatusSection />);
    await flushPolls(0);
    expect(screen.getByTestId('queue-last-upload').textContent).toBe('4m ago');
    expect(screen.getByTestId('queue-last-refinalize').textContent).toBe('—');
    unmount();
  });

  it('does not poll while document.hidden and resumes on visible', async () => {
    mockApi.getQueueStatus.mockResolvedValue(queueResponse());
    setHidden(true);
    render(<QueueStatusSection />);
    await flushPolls(20000);
    expect(mockApi.getQueueStatus).not.toHaveBeenCalled();

    setHidden(false);
    await act(async () => {
      document.dispatchEvent(new Event('visibilitychange'));
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(mockApi.getQueueStatus).toHaveBeenCalledTimes(1);
    // Polling resumes on the interval
    await flushPolls(10000);
    expect(mockApi.getQueueStatus).toHaveBeenCalledTimes(3);
  });
});
