import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import RenameSpeakerModal from '../components/RenameSpeakerModal';
import { api } from '../api/client';

vi.mock('../api/client', () => ({
  api: {
    renameSpeaker: vi.fn().mockResolvedValue({ ok: true, speaker_id: 7, name: 'Alice B' }),
  },
}));

const mockApi = vi.mocked(api);

const user = userEvent.setup();

function renderModal(props: {
  open?: boolean;
  currentName?: string;
  existingNames?: string[];
} = {}) {
  const onRenamed = vi.fn();
  const onOpenChange = vi.fn();
  render(
    <RenameSpeakerModal
      open={props.open ?? true}
      onOpenChange={onOpenChange}
      speakerId={7}
      currentName={props.currentName ?? 'Alice'}
      existingNames={props.existingNames}
      onRenamed={onRenamed}
    />,
  );
  return { onRenamed, onOpenChange };
}

beforeEach(() => {
  vi.clearAllMocks();
});

describe('RenameSpeakerModal', () => {
  it('seeds the input with the current name', () => {
    renderModal();
    expect(screen.getByLabelText('Speaker name')).toHaveValue('Alice');
  });

  it('keeps Save disabled until the name changes and is non-empty', async () => {
    renderModal();
    const save = screen.getByRole('button', { name: 'Save' });
    expect(save).toBeDisabled();

    const input = screen.getByLabelText('Speaker name');
    await user.type(input, ' B');
    expect(save).toBeEnabled();

    await user.clear(input);
    expect(save).toBeDisabled();
  });

  it('saves the trimmed name, closes, and reports the rename', async () => {
    const { onRenamed, onOpenChange } = renderModal();

    const input = screen.getByLabelText('Speaker name');
    await user.clear(input);
    await user.type(input, '  Alice B  ');
    await user.click(screen.getByRole('button', { name: 'Save' }));

    await waitFor(() => {
      expect(mockApi.renameSpeaker).toHaveBeenCalledWith(7, 'Alice B');
    });
    await waitFor(() => {
      expect(onOpenChange).toHaveBeenCalledWith(false);
    });
    expect(onRenamed).toHaveBeenCalledWith('Alice B');
  });

  it('shows an error and stays open when the API rejects', async () => {
    mockApi.renameSpeaker.mockRejectedValueOnce(new Error('Speaker not found'));
    const { onRenamed, onOpenChange } = renderModal();

    const input = screen.getByLabelText('Speaker name');
    await user.clear(input);
    await user.type(input, 'Alice B');
    await user.click(screen.getByRole('button', { name: 'Save' }));

    await waitFor(() => {
      expect(screen.getByRole('alert')).toHaveTextContent('Speaker not found');
    });
    expect(onOpenChange).not.toHaveBeenCalledWith(false);
    expect(onRenamed).not.toHaveBeenCalled();
  });

  it('does not save when nothing changed (unchanged name)', async () => {
    renderModal();
    // Save is disabled with the unchanged name; Enter on the form must not fire.
    await user.type(screen.getByLabelText('Speaker name'), '{enter}');
    expect(mockApi.renameSpeaker).not.toHaveBeenCalled();
  });

  it('shows no duplicate warning without existingNames', async () => {
    renderModal();
    await user.type(screen.getByLabelText('Speaker name'), ' B');
    expect(screen.queryByText(/Another speaker already has this name/)).not.toBeInTheDocument();
  });

  it('shows a duplicate warning for a conflicting name, case-insensitive', async () => {
    renderModal({ existingNames: ['Bob', 'Alice B'] });
    const input = screen.getByLabelText('Speaker name');
    await user.clear(input);
    await user.type(input, ' alice b');
    expect(screen.getByText(/Another speaker already has this name/)).toBeInTheDocument();
  });

  it('keeps Save enabled while the duplicate warning is shown', async () => {
    renderModal({ existingNames: ['Bob', 'Alice B'] });
    const input = screen.getByLabelText('Speaker name');
    await user.clear(input);
    await user.type(input, 'alice b');
    expect(screen.getByText(/Another speaker already has this name/)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Save' })).toBeEnabled();
  });

  it('does not warn when the typed name matches the current name', async () => {
    renderModal({ existingNames: ['Bob', 'Alice'] });
    const input = screen.getByLabelText('Speaker name');
    await user.clear(input);
    await user.type(input, ' alice ');
    expect(screen.queryByText(/Another speaker already has this name/)).not.toBeInTheDocument();
  });
});
