import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import SpeakerLabel from '../components/SpeakerLabel';
import { api } from '../api/client';

vi.mock('../api/client', () => ({
  api: {
    getAllSpeakers: vi.fn(),
    renameSpeaker: vi.fn(),
    deleteSpeaker: vi.fn(),
    mergeSpeakers: vi.fn(),
    fetchAudio: vi.fn().mockResolvedValue('blob:http://localhost/mock-audio-url'),
  },
}));

const mockApi = vi.mocked(api);

const alice = { id: 1, name: 'Alice Ashford', sample_count: 2, recording_count: 7, recording_id: 5 };
const bob = { id: 2, name: 'Bob Brown', sample_count: 1, recording_count: 3, recording_id: null };

beforeEach(() => {
  vi.clearAllMocks();
  mockApi.getAllSpeakers.mockResolvedValue({ speakers: [alice, bob] });
});

describe('SpeakerLabel', () => {
  it('renders speaker names and recording counts', async () => {
    render(
      <MemoryRouter>
        <SpeakerLabel />
      </MemoryRouter>
    );

    await waitFor(() => {
      expect(screen.getByText('Alice Ashford')).toBeInTheDocument();
    });
    expect(screen.getByText('Bob Brown')).toBeInTheDocument();
    // Recordings column shows the attributed recording count (#210)
    expect(screen.getByText('7')).toBeInTheDocument();
    expect(screen.getByText('3')).toBeInTheDocument();
    expect(mockApi.getAllSpeakers).toHaveBeenCalled();
  });

  it('renders audio preview only for speakers with a recording, mounted on demand', async () => {
    const user = userEvent.setup();
    render(
      <MemoryRouter>
        <SpeakerLabel />
      </MemoryRouter>
    );

    // No <audio> elements until asked — ~900 media nodes made the page paint
    // take seconds (#210). A lightweight Play button stands in.
    await waitFor(() => {
      expect(screen.getByTestId('audio-play-1')).toBeInTheDocument();
    });
    expect(screen.queryByTestId('speaker-audio-1')).not.toBeInTheDocument();
    expect(screen.queryByTestId('audio-play-2')).not.toBeInTheDocument();

    await user.click(screen.getByTestId('audio-play-1'));
    const audio = screen.getByTestId('speaker-audio-1') as HTMLAudioElement;
    expect(audio.getAttribute('preload')).toBe('none');
    expect(screen.getByTestId('speaker-audio-1')).toBeInTheDocument();
  });

  it('renders rows incrementally with a show-more control', async () => {
    const user = userEvent.setup();
    const many = Array.from({ length: 160 }, (_, i) => ({
      id: i + 10,
      name: `Speaker ${String.fromCharCode(65 + (i % 26))}${i}`,
      sample_count: 1,
      recording_count: 1,
      recording_id: null,
      is_self: false,
    }));
    mockApi.getAllSpeakers.mockResolvedValue({ speakers: many });

    render(
      <MemoryRouter>
        <SpeakerLabel />
      </MemoryRouter>
    );

    await screen.findByText('Speaker A0');
    // 50-row initial slice (speaker rows; the show-more footer is separate)
    expect(
      document.querySelectorAll('tbody tr[data-testid^="speaker-"]').length
    ).toBe(50);
    expect(screen.getByTestId('show-more-speakers')).toHaveTextContent('110 remaining');

    await user.click(screen.getByTestId('show-more-speakers'));
    expect(
      document.querySelectorAll('tbody tr[data-testid^="speaker-"]').length
    ).toBe(150);
    await user.click(screen.getByTestId('show-more-speakers'));
    expect(screen.queryByTestId('show-more-speakers')).not.toBeInTheDocument();
  });

  it('merge button opens the merge modal for that speaker', async () => {
    const user = userEvent.setup();
    render(
      <MemoryRouter>
        <SpeakerLabel />
      </MemoryRouter>
    );

    await screen.findByText('Alice Ashford');
    await user.click(screen.getByTestId('merge-button-1'));

    expect(screen.getByText('Merge into Alice Ashford')).toBeInTheDocument();
    // Other speakers are candidates; the target is not
    expect(screen.getByLabelText('Merge Bob Brown into Alice Ashford')).toBeInTheDocument();
    expect(
      screen.queryByLabelText('Merge Alice Ashford into Alice Ashford')
    ).not.toBeInTheDocument();
  });

  it('rename flow calls renameSpeaker with the speaker id and new name', async () => {
    const user = userEvent.setup();
    mockApi.renameSpeaker.mockResolvedValue({ ok: true });
    render(
      <MemoryRouter>
        <SpeakerLabel />
      </MemoryRouter>
    );

    await waitFor(() => {
      expect(screen.getByText('Alice Ashford')).toBeInTheDocument();
    });
    await user.click(screen.getByTestId('rename-button-1'));
    const input = screen.getByTestId('rename-input-1');
    await user.clear(input);
    await user.type(input, 'Alicia Ashford');
    await user.click(screen.getByTestId('rename-save-1'));

    await waitFor(() => {
      expect(mockApi.renameSpeaker).toHaveBeenCalledWith(1, 'Alicia Ashford');
    });
    // refresh via a second getAllSpeakers call
    await waitFor(() => {
      expect(mockApi.getAllSpeakers).toHaveBeenCalledTimes(2);
    });
  });

  it('delete confirm calls deleteSpeaker and refreshes', async () => {
    const user = userEvent.setup();
    vi.spyOn(window, 'confirm').mockReturnValue(true);
    mockApi.deleteSpeaker.mockResolvedValue({ ok: true });
    render(
      <MemoryRouter>
        <SpeakerLabel />
      </MemoryRouter>
    );

    await waitFor(() => {
      expect(screen.getByText('Bob Brown')).toBeInTheDocument();
    });
    await user.click(screen.getByTestId('delete-button-2'));

    await waitFor(() => {
      expect(mockApi.deleteSpeaker).toHaveBeenCalledWith(2);
    });
    await waitFor(() => {
      expect(mockApi.getAllSpeakers).toHaveBeenCalledTimes(2);
    });
  });

  it('delete cancelled does not call deleteSpeaker', async () => {
    const user = userEvent.setup();
    vi.spyOn(window, 'confirm').mockReturnValue(false);
    render(
      <MemoryRouter>
        <SpeakerLabel />
      </MemoryRouter>
    );

    await waitFor(() => {
      expect(screen.getByText('Bob Brown')).toBeInTheDocument();
    });
    await user.click(screen.getByTestId('delete-button-2'));

    expect(mockApi.deleteSpeaker).not.toHaveBeenCalled();
  });

  it('shows empty state when no speakers', async () => {
    mockApi.getAllSpeakers.mockResolvedValue({ speakers: [] });
    render(
      <MemoryRouter>
        <SpeakerLabel />
      </MemoryRouter>
    );

    await waitFor(() => {
      expect(screen.getByText(/No speakers enrolled yet/)).toBeInTheDocument();
    });
  });
});
