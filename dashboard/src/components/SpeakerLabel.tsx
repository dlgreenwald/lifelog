import { useEffect, useState, useRef, useMemo } from 'react';
import { useNavigate } from 'react-router-dom';
import { api } from '../api/client';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import {
  Table,
  TableHeader,
  TableBody,
  TableHead,
  TableRow,
  TableCell,
} from '@/components/ui/table';
import { Popover } from '@headlessui/react';
import { useIsMobile } from '@/hooks/use-mobile';
import MergeSpeakerModal from './MergeSpeakerModal';
import type { SpeakerSummary } from '../types';

type SortColumn = 'name' | 'recording_count' | 'is_self';
type SortDirection = 'asc' | 'desc';

const INITIAL_VISIBLE_ROWS = 50;
const VISIBLE_ROWS_STEP = 100;

export default function SpeakerLabel() {
  const navigate = useNavigate();
  const [speakers, setSpeakers] = useState<SpeakerSummary[] | null>(null);
  const [renamingId, setRenamingId] = useState<number | null>(null);
  const [renameValue, setRenameValue] = useState('');
  const [mergeTarget, setMergeTarget] = useState<SpeakerSummary | null>(null);
  const [sortColumn, setSortColumn] = useState<SortColumn>('recording_count');
  const [sortDirection, setSortDirection] = useState<SortDirection>('desc');
  // Blob URLs per speaker ID — only created on first play
  const blobUrls = useRef(new Map<number, string>());
  // Audio elements are expensive (~900 <audio controls> nodes made the
  // page paint take seconds); mount at most one at a time, on demand.
  const [activeAudioId, setActiveAudioId] = useState<number | null>(null);
  // Render the table incrementally: one commit of 867 heavy rows blocks
  // the main thread for seconds (#210).
  const [visibleCount, setVisibleCount] = useState(INITIAL_VISIBLE_ROWS);
  const isMobile = useIsMobile();

  const handleAudioPlay = async (speaker: SpeakerSummary, audioEl: HTMLAudioElement) => {
    const speakerId = speaker.id;
    if (blobUrls.current.has(speakerId)) return;

    const path = `/dashboard/recording/${speaker.recording_id}/speaker/${encodeURIComponent(speaker.name)}/audio`;
    const blobUrl = await api.fetchAudio(path);
    blobUrls.current.set(speakerId, blobUrl);
    audioEl.src = blobUrl;
    audioEl.load();
    // May be blocked by autoplay policy in some browsers — silent fallback, user clicks again
    audioEl.play().catch(() => {});
  };

  const refresh = async () => {
    const data = await api.getAllSpeakers();
    setSpeakers((data as { speakers: SpeakerSummary[] }).speakers);
  };

  useEffect(() => {
    refresh();
    return () => {
      for (const url of blobUrls.current.values()) {
        URL.revokeObjectURL(url);
      }
    };
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const handleRename = async (speaker: SpeakerSummary) => {
    if (!renameValue.trim()) return;
    await api.renameSpeaker(speaker.id, renameValue.trim());
    setRenamingId(null);
    setRenameValue('');
    await refresh();
  };

  const handleDelete = async (speaker: SpeakerSummary) => {
    const confirmed = window.confirm(
      `Delete ${speaker.name}? Their voiceprints are removed and past recordings revert to raw labels.`
    );
    if (!confirmed) return;
    await api.deleteSpeaker(speaker.id);
    await refresh();
  };

  const handleToggleSelf = async (speaker: SpeakerSummary) => {
    if (speaker.is_self) {
      await api.unmarkAsSelf(speaker.id);
    } else {
      await api.markAsSelf(speaker.id);
    }
    await refresh();
  };

  const handleSort = (column: SortColumn) => {
    if (sortColumn === column) {
      setSortDirection(d => (d === 'asc' ? 'desc' : 'asc'));
    } else {
      setSortColumn(column);
      setSortDirection('asc');
    }
  };

  const sorted = useMemo(() => {
    if (!speakers) return [];
    return [...speakers].sort((a, b) => {
      let cmp = 0;
      if (sortColumn === 'name') {
        cmp = a.name.localeCompare(b.name);
      } else if (sortColumn === 'recording_count') {
        cmp = a.recording_count - b.recording_count;
      } else if (sortColumn === 'is_self') {
        cmp = (a.is_self === b.is_self) ? 0 : a.is_self ? -1 : 1;
      }
      return sortDirection === 'asc' ? cmp : -cmp;
    });
  }, [speakers, sortColumn, sortDirection]);

  const SortIcon = ({ column }: { column: SortColumn }) => {
    if (sortColumn !== column) return <span className="text-muted-foreground ml-1">↕</span>;
    return sortDirection === 'asc'
      ? <span className="ml-1 text-foreground">↑</span>
      : <span className="ml-1 text-foreground">↓</span>;
  };

  return (
    <div className="flex flex-col h-full overflow-hidden px-4 py-4">
      <div className="mb-4 shrink-0">
        <h2 className="text-xl font-semibold tracking-tight">Speakers</h2>
      </div>

      {speakers === null ? (
        <p className="text-muted-foreground">Loading...</p>
      ) : speakers.length === 0 ? (
        <p className="text-muted-foreground">No speakers enrolled yet.</p>
      ) : (
        <div className="border rounded-lg overflow-auto flex-1 min-h-0">
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead className="cursor-pointer select-none" onClick={() => handleSort('name')}>
                  Name <SortIcon column="name" />
                </TableHead>
                <TableHead className="cursor-pointer select-none w-24 text-right whitespace-nowrap" onClick={() => handleSort('recording_count')}>
                  Recordings <SortIcon column="recording_count" />
                </TableHead>
                {!isMobile && (
                  <TableHead className="cursor-pointer select-none w-28 text-center" onClick={() => handleSort('is_self')}>
                    Me? <SortIcon column="is_self" />
                  </TableHead>
                )}
                <TableHead className="w-48">Audio</TableHead>
                {!isMobile && (
                  <TableHead className="w-56">Actions</TableHead>
                )}
                {isMobile && (
                  <TableHead className="w-12" />
                )}
              </TableRow>
            </TableHeader>
            <TableBody>
              {sorted.slice(0, visibleCount).map(speaker => (
                <TableRow key={speaker.id} data-testid={`speaker-${speaker.id}`}>
                  <TableCell>
                    {renamingId === speaker.id ? (
                      <div className="flex items-center gap-2">
                        <Input
                          value={renameValue}
                          onChange={e => setRenameValue(e.target.value)}
                          aria-label={`New name for ${speaker.name}`}
                          data-testid={`rename-input-${speaker.id}`}
                          className="h-7"
                          onKeyDown={e => {
                            if (e.key === 'Enter') handleRename(speaker);
                            if (e.key === 'Escape') { setRenamingId(null); setRenameValue(''); }
                          }}
                        />
                        <Button
                          size="sm"
                          onClick={() => handleRename(speaker)}
                          data-testid={`rename-save-${speaker.id}`}
                          className="h-7 px-2 text-xs"
                        >
                          Save
                        </Button>
                        <Button
                          size="sm"
                          variant="outline"
                          onClick={() => { setRenamingId(null); setRenameValue(''); }}
                          data-testid={`rename-cancel-${speaker.id}`}
                          className="h-7 px-2 text-xs"
                        >
                          ✕
                        </Button>
                      </div>
                    ) : (
                      <span
                        data-testid={`speaker-name-${speaker.id}`}
                        className="cursor-pointer hover:underline"
                        title={`Search conversations with ${speaker.name}`}
                        onClick={() =>
                          navigate(`/search?participants=${encodeURIComponent(speaker.name)}`)
                        }
                      >
                        {speaker.name}
                      </span>
                    )}
                  </TableCell>
                  <TableCell className="text-right text-muted-foreground text-sm">
                    {speaker.recording_count}
                  </TableCell>
                  {!isMobile && (
                    <TableCell className="text-center">
                      <Button
                        size="sm"
                        variant={speaker.is_self ? 'default' : 'outline'}
                        onClick={() => handleToggleSelf(speaker)}
                        data-testid={`self-button-${speaker.id}`}
                        className="h-7 px-2 text-xs"
                      >
                        {speaker.is_self ? 'This is me ✓' : 'This is me'}
                      </Button>
                    </TableCell>
                  )}
                  <TableCell>
                    {speaker.recording_id != null &&
                      (activeAudioId === speaker.id ? (
                        <audio
                          controls
                          autoPlay
                          preload="none"
                          className="h-7 w-40"
                          data-testid={`speaker-audio-${speaker.id}`}
                          onPlay={e => handleAudioPlay(speaker, e.currentTarget)}
                        />
                      ) : (
                        <Button
                          size="sm"
                          variant="outline"
                          onClick={() => setActiveAudioId(speaker.id)}
                          data-testid={`audio-play-${speaker.id}`}
                          className="h-7 px-2 text-xs"
                        >
                          ▶ Preview
                        </Button>
                      ))}
                  </TableCell>
                  {!isMobile ? (
                    <TableCell>
                      <div className="flex items-center gap-1">
                        <Button
                          size="sm"
                          variant="outline"
                          onClick={() => {
                            setRenamingId(speaker.id);
                            setRenameValue(speaker.name);
                          }}
                          data-testid={`rename-button-${speaker.id}`}
                          className="h-7 px-2 text-xs"
                          style={{ visibility: renamingId === speaker.id ? 'hidden' : 'visible' }}
                        >
                          Rename
                        </Button>
                        <Button
                          size="sm"
                          variant="outline"
                          onClick={() => setMergeTarget(speaker)}
                          data-testid={`merge-button-${speaker.id}`}
                          className="h-7 px-2 text-xs"
                          style={{ visibility: renamingId === speaker.id ? 'hidden' : 'visible' }}
                        >
                          Merge
                        </Button>
                        <Button
                          size="sm"
                          variant="destructive"
                          onClick={() => handleDelete(speaker)}
                          data-testid={`delete-button-${speaker.id}`}
                          className="h-7 px-2 text-xs"
                        >
                          Delete
                        </Button>
                      </div>
                    </TableCell>
                  ) : (
                    <TableCell className="text-center align-middle">
                      <Popover>
                        {({ open }) => (
                          <div className="relative inline-block">
                            <Popover.Button className="h-7 w-7 px-0 border rounded outline-none bg-background text-sm">
                              {open ? '×' : '⋯'}
                            </Popover.Button>
                            {open && (
                              <Popover.Panel
                                static
                                className="absolute right-full mr-1 top-0 z-50 bg-background border rounded shadow-lg p-1 min-w-[10rem]"
                              >
                                <button
                                  className="w-full text-left px-2 py-1.5 text-sm rounded hover:bg-accent whitespace-nowrap"
                                  onClick={() => handleToggleSelf(speaker)}
                                >
                                  {speaker.is_self ? 'This is me ✓' : 'This is me'}
                                </button>
                                <div className="h-px bg-muted my-1" />
                                <button
                                  className="w-full text-left px-2 py-1.5 text-sm rounded hover:bg-accent whitespace-nowrap"
                                  onClick={() => { setRenamingId(speaker.id); setRenameValue(speaker.name); }}
                                >
                                  Rename
                                </button>
                                <button
                                  className="w-full text-left px-2 py-1.5 text-sm rounded hover:bg-accent whitespace-nowrap"
                                  onClick={() => setMergeTarget(speaker)}
                                >
                                  Merge
                                </button>
                                <button
                                  className="w-full text-left px-2 py-1.5 text-sm rounded hover:bg-accent text-destructive whitespace-nowrap"
                                  onClick={() => handleDelete(speaker)}
                                >
                                  Delete
                                </button>
                              </Popover.Panel>
                            )}
                          </div>
                        )}
                      </Popover>
                    </TableCell>
                  )}
                </TableRow>
              ))}
              {visibleCount < sorted.length && (
                <TableRow>
                  <TableCell colSpan={isMobile ? 4 : 5} className="text-center">
                    <button
                      type="button"
                      onClick={() => setVisibleCount(c => c + VISIBLE_ROWS_STEP)}
                      data-testid="show-more-speakers"
                      className="text-sm text-muted-foreground hover:text-foreground py-2"
                    >
                      Show more ({sorted.length - visibleCount} remaining)
                    </button>
                  </TableCell>
                </TableRow>
              )}
            </TableBody>
          </Table>
        </div>
      )}

      <MergeSpeakerModal
        open={mergeTarget !== null}
        onOpenChange={o => {
          if (!o) setMergeTarget(null);
        }}
        target={mergeTarget}
        speakers={speakers ?? []}
        onMerged={refresh}
      />
    </div>
  );
}
