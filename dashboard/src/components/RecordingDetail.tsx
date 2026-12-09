import { useState, useEffect, useCallback } from 'react';
import { useParams, useNavigate, useSearchParams } from 'react-router-dom';
import { ChevronDown } from 'lucide-react';
import { api } from '../api/client';
import { formatDateTime, todayKey } from '../utils/format';
import { segmentsWithHilite } from '../utils/highlight';
import { useIsMobile } from '@/hooks/use-mobile';
import AudioPlayer from './AudioPlayer';
import TranscriptBubble from './TranscriptBubble';
import RenameSpeakerModal from './RenameSpeakerModal';
import SummaryCard from './SummaryCard';
import NotesPanel from './NotesPanel';
import PhotosPanel from './PhotosPanel';
import { Collapsible, CollapsibleTrigger, CollapsibleContent } from './ui/collapsible';
import type { Recording, Speaker, Todo, Decision, PhotoMetadata } from '../types';

export default function RecordingDetail() {
  const { id } = useParams<{ id: string }>();
  const navigate = useNavigate();
  const isMobile = useIsMobile();
  // Clicking a speaker name in the transcript deep-links the participant
  // search (/search?participants=<name>).
  const handleSpeakerClick = (name: string) => {
    navigate(`/search?participants=${encodeURIComponent(name)}`);
  };
  // Rename a speaker from the transcript: opens the modal with the clicked
  // speaker; a successful rename refetches the recording so the transcript
  // labels pick up the new name.
  const [renameTarget, setRenameTarget] = useState<{ speakerId: number; name: string } | null>(null);
  const handleRenameSpeaker = (speaker: { name: string; speakerId: number }) => {
    setRenameTarget({ speakerId: speaker.speakerId, name: speaker.name });
  };
  const [recording, setRecording] = useState<Recording | null>(null);
  const [recordingTodos, setRecordingTodos] = useState<Todo[]>([]);
  const [recordingDecisions, setRecordingDecisions] = useState<Decision[]>([]);
  const [selfSpeakerIds, setSelfSpeakerIds] = useState<number[]>([]);
  const [speakerNames, setSpeakerNames] = useState<string[]>([]);
  const [showTodoForm, setShowTodoForm] = useState(false);
  const [todoFormTask, setTodoFormTask] = useState('');
  const [todoFormOwner, setTodoFormOwner] = useState('Me');
  const [todoFormDue, setTodoFormDue] = useState(() => todayKey());
  const [todoFormPriority, setTodoFormPriority] = useState('medium');

  const [showDecisionForm, setShowDecisionForm] = useState(false);
  const [decisionFormText, setDecisionFormText] = useState('');
  const [decisionFormMadeBy, setDecisionFormMadeBy] = useState('Me');
  const [decisionFormContext, setDecisionFormContext] = useState('');
  const [decisionFormReason, setDecisionFormReason] = useState('');

  const [searchParams] = useSearchParams();
  const highlightQuery = searchParams.get('q') || '';
  /** Meilisearch _matchesPosition: field name → [{start, length}, ...].
   * Used as fallback when _formatted is not available in URL params.
   */
  const highlightMatches: Record<string, Array<{ start: number; length: number }>> | null = (() => {
    const raw = searchParams.get('matches');
    if (!raw) return null;
    try { return JSON.parse(atob(raw)); } catch { return null; }
  })();



  /**
   * Apply _matchesPosition highlights directly to arbitrary text (fallback
   * when _formatted is not available). fieldKey: 'text'|'summary'|'decision'|'todo'.
   */
  function highlightText(text: string, fieldKey: string = 'text'): React.ReactNode {
    if (!highlightMatches) {
      if (!highlightQuery.trim()) return text;
      const terms = highlightQuery.trim().split(/\s+/).filter(Boolean);
      if (!terms.length) return text;
      const pattern = new RegExp(
        `\\b(${terms.map(t => t.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')).join('|')})\\b`, 'gi'
      );
      const parts = text.split(pattern);
      if (parts.length === 1) return text;
      return <>{parts.map((part, i) =>
        i % 2 === 1 ? <mark key={i} className="bg-yellow-200 dark:bg-yellow-700 rounded px-0.5">{part}</mark> : part
      )}</>;
    }
    const allRanges = highlightMatches[fieldKey] ?? [];
    if (!allRanges.length) return text;
    const sorted = [...allRanges].sort((a, b) => a.start - b.start);
    const merged: Array<{ start: number; end: number }> = [];
    for (const r of sorted) {
      const end = r.start + r.length;
      const last = merged[merged.length - 1];
      if (last && r.start <= last.end) last.end = Math.max(last.end, end);
      else merged.push({ start: r.start, end });
    }
    const parts: React.ReactNode[] = [];
    let pos = 0;
    for (const { start, end } of merged) {
      if (start > pos) parts.push(text.slice(pos, start));
      parts.push(<mark key={pos} className="bg-yellow-200 dark:bg-yellow-700 rounded px-0.5">{text.slice(start, end)}</mark>);
      pos = end;
    }
    if (pos < text.length) parts.push(text.slice(pos));
    return <>{parts}</>;
  }

  const isLive = id?.startsWith('active-');
  const numericRecordingId = id && !isLive ? Number(id) : undefined;

  // Speaker segments with audio — AudioPlayer handles lazy fetching via audio_filename
  const playerSegments: Speaker[] = (recording?.speaker_segments ?? []).map((seg, i) => ({
    id: i,
    name: seg.speaker,
    start: seg.start,
    end: seg.end,
    text: seg.text,
    audio_filename: seg.audio_filename,
  }));

  // Photos captured during this recording's window (server embeds in detail response)
  const photos: PhotoMetadata[] = recording?.photos ?? [];


  const loadRecording = useCallback(() => {
    if (!id) return;
    if (isLive) {
      api.getActiveRecording().then(setRecording).catch(() => setRecording(null));
    } else {
      api.getRecording(id).then(setRecording);
    }
  }, [id, isLive]);

  useEffect(() => { loadRecording(); }, [loadRecording]);

  // Load self speaker names for transcript alignment
  useEffect(() => {
    if (!id) return;
    api.getAllSpeakers().then((data: unknown) => {
      if (data && typeof data === "object" && "speakers" in data) {
        const speakers = (data as { speakers: unknown[] }).speakers;
        const selfIds: number[] = [];
        const names: string[] = [];
        for (const s of speakers) {
          if (typeof s !== "object" || s === null) continue;
          if (
            "is_self" in s && s.is_self === true &&
            "id" in s && typeof s.id === "number"
          ) {
            selfIds.push(s.id);
          }
          if ("name" in s && typeof s.name === "string") {
            names.push(s.name);
          }
        }
        setSelfSpeakerIds(selfIds);
        setSpeakerNames(names);
      }
    });
  }, [id]);

  // Auto-refresh for live recordings
  useEffect(() => {
    if (!isLive) return;
    const interval = setInterval(loadRecording, 5000);
    return () => clearInterval(interval);
  }, [isLive, loadRecording]);


  // Fetch todos for this recording
  useEffect(() => {
    if (recording && !isLive && id) {
      api.getTodosForRecording(id).then((data: { todos: Todo[] }) => {
        setRecordingTodos(data.todos);
      }).catch(() => setRecordingTodos([]));
    }
  }, [recording, isLive, id]);

  // Fetch decisions for this recording
  useEffect(() => {
    if (recording && !isLive && id) {
      api.getDecisionsForRecording(id).then((data: { decisions: Decision[] }) => {
        setRecordingDecisions(data.decisions);
      }).catch(() => setRecordingDecisions([]));
    }
  }, [recording, isLive, id]);



  const handleTodoToggle = async (todo: Todo) => {
    const newCompleted = !todo.completed;
    await api.completeTodo(todo.id, newCompleted);
    setRecordingTodos(prev =>
      prev.map(t =>
        t.id === todo.id
          ? { ...t, completed: newCompleted, completed_at: newCompleted ? new Date().toISOString() : null }
          : t
      )
    );
  };

  const handleTodoDelete = async (todoId: number) => {
    await api.deleteTodo(todoId);
    setRecordingTodos(prev => prev.filter(t => t.id !== todoId));
  };

  const handleCreateTodo = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!todoFormTask.trim()) return;
    const result: unknown = await api.createTodo({
      task: todoFormTask.trim(),
      owner: todoFormOwner || 'Me',
      due: todoFormDue || undefined,
      priority: todoFormPriority,
      recording_id: numericRecordingId,
    });
    const todoId =
      result && typeof result === 'object' && 'id' in result && typeof result.id === 'number'
        ? result.id
        : Date.now();
    setRecordingTodos(prev => [
      {
        id: todoId,
        task: todoFormTask.trim(),
        owner: todoFormOwner || 'Me',
        due: todoFormDue || null,
        priority: todoFormPriority as 'high' | 'medium' | 'low',
        completed: false,
        completed_at: null,
        recording_id: numericRecordingId ?? null,
        recording_timestamp: null,
        speaker_id: null,
        created_at: new Date().toISOString(),
      },
      ...prev,
    ]);
    setTodoFormTask('');
    setTodoFormOwner('Me');
    setTodoFormDue(todayKey());
    setTodoFormPriority('medium');
    setShowTodoForm(false);
  };

  const handleCreateDecision = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!decisionFormText.trim()) return;
    const result: unknown = await api.createDecision({
      decision: decisionFormText.trim(),
      made_by: decisionFormMadeBy || 'Me',
      context: decisionFormContext || undefined,
      reason: decisionFormReason || undefined,
      recording_id: numericRecordingId,
    });
    const decisionId =
      result && typeof result === 'object' && 'id' in result && typeof result.id === 'number'
        ? result.id
        : Date.now();
    setRecordingDecisions(prev => [
      {
        id: decisionId,
        decision: decisionFormText.trim(),
        made_by: decisionFormMadeBy || 'Me',
        context: decisionFormContext || null,
        reason: decisionFormReason || null,
        archived: false,
        recording_id: numericRecordingId ?? null,
        recording_timestamp: null,
        speaker_id: null,
        created_at: new Date().toISOString(),
      },
      ...prev,
    ]);
    setDecisionFormText('');
    setDecisionFormMadeBy('Me');
    setDecisionFormContext('');
    setDecisionFormReason('');
    setShowDecisionForm(false);
  };

  const handleDelete = async () => {
    if (!id || isLive) return;
    if (!confirm('Delete this recording?')) return;
    await api.deleteRecording(id);
    navigate('/', { replace: true });
  };

  const [reprocessing, setReprocessing] = useState(false);
  const [reidentifying, setReidentifying] = useState(false);
  const [transcriptOpen, setTranscriptOpen] = useState(true);
  const handleReprocess = async () => {
    if (!id || isLive || reprocessing) return;
    if (!confirm('Reprocess this recording? It will be regenerated at the next hourly run.')) return;
    setReprocessing(true);
    try {
      await api.reprocessRecording(id);
      navigate('/', { replace: true });
    } catch {
      setReprocessing(false);
    }
  };
  const handleReidentify = async () => {
    if (!id || isLive || reidentifying) return;
    setReidentifying(true);
    try {
      await api.reidentifyRecording(id);
    } finally {
      setReidentifying(false);
    }
  };

  const handleCategoryChange = async (category: string) => {
    if (!id || isLive) return;
    await api.updateRecordingCategory(id, category);
    setRecording(prev => prev ? { ...prev, category } : null);
  };

  const handleNotesChanged = (notes: string) => {
    setRecording(prev => prev ? { ...prev, notes } : null);
  };

  const handleSummaryChanged = (summary: string) => {
    setRecording(prev => prev ? { ...prev, long_summary: summary } : null);
  };

  // Build the full concatenated transcript text (matches how it's indexed in Meilisearch)
  // so character offsets from _matchesPosition map correctly.
  const rawSegments: Array<{ name: string; text: string }> = (
    recording?.transcript?.segments ?? []
  ).map(seg => ({
    name: seg.name ?? seg.speaker ?? 'Unknown',
    text: seg.text ?? '',
  }));

  /** Pre-rendered highlighted summary text from Meilisearch _formatted. */
  const fmtSummary = (() => {
    const raw = searchParams.get('fmt_summary');
    if (!raw) return null;
    try { return atob(raw); } catch { return null; }
  })();

  /** Transcript segments with search-match [[hilite]] markers applied to
   * their text; identical to the direct-arrival segments when not searching. */
  const displaySegments = segmentsWithHilite(
    recording?.transcript?.segments ?? [],
    highlightMatches,
  );

  if (!recording) return <div>Loading...</div>;

  return (
    <div className="recording-detail">
      <h2>
        {isLive ? '🎙️ Live Recording' : <>{recording.title}<span className="recording-time"> : {formatDateTime(recording.timestamp)}</span></>}
        {isLive && <span className="live-badge"> LIVE</span>}
      </h2>

      {!isLive && (
        <>
          <button className="delete-button" onClick={handleDelete}>Delete</button>
          {recording.audio_filename ? (
            <button
              className="reprocess-button"
              onClick={handleReprocess}
              disabled={reprocessing || recording.pending_reprocessing}
            >
              {reprocessing || recording.pending_reprocessing ? 'Reprocessing…' : 'Reprocess'}
            </button>
          ) : null}
          <button
            className="reprocess-button"
            onClick={handleReidentify}
            disabled={reidentifying || isLive}
          >
            {reidentifying ? 'Reidentifying…' : 'Reidentify Speakers'}
          </button>
          <div className="category-buttons">
            <span className="category-label">Category:</span>
            {['work', 'personal', 'not_meaningful'].map(cat => (
              <button
                key={cat}
                className={`category-btn ${recording.category === cat ? 'active' : ''}`}
                onClick={() => handleCategoryChange(cat)}
              >
                {cat === 'not_meaningful' ? 'Other' : cat.charAt(0).toUpperCase() + cat.slice(1)}
              </button>
            ))}
          </div>
        </>
      )}

      {(recording.long_summary ?? recording.summary) && (
        <SummaryCard
          recordingId={String(numericRecordingId)}
          markdown={
            fmtSummary
              ? fmtSummary
              : (recording.long_summary ?? recording.summary ?? "")
          }
          onSummaryChanged={handleSummaryChanged}
        />
      )}

      {isMobile ? (
        <>
          {!isLive && numericRecordingId && (
            <NotesPanel
              recordingId={String(numericRecordingId)}
              notes={recording.notes ?? null}
              onNotesChanged={handleNotesChanged}
            />
          )}
          {photos.length > 0 && <PhotosPanel photos={photos} />}
          {playerSegments.length > 0 && (
            <div className="audio-player">
              <h3>Audio</h3>
              <AudioPlayer segments={playerSegments} />
            </div>
          )}

          {rawSegments.length > 0 && (
            <div className="speakers">
              <Collapsible open={transcriptOpen} onOpenChange={setTranscriptOpen}>
                <CollapsibleTrigger asChild>
                  <button
                    className="flex items-center justify-between w-full text-left bg-transparent border-none p-0 cursor-pointer"
                    type="button"
                  >
                    <h3>Transcript</h3>
                    <ChevronDown
                      size={16}
                      className={`transition-transform duration-200 ${transcriptOpen ? "" : "-rotate-90"}`}
                    />
                  </button>
                </CollapsibleTrigger>
                <CollapsibleContent>
                  <TranscriptBubble
                    segments={displaySegments}
                    hideSpeakerLabels={isLive}
                    selfSpeakerIds={selfSpeakerIds}
                    onSpeakerClick={handleSpeakerClick}
                    onRenameSpeaker={handleRenameSpeaker}
                  />
                </CollapsibleContent>
              </Collapsible>
            </div>
          )}

          <div className="decisions">
            <h3>Decisions</h3>
        {!isLive && (
          <button className="add-button" onClick={() => setShowDecisionForm(!showDecisionForm)}>
            {showDecisionForm ? 'Cancel' : '+ Add Decision'}
          </button>
        )}
        {showDecisionForm && (
          <form className="create-form" onSubmit={handleCreateDecision}>
            <input
              type="text"
              placeholder="Decision *"
              value={decisionFormText}
              onChange={e => setDecisionFormText(e.target.value)}
              required
            />
            <input
              type="text"
              placeholder="Made by"
              value={decisionFormMadeBy}
              onChange={e => setDecisionFormMadeBy(e.target.value)}
            />
            <textarea
              placeholder="Context (optional)"
              value={decisionFormContext}
              onChange={e => setDecisionFormContext(e.target.value)}
              rows={2}
            />
            <textarea
              placeholder="Reason (optional)"
              value={decisionFormReason}
              onChange={e => setDecisionFormReason(e.target.value)}
              rows={2}
            />
            <button type="submit">Create</button>
          </form>
        )}
        {recordingDecisions.length > 0 ? (
          <ul>
            {recordingDecisions.map(decision => (
              <li key={decision.id} className={decision.archived ? 'decision-archived' : ''}>
                <strong>{highlightText(decision.decision, 'decision')}</strong>
                <span> - {decision.made_by}</span>
                {decision.archived && (
                  <span className="decision-archive-badge">Archived</span>
                )}
                {decision.context && <p className="context">{decision.context}</p>}
                {decision.reason && <p className="decision-reason">{decision.reason}</p>}
                <div>
                  <button onClick={async () => {
                    await api.archiveDecision(decision.id, !decision.archived);
                    setRecordingDecisions(prev =>
                      prev.map(d => d.id === decision.id ? { ...d, archived: !d.archived } : d)
                    );
                  }}>
                    {decision.archived ? 'Unarchive' : 'Archive'}
                  </button>
                  <button className="todo-delete" onClick={async () => {
                    await api.deleteDecision(decision.id);
                    setRecordingDecisions(prev => prev.filter(d => d.id !== decision.id));
                  }}>
                    Delete
                  </button>
                </div>
              </li>
            ))}
          </ul>
        ) : (
          !showDecisionForm && <p>No decisions found</p>
        )}
      </div>

      <div className="todos">
        <h3>TODOs</h3>
        {!isLive && (
          <button className="add-button" onClick={() => setShowTodoForm(!showTodoForm)}>
            {showTodoForm ? 'Cancel' : '+ Add Todo'}
          </button>
        )}
        {showTodoForm && (
          <form className="create-form" onSubmit={handleCreateTodo}>
            <input
              type="text"
              placeholder="Task *"
              value={todoFormTask}
              onChange={e => setTodoFormTask(e.target.value)}
              required
            />
            <input
              type="text"
              placeholder="Owner"
              value={todoFormOwner}
              onChange={e => setTodoFormOwner(e.target.value)}
            />
            <input
              type="date"
              placeholder="Due date"
              value={todoFormDue}
              onChange={e => setTodoFormDue(e.target.value)}
            />
            <select value={todoFormPriority} onChange={e => setTodoFormPriority(e.target.value)}>
              <option value="high">High</option>
              <option value="medium">Medium</option>
              <option value="low">Low</option>
            </select>
            <button type="submit">Create</button>
          </form>
        )}
        {recordingTodos.length > 0 ? (
          <ul>
            {recordingTodos.map(todo => (
              <li
                key={todo.id}
                className={`priority-${todo.priority} ${todo.completed ? 'completed' : ''}`}
              >
                <input
                  type="checkbox"
                  className="todo-checkbox"
                  checked={todo.completed}
                  onChange={() => handleTodoToggle(todo)}
                />
                <span className="todo-task">{highlightText(todo.task, 'todo')}</span>
                <span> - {todo.owner}</span>
                {todo.due && <span> (due: {todo.due})</span>}
                <span className="priority-badge">{todo.priority}</span>
                <button
                  className="todo-delete"
                  onClick={() => handleTodoDelete(todo.id)}
                  aria-label={`Delete todo: ${todo.task}`}
                >
                  ×
                </button>
              </li>
            ))}
          </ul>
        ) : (
          !showTodoForm && <p>No TODOs found</p>
        )}
      </div>
        </>
      ) : (
        <div className="recording-layout">
          <div className="recording-left-col">
            <div className="decisions">
              <h3>Decisions</h3>
              {!isLive && (
                <button className="add-button" onClick={() => setShowDecisionForm(!showDecisionForm)}>
                  {showDecisionForm ? 'Cancel' : '+ Add Decision'}
                </button>
              )}
              {showDecisionForm && (
                <form className="create-form" onSubmit={handleCreateDecision}>
                  <input
                    type="text"
                    placeholder="Decision *"
                    value={decisionFormText}
                    onChange={e => setDecisionFormText(e.target.value)}
                    required
                  />
                  <input
                    type="text"
                    placeholder="Made by"
                    value={decisionFormMadeBy}
                    onChange={e => setDecisionFormMadeBy(e.target.value)}
                  />
                  <textarea
                    placeholder="Context (optional)"
                    value={decisionFormContext}
                    onChange={e => setDecisionFormContext(e.target.value)}
                    rows={2}
                  />
                  <textarea
                    placeholder="Reason (optional)"
                    value={decisionFormReason}
                    onChange={e => setDecisionFormReason(e.target.value)}
                    rows={2}
                  />
                  <button type="submit">Create</button>
                </form>
              )}
              {recordingDecisions.length > 0 ? (
                <ul>
                  {recordingDecisions.map(decision => (
                    <li key={decision.id} className={decision.archived ? 'decision-archived' : ''}>
                      <strong>{highlightText(decision.decision, 'decision')}</strong>
                      <span> - {decision.made_by}</span>
                      {decision.archived && (
                        <span className="decision-archive-badge">Archived</span>
                      )}
                      {decision.context && <p className="context">{decision.context}</p>}
                      {decision.reason && <p className="decision-reason">{decision.reason}</p>}
                      <div>
                        <button onClick={async () => {
                          await api.archiveDecision(decision.id, !decision.archived);
                          setRecordingDecisions(prev =>
                            prev.map(d => d.id === decision.id ? { ...d, archived: !decision.archived } : d)
                          );
                        }}>
                          {decision.archived ? 'Unarchive' : 'Archive'}
                        </button>
                        <button className="todo-delete" onClick={async () => {
                          await api.deleteDecision(decision.id);
                          setRecordingDecisions(prev => prev.filter(d => d.id !== decision.id));
                        }}>
                          Delete
                        </button>
                      </div>
                    </li>
                  ))}
                </ul>
              ) : (
                !showDecisionForm && <p>No decisions found</p>
              )}
            </div>

            <div className="todos">
              <h3>TODOs</h3>
              {!isLive && (
                <button className="add-button" onClick={() => setShowTodoForm(!showTodoForm)}>
                  {showTodoForm ? 'Cancel' : '+ Add Todo'}
                </button>
              )}
              {showTodoForm && (
                <form className="create-form" onSubmit={handleCreateTodo}>
                  <input
                    type="text"
                    placeholder="Task *"
                    value={todoFormTask}
                    onChange={e => setTodoFormTask(e.target.value)}
                    required
                  />
                  <input
                    type="text"
                    placeholder="Owner"
                    value={todoFormOwner}
                    onChange={e => setTodoFormOwner(e.target.value)}
                  />
                  <input
                    type="date"
                    placeholder="Due date"
                    value={todoFormDue}
                    onChange={e => setTodoFormDue(e.target.value)}
                  />
                  <select value={todoFormPriority} onChange={e => setTodoFormPriority(e.target.value)}>
                    <option value="high">High</option>
                    <option value="medium">Medium</option>
                    <option value="low">Low</option>
                  </select>
                  <button type="submit">Create</button>
                </form>
              )}
              {recordingTodos.length > 0 ? (
                <ul>
                  {recordingTodos.map(todo => (
                    <li
                      key={todo.id}
                      className={`priority-${todo.priority} ${todo.completed ? 'completed' : ''}`}
                    >
                      <input
                        type="checkbox"
                        className="todo-checkbox"
                        checked={todo.completed}
                        onChange={() => handleTodoToggle(todo)}
                      />
                      <span className="todo-task">{highlightText(todo.task, 'todo')}</span>
                      <span> - {todo.owner}</span>
                      {todo.due && <span> (due: {todo.due})</span>}
                      <span className="priority-badge">{todo.priority}</span>
                      <button
                        className="todo-delete"
                        onClick={() => handleTodoDelete(todo.id)}
                        aria-label={`Delete todo: ${todo.task}`}
                      >
                        ×
                      </button>
                    </li>
                  ))}
                </ul>
              ) : (
                !showTodoForm && <p>No TODOs found</p>
              )}
            </div>
          </div>

          <div className="recording-right-col">
            {!isLive && numericRecordingId && (
              <NotesPanel
                recordingId={String(numericRecordingId)}
                notes={recording.notes ?? null}
                onNotesChanged={handleNotesChanged}
              />
            )}
            {photos.length > 0 && <PhotosPanel photos={photos} />}
            {playerSegments.length > 0 && (
              <div className="audio-player">
                <h3>Audio</h3>
                <AudioPlayer segments={playerSegments} />
              </div>
            )}

            {rawSegments.length > 0 && (
              <div className="speakers">
                <Collapsible open={transcriptOpen} onOpenChange={setTranscriptOpen}>
                  <CollapsibleTrigger asChild>
                    <button
                      className="flex items-center justify-between w-full text-left bg-transparent border-none p-0 cursor-pointer"
                      type="button"
                    >
                      <h3>Transcript</h3>
                      <ChevronDown
                        size={16}
                        className={`transition-transform duration-200 ${transcriptOpen ? "" : "-rotate-90"}`}
                      />
                    </button>
                  </CollapsibleTrigger>
                  <CollapsibleContent>
                    <TranscriptBubble
                      segments={displaySegments}
                      hideSpeakerLabels={isLive}
                      selfSpeakerIds={selfSpeakerIds}
                      onSpeakerClick={handleSpeakerClick}
                      onRenameSpeaker={handleRenameSpeaker}
                    />
                  </CollapsibleContent>
                </Collapsible>
              </div>
            )}
          </div>
        </div>
      )}

      {renameTarget && (
        <RenameSpeakerModal
          open
          onOpenChange={(o) => {
            if (!o) setRenameTarget(null);
          }}
          speakerId={renameTarget.speakerId}
          currentName={renameTarget.name}
          existingNames={speakerNames}
          onRenamed={loadRecording}
        />
      )}
    </div>
  );
}
