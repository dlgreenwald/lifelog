import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import RecordingDetail from '../components/RecordingDetail';
import { api } from '../api/client';
import type { Recording } from '../types';

vi.mock('../api/client', () => ({
  api: {
    getRecording: vi.fn(),
    getTodosForRecording: vi.fn().mockResolvedValue({ todos: [] }),
    getDecisionsForRecording: vi.fn().mockResolvedValue({ decisions: [] }),
    archiveDecision: vi.fn().mockResolvedValue({ ok: true }),
    deleteDecision: vi.fn().mockResolvedValue({ ok: true }),
    completeTodo: vi.fn().mockResolvedValue({ ok: true }),
    deleteTodo: vi.fn().mockResolvedValue({ ok: true }),
    fetchAudio: vi.fn().mockResolvedValue('blob:mock'),
    fetchPhoto: vi.fn().mockResolvedValue('blob:mock-photo'),
    getActiveRecording: vi.fn().mockResolvedValue(null),
    deleteRecording: vi.fn().mockResolvedValue({ ok: true }),
    reprocessRecording: vi.fn().mockResolvedValue({ ok: true }),
    updateRecordingCategory: vi.fn().mockResolvedValue({ ok: true }),
    renameSpeaker: vi.fn().mockResolvedValue({ ok: true, speaker_id: 3, name: 'Alice Cooper' }),
    getAllSpeakers: vi.fn().mockResolvedValue({ speakers: [] }),
  },
}));

const mockApi = vi.mocked(api);

const mockRecording: Recording = {
  id: 10,
  timestamp: '2024-01-15T10:30:00',
  summary: null,
  title: 'Discussed Q1 roadmap and assigned tasks.',
  long_summary: 'We reviewed Q1 status, assigned action items to each team member, and set timeline for the kickoff.',
  transcript: {
    segments: [
      { name: 'Alice', start: 0.0, end: 3.0, text: 'Let us plan Q1.' },
      { name: 'Bob', start: 3.0, end: 6.0, text: 'Sounds good.' },
    ],
  },
  todos: null,
  calendar: [{ event: 'Kickoff meeting', time: '2024-01-22 10:00', participants: 'All' }],
  notes: 'Q1 focus on reliability',
  conversation_changes: [],
  audio_filename: 'rec10.enc',
  decisions: null,
};

function renderDetail(id = '10') {
  return render(
    <MemoryRouter initialEntries={[`/recording/${id}`]}>
      <Routes>
        <Route path="/recording/:id" element={<RecordingDetail />} />
      </Routes>
    </MemoryRouter>
  );
}

beforeEach(() => {
  vi.clearAllMocks();
});

describe('RecordingDetail', () => {
  it('shows loading state initially', () => {
    mockApi.getRecording.mockReturnValue(new Promise(() => {}));

    renderDetail();

    expect(screen.getByText('Loading...')).toBeInTheDocument();
  });

  it('renders recording summary after load', async () => {
    mockApi.getRecording.mockResolvedValue(mockRecording);

    renderDetail();

    await waitFor(() => {
      expect(screen.getByText('Discussed Q1 roadmap and assigned tasks.')).toBeInTheDocument();
    });
  });

  it('renders speakers list', async () => {
    mockApi.getRecording.mockResolvedValue(mockRecording);

    renderDetail();

    // Transcript is open by default; content immediately visible
    await waitFor(() => {
      expect(screen.getByText(/Let us plan Q1/)).toBeInTheDocument();
      expect(screen.getByText(/Sounds good/)).toBeInTheDocument();
    });
  });

  it('renders Unknown speaker text in transcript', async () => {
    const withUnknown = {
      ...mockRecording,
      transcript: {
        segments: [
          ...(mockRecording.transcript?.segments ?? []),
          { name: 'Unknown', start: 6.0, end: 8.0, text: 'Mystery' },
        ],
      },
    };
    mockApi.getRecording.mockResolvedValue(withUnknown);

    renderDetail();

    // Transcript is open by default; Unknown segment immediately visible
    await waitFor(() => {
      expect(screen.getByText('Mystery')).toBeInTheDocument();
    });
  });

  it('renders TODOs section', async () => {
    mockApi.getRecording.mockResolvedValue(mockRecording);
    mockApi.getTodosForRecording.mockResolvedValue({
      todos: [
        {
          id: 1,
          task: 'Write proposal',
          owner: 'Alice',
          due: '2024-01-20',
          priority: 'high',
          completed: false,
          completed_at: null,
          recording_id: 10,
          recording_timestamp: '2024-01-15T10:30:00',
          created_at: '2024-01-15T10:30:00',
        },
      ],
    });

    renderDetail();

    await waitFor(() => {
      expect(screen.getByText('Write proposal')).toBeInTheDocument();
    });

    expect(screen.getByText('Write proposal').closest('li')).toHaveTextContent('Alice');
  });

  it('renders decisions section', async () => {
    mockApi.getRecording.mockResolvedValue(mockRecording);
    mockApi.getDecisionsForRecording.mockResolvedValue({
      decisions: [
        {
          id: 1,
          decision: 'Go with plan A',
          made_by: 'Alice',
          context: 'Discussed options',
          reason: null,
          archived: false,
          recording_id: 10,
          recording_timestamp: '2024-01-15T10:30:00',
          created_at: '2024-01-15T10:30:00',
        },
      ],
    });

    renderDetail();

    await waitFor(() => {
      expect(screen.getByText('Go with plan A')).toBeInTheDocument();
    });
  });

  it('renders audio player when speaker_segments exist', async () => {
    const withSegments = {
      ...mockRecording,
      speaker_segments: [
        { speaker: 'Alice', start: 0, end: 3, text: 'Let us plan Q1.', audio_filename: 'alice.enc' },
        { speaker: 'Bob', start: 3, end: 6, text: 'Sounds good.', audio_filename: 'bob.enc' },
      ],
    };
    mockApi.getRecording.mockResolvedValue(withSegments);

    renderDetail();

    await waitFor(() => {
      expect(screen.getByText('Audio')).toBeInTheDocument();
      expect(document.querySelector('audio')).toBeTruthy();
    });
  });

  it('does not render audio player when no speaker_segments', async () => {
    const noSegments = { ...mockRecording, speaker_segments: [] };
    mockApi.getRecording.mockResolvedValue(noSegments);

    renderDetail();

    await waitFor(() => {
      expect(screen.getByText('Discussed Q1 roadmap and assigned tasks.')).toBeInTheDocument();
    });

    expect(screen.queryByText('Audio')).not.toBeInTheDocument();
  });

  it('calls getRecording with route param id', async () => {
    mockApi.getRecording.mockResolvedValue(mockRecording);

    renderDetail('42');

    await waitFor(() => {
      expect(mockApi.getRecording).toHaveBeenCalledWith('42');
    });
  });

  it('renders active quick transcripts when speaker segments are empty', async () => {
    // Mock the recording returned by getActiveRecording
    const activeRecording = {
      ...mockRecording,
      id: 'active-1',
      transcript: { segments: [{ start: 0, end: 2, text: 'Quick transcript text' }] },
      audio_filename: null,
    };
    mockApi.getActiveRecording.mockResolvedValue(activeRecording);

    renderDetail('active-1');

    // Verify the collapsible trigger appears after recording loads
    await waitFor(() => {
      expect(screen.getByRole('button', { name: 'Transcript' })).toBeInTheDocument();
    });
  });

  it('hides speaker names and Label buttons during live recording', async () => {
    const activeRecording = {
      ...mockRecording,
      id: 'active-1',
      transcript: {
        segments: [
          { start: 0, end: 2, speaker: 'SPEAKER_00', text: 'Live transcript text' },
          { start: 2, end: 4, speaker: 'SPEAKER_01', text: 'More live text' },
        ],
      },
      audio_filename: null,
    };
    mockApi.getActiveRecording.mockResolvedValue(activeRecording);

    renderDetail('active-1');

    // Verify the collapsible trigger appears and speaker labels are hidden in the collapsed state
    await waitFor(() => {
      expect(screen.getByRole('button', { name: 'Transcript' })).toBeInTheDocument();
    });
    // Speaker names suppressed during live recording
    expect(screen.queryByText(/SPEAKER_00/)).not.toBeInTheDocument();
    expect(screen.queryByText(/SPEAKER_01/)).not.toBeInTheDocument();
    // Label button suppressed during live recording
    expect(screen.queryByRole('button', { name: 'Label' })).not.toBeInTheDocument();
  });

  it('does not render photos card when recording has no photos', async () => {
    mockApi.getRecording.mockResolvedValue(mockRecording);

    renderDetail();

    await waitFor(() => {
      expect(screen.getByText('Discussed Q1 roadmap and assigned tasks.')).toBeInTheDocument();
    });
    expect(document.querySelector('.photos-panel')).toBeNull();
  });

  it('renders photos card between notes and audio when recording has photos', async () => {
    const withPhotos = {
      ...mockRecording,
      photos: [
        { id: 1, uri: '/api/v1/photos/1', captured_at: '2024-01-15T10:31:00', content_type: 'image/jpeg' },
      ],
      speaker_segments: [{ speaker: 'Alice', start: 0, end: 3, text: 'Let us plan Q1.' }],
    };
    mockApi.getRecording.mockResolvedValue(withPhotos);
    // Speaker segments so the audio card also renders
    mockApi.fetchPhoto.mockResolvedValue('blob:mock-photo');

    renderDetail();

    await waitFor(() => {
      expect(screen.getByText('Photos')).toBeInTheDocument();
      expect(screen.getAllByRole('img').length).toBeGreaterThan(0);
    });
    const photosPanel = document.querySelector('.photos-panel');
    expect(photosPanel).not.toBeNull();
    // Card sits after the notes panel and before the audio card in the DOM
    const notesPanel = document.querySelector('.notes-panel');
    const audioCard = document.querySelector('.audio-player');
    expect(notesPanel).not.toBeNull();
    expect(audioCard).not.toBeNull();
    expect(photosPanel!.compareDocumentPosition(audioCard!) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(notesPanel!.compareDocumentPosition(audioCard!) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    // Notes precedes the photos card, which precedes the audio card
    expect(notesPanel!.compareDocumentPosition(photosPanel!) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });

  it('renames a speaker from the transcript affordance and refetches the recording', async () => {
    const withSpeakerIds = {
      ...mockRecording,
      transcript: {
        segments: [
          { name: 'Alice', speaker_id: 3, start: 0.0, end: 3.0, text: 'Let us plan Q1.' },
        ],
      },
    };
    mockApi.getRecording.mockResolvedValue(withSpeakerIds);
    mockApi.getAllSpeakers.mockResolvedValue({
      speakers: [
        { id: 3, name: 'Alice', sample_count: 1, recording_id: 10 },
        { id: 4, name: 'Bob Brown', sample_count: 1, recording_id: null },
      ],
    });
    const user = userEvent.setup();

    renderDetail();

    await screen.findByRole('button', { name: 'Rename speaker Alice' });
    await user.click(screen.getByRole('button', { name: 'Rename speaker Alice' }));

    expect(screen.getByText('Rename speaker')).toBeInTheDocument();
    const input = screen.getByLabelText('Speaker name');
    expect(input).toHaveValue('Alice');
    await user.clear(input);
    await user.type(input, 'Bob Brown');
    expect(screen.getByText(/Another speaker already has this name/)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Save' })).toBeEnabled();
    await user.clear(input);
    await user.type(input, 'Alice Cooper');
    expect(screen.queryByText(/Another speaker already has this name/)).not.toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Save' }));

    await waitFor(() => {
      expect(mockApi.renameSpeaker).toHaveBeenCalledWith(3, 'Alice Cooper');
    });
    // Recording refetched so the transcript labels pick up the new name
    await waitFor(() => {
      expect(mockApi.getRecording).toHaveBeenCalledTimes(2);
    });
  });
});
