export interface TranscriptSegment {
  start?: number;
  end?: number;
  text?: string;
  speaker?: string;
  name?: string;
  /** Speaker ID — set when the segment maps to an enrolled speaker. */
  speaker_id?: number;
  /** Pre-S1-mini transcript (present when normalization edited the text). */
  raw_text?: string;
  /** Index-time SPEAKER_NN label, preserved for search-offset mapping. */
  raw_speaker?: string;
}

export interface Recording {
  id: number | string;
  timestamp: string;
  summary: string | null;
  title: string | null;
  long_summary: string | null;
  transcript?: { segments?: TranscriptSegment[] };
  speaker_segments?: SpeakerSegment[];
  todos: Todo[] | null;
  is_live?: boolean;
  pending_reprocessing?: boolean;
  decisions: Decision[] | null;
  calendar: CalendarEvent[] | null;
  notes: string | null;
  conversation_changes: ConversationChange[] | null;
  /** Present while the audio file survives retention (#174); absent/empty = reprocess impossible. */
  audio_filename: string | null;
  category?: string;
  session_id?: number | null;
  partition_index?: number;
  audio_range_start?: string | null;
  audio_range_end?: string | null;
  /** Photos captured within this recording's time window (server PR #152 contract). */
  photos?: PhotoMetadata[];
}

/** Photo embedded in recording detail — bytes served by GET /photos/{id}. */
export interface PhotoMetadata {
  id: number;
  /** Server-relative URI including the /api/v1 prefix, e.g. /api/v1/photos/42. */
  uri: string;
  captured_at: string;
  content_type: string;
}

export interface Speaker {
  id: number;
  name: string;
  start: number;
  end: number;
  text: string;
  speaker_id?: number;
  /** Encrypted audio file for this segment, fetchable via GET /audio/{filename}. */
  audio_filename?: string;
}

/** Speaker segment from the transcription pipeline — speech-only audio clip with timing. */
export interface SpeakerSegment {
  speaker: string;
  start: number;
  end: number;
  text: string;
  audio_filename?: string;
  chunk_idx?: number;
}

export interface SpeakerSummary {
  id: number;
  name: string;
  sample_count: number;
  /** Distinct recordings attributed to this speaker (embedding store). */
  recording_count: number;
  recording_id: number | null;
  is_self: boolean;
}

export interface Todo {
  id: number;
  task: string;
  owner: string;
  due: string | null;
  priority: 'high' | 'medium' | 'low';
  completed: boolean;
  completed_at: string | null;
  recording_id: number | null;
  recording_timestamp: string | null;
  speaker_id: number | null;
  created_at: string;
}

export interface CalendarEvent {
  event: string;
  time: string;
  participants: string;
}

export interface ConversationChange {
  from_topic: string;
  to_topic: string;
  speaker: string;
  timestamp: string | null;
}

export interface Decision {
  id: number;
  decision: string;
  made_by: string;
  context: string | null;
  reason: string | null;
  archived: boolean;
  recording_id: number | null;
  recording_timestamp: string | null;
  speaker_id: number | null;
  created_at: string;
}

export interface CalendarDay {
  date: string;
  count: number;
}

export interface UnknownSpeaker {
  id: number;
  timestamp: string;
  speakers: Speaker[];
  audio_filename: string;
}

export interface UserSettings {
    language: string;
    llm_context: string;
    timezone: string;
    /** Week start day for calendar + week view ('sunday' | 'saturday') */
    start_of_week: string;
}

export interface SearchHit {
  id: string;
  conversation_id: number;
  text: string;
  title: string;
  speaker: string;
  kind: 'transcript' | 'summary' | 'decision' | 'todo';
  date: string;
  status?: 'open' | 'done';
  /** Summary text (set when kind='summary') */
  summary?: string;
  /** Decision text (set when kind='decision') */
  decision?: string;
  /** Todo text (set when kind='todo') */
  todo?: string;
  _matchesPosition?: Record<string, Array<{ start: number; length: number }>>;
  /** Total matches across all kinds (transcript + summary + todo + ...) */
  _totalMatches?: number;
  /** True when the recording has photos associated by captured_at time window (#151) */
  has_photos?: boolean;
  /** Number of associated photos (only set when has_photos) */
  photo_count?: number;
  /** Meilisearch _formatted response with highlighted field values */
  _formatted?: {
    text?: string;
    summary?: string;
    decision?: string;
    todo?: string;
  };
}

export interface SearchResponse {
  hits: SearchHit[];
  total: number;
  limit: number;
  offset: number;
  processingTimeMs: number;
  query: string;
}

export interface Facets {
  kinds: string[];
  speakers: string[];
  statuses: string[];
  participants: string[];
}
