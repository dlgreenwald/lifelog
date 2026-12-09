import type { UserManager } from 'oidc-client-ts';

const API_BASE = '/api/v1';

/** Read a media file's playback duration via browser metadata (seconds).
 *  Resolves undefined when the browser can't determine it — the upload
 *  proceeds without duration_s in that case. */
function audioDuration(file: File): Promise<number | undefined> {
  const { promise, resolve } = Promise.withResolvers<number | undefined>();
  const url = URL.createObjectURL(file);
  const audio = new Audio();
  const done = (value: number | undefined) => {
    URL.revokeObjectURL(url);
    resolve(value);
  };
  audio.addEventListener('loadedmetadata', () => {
    const d = audio.duration;
    done(Number.isFinite(d) && d > 0 ? d : undefined);
  });
  audio.addEventListener('error', () => done(undefined));
  // Safety net: never block the upload on metadata
  setTimeout(() => done(undefined), 3000);
  audio.preload = 'metadata';
  audio.src = url;
  return promise;
}

let _getToken: (() => Promise<string | null>) | null = null;
let _userManager: UserManager | null = null;

export function setAuthProvider(tokenGetter: () => Promise<string | null>, userManager: UserManager) {
  _getToken = tokenGetter;
  _userManager = userManager;
}

async function fetchApi(path: string, options: RequestInit = {}) {
  const headers: Record<string, string> = {
    ...(options.headers as Record<string, string>),
  };

  if (_getToken) {
    const token = await _getToken();
    if (token) {
      headers['Authorization'] = `Bearer ${token}`;
    }
  }

  let response = await fetch(`${API_BASE}${path}`, { ...options, headers });

  // On 401 — try refresh token, then retry once
  if (response.status === 401 && _userManager) {
    try {
      const refreshed = await _userManager.signinSilent();
      if (refreshed?.access_token) {
        headers['Authorization'] = `Bearer ${refreshed.access_token}`;
        response = await fetch(`${API_BASE}${path}`, { ...options, headers });
      }
    } catch {
      _userManager.signinRedirect();
      return;
    }
  }

  if (!response.ok) {
    throw new Error(`API error: ${response.statusText}`);
  }

  return response.json();
}

export const api = {
  fetchAudio: async (path: string): Promise<string> => {
    const headers: Record<string, string> = {};
    if (_getToken) {
      const token = await _getToken();
      if (token) headers['Authorization'] = `Bearer ${token}`;
    }
    const resp = await fetch(`${API_BASE}${path}`, { headers });
    if (!resp.ok) throw new Error(`Audio fetch failed: ${resp.statusText}`);
    const blob = await resp.blob();
    return URL.createObjectURL(blob);
  },
  fetchPhoto: async (id: number): Promise<string> => {
    const headers: Record<string, string> = {};
    if (_getToken) {
      const token = await _getToken();
      if (token) headers['Authorization'] = `Bearer ${token}`;
    }
    const resp = await fetch(`${API_BASE}/photos/${id}`, { headers });
    if (!resp.ok) throw new Error(`Photo fetch failed: ${resp.statusText}`);
    const blob = await resp.blob();
    return URL.createObjectURL(blob);
  },
  uploadPhoto: async (file: File, capturedAt?: number): Promise<{ photo_id: number; duplicate?: boolean }> => {
    const formData = new FormData();
    formData.append('file', file);
    if (capturedAt !== undefined) {
      formData.append('captured_at', String(capturedAt));
    }
    // Omit Content-Type so the browser sets the multipart boundary.
    const headers: Record<string, string> = {};
    if (_getToken) {
      const token = await _getToken();
      if (token) headers['Authorization'] = `Bearer ${token}`;
    }
    const response = await fetch(`${API_BASE}/photos`, {
      method: 'POST',
      headers,
      body: formData,
    });
    if (!response.ok) {
      throw new Error(`Photo upload failed: ${response.statusText}`);
    }
    return response.json();
  },
  getCalendar: (year: number, month: number) =>
    fetchApi(`/dashboard/calendar/${year}/${month}`),
  getRecordings: (date: string, category?: string) =>
    fetchApi(`/dashboard/recordings/${date}${category ? `?category=${category}` : ''}`),
  getRecording: (id: string) => fetchApi(`/dashboard/recording/${id}`),
  getTodos: () => fetchApi('/dashboard/todos'),
  getTodosForDate: (date: string) => fetchApi(`/dashboard/todos/${date}`),
  getTodosForRecording: (recordingId: string) =>
    fetchApi(`/dashboard/recording/${recordingId}/todos`),
  completeTodo: (todoId: number, completed: boolean) =>
    fetchApi(`/dashboard/todos/${todoId}/complete`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ completed }),
    }),
  deleteTodo: (todoId: number) =>
    fetchApi(`/dashboard/todos/${todoId}`, { method: 'DELETE' }),
  createTodo: (data: { task: string; owner?: string; due?: string; priority?: string; recording_id?: number }) =>
    fetchApi('/dashboard/todos', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(data),
    }),
  getDecisions: (includeArchived = false) =>
    fetchApi(`/dashboard/decisions?include_archived=${includeArchived}`),
  getDecisionsForRecording: (recordingId: string) =>
    fetchApi(`/dashboard/recording/${recordingId}/decisions`),
  archiveDecision: (decisionId: number, archived: boolean) =>
    fetchApi(`/dashboard/decisions/${decisionId}/archive`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ archived }),
    }),
  deleteDecision: (decisionId: number) =>
    fetchApi(`/dashboard/decisions/${decisionId}`, { method: 'DELETE' }),
  createDecision: (data: { decision: string; made_by?: string; context?: string; reason?: string; recording_id?: number }) =>
    fetchApi('/dashboard/decisions', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(data),
    }),
  getUnknownSpeakers: () => fetchApi('/dashboard/unknown-speakers'),
  getAllSpeakers: () => fetchApi('/dashboard/speakers/all'),
  deleteRecording: (id: string) =>
    fetchApi(`/dashboard/recording/${id}`, { method: 'DELETE' }),
  reprocessRecording: (id: string) =>
    fetchApi(`/dashboard/recording/${id}/reprocess`, { method: 'POST' }),
  reidentifyRecording: (id: string) =>
    fetchApi(`/dashboard/recording/${id}/reidentify-speakers`, { method: 'POST' }),
  updateRecordingCategory: (id: string, category: string) =>
    fetchApi(`/dashboard/recording/${id}/category`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ category }),
    }),
  updateRecordingNotes: (id: string, notes: string) =>
    fetchApi(`/dashboard/recording/${id}/notes`, {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ notes }),
    }),

  updateRecordingSummary: (id: string, summary: string) =>
    fetchApi(`/dashboard/recording/${id}/summary`, {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ summary }),
    }),
  getDailySummary: (date: string) => fetchApi(`/dashboard/daily-summary/${date}`),
  regenerateDailySummary: (date: string) =>
    fetchApi(`/dashboard/daily-summary/${date}/regenerate`, { method: 'POST' }),
  getActiveRecording: () => fetchApi('/dashboard/active-recording'),
  endSession: (sessionId: number) =>
    fetchApi(`/dashboard/sessions/${sessionId}/end`, { method: 'POST' }),
  renameSpeaker: (speakerId: number, name: string) =>
    fetchApi('/speakers/rename', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ speaker_id: speakerId, name }),
    }),
  mergeSpeakers: (sourceId: number, targetId: number) =>
    fetchApi('/speakers/merge', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ source_id: sourceId, target_id: targetId }),
    }),
  deleteSpeaker: (id: number) =>
    fetchApi(`/speakers/${id}`, { method: 'DELETE' }),
  markAsSelf: (id: number) =>
    fetchApi(`/speakers/${id}/mark-as-self`, { method: 'POST' }),
  unmarkAsSelf: (id: number) =>
    fetchApi(`/speakers/${id}/mark-as-self`, { method: 'DELETE' }),
  getSettings: () => fetchApi('/dashboard/settings'),
  getQueueStatus: () => fetchApi('/dashboard/queue-status'),
  saveSettings: (data: {
    language: string;
    llm_context: string;
    timezone: string;
    start_of_week: string;
  }) =>
    fetchApi('/dashboard/settings', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(data),
    }),
  search: (params: {
    q: string;
    kind?: string;
    status?: string;
    speaker?: string;
    date_from?: string;
    date_to?: string;
    participants?: string;
    limit?: number;
    offset?: number;
  }) => {
    const sp = new URLSearchParams();
    sp.set('q', params.q);
    if (params.kind) sp.set('kind', params.kind);
    if (params.status) sp.set('status', params.status);
    if (params.speaker) sp.set('speaker', params.speaker);
    if (params.date_from) sp.set('date_from', params.date_from);
    if (params.date_to) sp.set('date_to', params.date_to);
    if (params.participants) sp.set('participants', params.participants);
    if (params.limit !== undefined) sp.set('limit', String(params.limit));
    if (params.offset !== undefined) sp.set('offset', String(params.offset));
    return fetchApi(`/search?${sp.toString()}`);
  },
  getSearchFacets: () => fetchApi('/search/facets'),
  reindexSearch: () => fetchApi('/search/reindex', { method: 'POST' }),

  uploadRecording: async (file: File, recordedAtEpoch: number, durationS?: number): Promise<{ status: string; session_id: number; recording_id: number }> => {
    // Read the file's playback duration from browser metadata when the caller
    // didn't supply one — lets the server create the offline session already
    // ended (an uploaded file is not a live recording; no active window).
    let duration = durationS;
    if (duration === undefined) {
      duration = await audioDuration(file);
    }
    const formData = new FormData();
    formData.append('file', file);
    formData.append('recorded_at', String(recordedAtEpoch));
    if (duration !== undefined && Number.isFinite(duration) && duration > 0) {
      formData.append('duration_s', String(duration));
    }
    // fetchApi injects Content-Type: application/json by default when headers are set;
    // for FormData we must omit Content-Type so the browser sets the boundary.
    const headers: Record<string, string> = {};
    if (_getToken) {
      const token = await _getToken();
      if (token) headers['Authorization'] = `Bearer ${token}`;
    }
    const response = await fetch(`${API_BASE}/upload/offline`, {
      method: 'POST',
      headers,
      body: formData,
    });
    if (!response.ok) {
      throw new Error(`Upload failed: ${response.statusText}`);
    }
    return response.json();
  },
};
