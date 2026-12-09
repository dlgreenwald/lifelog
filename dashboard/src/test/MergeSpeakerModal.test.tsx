import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import MergeSpeakerModal from '../components/MergeSpeakerModal';
import { api } from '../api/client';
import type { SpeakerSummary } from '../types';

vi.mock('../api/client', () => ({
  api: {
    mergeSpeakers: vi.fn().mockResolvedValue({ ok: true, speaker_id: 1 }),
  },
}));

const mockApi = vi.mocked(api);
const user = userEvent.setup();

const TARGET: SpeakerSummary = {
  id: 1,
  name: 'Jennifer Greenwald',
  sample_count: 70, recording_count: 7,
  recording_id: null,
  is_self: false,
};

const OTHERS: SpeakerSummary[] = [
  { id: 2, name: 'Fiona Fletcher', sample_count: 61, recording_count: 65, recording_id: 4142, is_self: false },
  { id: 3, name: 'Fiona Fisher', sample_count: 4, recording_count: 3, recording_id: null, is_self: false },
  { id: 4, name: 'Me', sample_count: 900, recording_count: 400, recording_id: null, is_self: true },
  { id: 5, name: 'Zack Zephyr', sample_count: 1, recording_count: 3, recording_id: null, is_self: false },
];

function renderModal(props: { speakers?: SpeakerSummary[]; target?: SpeakerSummary | null } = {}) {
  const onMerged = vi.fn();
  const onOpenChange = vi.fn();
  render(
    <MergeSpeakerModal
      open
      onOpenChange={onOpenChange}
      target={props.target ?? TARGET}
      speakers={props.speakers ?? OTHERS}
      onMerged={onMerged}
    />,
  );
  return { onMerged, onOpenChange };
}

beforeEach(() => {
  vi.clearAllMocks();
});

describe('MergeSpeakerModal', () => {
  it('lists other speakers but excludes the target and self speakers', () => {
    renderModal();
    const list = screen.getByTestId('merge-candidates');
    expect(within(list).getByText('Fiona Fletcher')).toBeInTheDocument();
    expect(within(list).getByText('Fiona Fisher')).toBeInTheDocument();
    // Target is the merge destination, not a candidate
    expect(within(list).queryByText('Jennifer Greenwald')).not.toBeInTheDocument();
    // Self speaker is not selectable as a merge source
    expect(within(list).queryByText('Me')).not.toBeInTheDocument();
  });

  it('filters candidates by name (case-insensitive)', async () => {
    renderModal();
    await user.type(screen.getByLabelText('Filter speakers'), 'fiona');
    const list = screen.getByTestId('merge-candidates');
    expect(within(list).getByText('Fiona Fletcher')).toBeInTheDocument();
    expect(within(list).queryByText('Zack Zephyr')).not.toBeInTheDocument();
    await user.clear(screen.getByLabelText('Filter speakers'));
    await user.type(screen.getByLabelText('Filter speakers'), 'zzz');
    expect(within(list).getByText('No other speakers match.')).toBeInTheDocument();
  });

  it('keeps Merge disabled until at least one speaker is selected', async () => {
    renderModal();
    const mergeButton = screen.getByRole('button', { name: /Merge/ });
    expect(mergeButton).toBeDisabled();

    await user.click(screen.getByLabelText('Merge Fiona Fisher into Jennifer Greenwald'));
    expect(screen.getByRole('button', { name: 'Merge 1 speaker' })).toBeEnabled();

    await user.click(screen.getByLabelText('Merge Fiona Fletcher into Jennifer Greenwald'));
    expect(screen.getByRole('button', { name: 'Merge 2 speakers' })).toBeEnabled();
  });

  it('merges every selected source into the target, then closes and refreshes', async () => {
    const { onMerged, onOpenChange } = renderModal();

    await user.click(screen.getByLabelText('Merge Fiona Fletcher into Jennifer Greenwald'));
    await user.click(screen.getByLabelText('Merge Fiona Fisher into Jennifer Greenwald'));
    await user.click(screen.getByRole('button', { name: 'Merge 2 speakers' }));

    await waitFor(() => {
      expect(mockApi.mergeSpeakers).toHaveBeenCalledTimes(2);
    });
    expect(mockApi.mergeSpeakers).toHaveBeenNthCalledWith(1, 2, 1);
    expect(mockApi.mergeSpeakers).toHaveBeenNthCalledWith(2, 3, 1);
    await waitFor(() => {
      expect(onOpenChange).toHaveBeenCalledWith(false);
    });
    expect(onMerged).toHaveBeenCalled();
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  });

  it('stops on the first failed merge, keeps the dialog open, and still refreshes', async () => {
    mockApi.mergeSpeakers
      .mockRejectedValueOnce(new Error('502: speaker-id unavailable'))
      .mockResolvedValueOnce({ ok: true, speaker_id: 1 });
    const { onMerged, onOpenChange } = renderModal();

    await user.click(screen.getByLabelText('Merge Fiona Fletcher into Jennifer Greenwald'));
    await user.click(screen.getByLabelText('Merge Fiona Fisher into Jennifer Greenwald'));
    await user.click(screen.getByRole('button', { name: 'Merge 2 speakers' }));

    await waitFor(() => {
      expect(screen.getByRole('alert')).toHaveTextContent(
        "'Fiona Fletcher' could not be merged",
      );
    });
    expect(mockApi.mergeSpeakers).toHaveBeenCalledTimes(1);
    expect(onOpenChange).not.toHaveBeenCalledWith(false);
    // Partial progress still refreshes the table behind the dialog
    expect(onMerged).toHaveBeenCalled();
    // The failed source stays selectable for retry; the not-yet-attempted
    // one keeps its checked state.
    expect(
      screen.getByLabelText('Merge Fiona Fletcher into Jennifer Greenwald')
    ).not.toBeChecked();
    expect(
      screen.getByLabelText('Merge Fiona Fisher into Jennifer Greenwald')
    ).toBeChecked();
  });
});
