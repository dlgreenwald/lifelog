import "react-day-picker/style.css";
import { useState, useEffect, useCallback, useMemo, useRef } from 'react';
import { startOfWeek, endOfWeek, addDays, addWeeks, parseISO } from 'date-fns';
import { dateKey, todayKey, toUTCDate, formatDateLabel } from '../utils/format';
import { useNavigate, useSearchParams } from 'react-router-dom';
import { Calendar as ShadcnCalendar } from '@/components/ui/calendar';
import { Button } from '@/components/ui/button';
import { ButtonGroup } from '@/components/ui/button-group';
import { Separator } from '@/components/ui/separator';

import { useIsMobile } from '@/hooks/use-mobile';
import { Checkbox } from '@/components/ui/checkbox';
import {
  Table,
  TableBody,
  TableCell,
  TableRow,
} from '@/components/ui/table';
import type { DateRange } from 'react-day-picker';
import { api } from '../api/client';

import DayView from './DayView';
import UploadModal from './UploadModal';
import DailySummaryModal, { shortPreview } from './DailySummaryModal';
import type { Recording, CalendarDay, Todo } from '../types';

/** Timeline day heading: click opens the day's daily-summary modal, hover
 * shows a short summary preview (native title tooltip, fetched lazily). */
function DayHeading({
  date,
  onOpen,
  preview,
  onHover,
}: {
  date: string;
  onOpen: () => void;
  preview?: string;
  onHover: () => void;
}) {
  return (
    <div
      className="day-view-header cursor-pointer hover:underline"
      role="button"
      tabIndex={0}
      title={preview ?? 'Click for the daily summary'}
      onClick={onOpen}
      onKeyDown={(e) => e.key === 'Enter' && onOpen()}
      onMouseEnter={onHover}
    >
      {formatDateLabel(date)}
    </div>
  );
}

function getThisWeekRange(weekStartsOn: 0 | 6): DateRange {
  const today = new Date();
  return { from: startOfWeek(today, { weekStartsOn }), to: endOfWeek(today, { weekStartsOn }) };
}

function getLastWeekRange(weekStartsOn: 0 | 6): DateRange {
  const today = new Date();
  const lastWeek = addWeeks(today, -1);
  return { from: startOfWeek(lastWeek, { weekStartsOn }), to: endOfWeek(lastWeek, { weekStartsOn }) };
}
interface CalendarProps {
  calendarOpen: boolean;
  onCalendarToggle: () => void;
  /** First day of the week for the This/Last Week presets and month grid (user setting). */
  weekStartsOn?: 0 | 6;
}

export default function Calendar({ calendarOpen, onCalendarToggle, weekStartsOn = 0 }: CalendarProps) {
  const navigate = useNavigate();
  const isMobile = useIsMobile();
  const [searchParams, setSearchParams] = useSearchParams();

  // Initialize selected from URL params or default to this week
  const getInitialSelected = (): DateRange => {
    const from = searchParams.get('from');
    const to = searchParams.get('to');
    if (from && to) {
      const fromDate = parseISO(from);
      const toDate = parseISO(to);
      if (!isNaN(fromDate.getTime()) && !isNaN(toDate.getTime())) {
        return { from: fromDate, to: toDate };
      }
    }
    return getThisWeekRange(weekStartsOn);
  };
  const [selected, setSelectedState] = useState<DateRange | undefined>(getInitialSelected);
  // Separate state for mobile single-day selection
  const [selectedDay, setSelectedDay] = useState<Date | undefined>(
    getInitialSelected()?.from
  );
  const [uploadOpen, setUploadOpen] = useState(false);
  // Daily-summary modal: the day whose summary is open (null = closed).
  const [summaryDate, setSummaryDate] = useState<string | null>(null);
  // Lazily fetched short summaries for the heading hover tooltips.
  const [summaryPreviews, setSummaryPreviews] = useState<Record<string, string>>({});

  const handleHeadingHover = useCallback(
    (date: string) => {
      if (summaryPreviews[date] !== undefined) return;
      api
        .getDailySummary(date)
        .then((data) =>
          setSummaryPreviews((prev) => ({ ...prev, [date]: shortPreview(data) }))
        )
        .catch(() =>
          setSummaryPreviews((prev) => ({ ...prev, [date]: 'No summary for this day.' }))
        );
    },
    [summaryPreviews]
  );
  const selectedRef = useRef(selected);
  selectedRef.current = selected;

  // Sync selected state with URL
  const setSelected = useCallback((range: DateRange | undefined) => {
    setSelectedState(range);
    if (range?.from && range?.to) {
      const params = new URLSearchParams();
      params.set('from', dateKey(range.from));
      params.set('to', dateKey(range.to));
      setSearchParams(params, { replace: true });
    }
  }, [setSearchParams]);

  // Sync state with URL on back/forward navigation
  useEffect(() => {
    const from = searchParams.get('from');
    const to = searchParams.get('to');
    if (from && to) {
      const fromDate = parseISO(from);
      const toDate = parseISO(to);
      if (!isNaN(fromDate.getTime()) && !isNaN(toDate.getTime())) {
        setSelectedState({ from: fromDate, to: toDate });
      }
    }
  }, [searchParams]);

  // Sync mobile single-day selection with range when switching views
  useEffect(() => {
    if (!isMobile && selected?.from) {
      // Switching to desktop - sync selectedDay to range's from
      setSelectedDay(selected.from);
    }
  }, [isMobile, selected?.from]);
  const [recordingsByDate, setRecordingsByDate] = useState<Map<string, Recording[]>>(new Map());
  const [loading, setLoading] = useState(false);
  const [todosByDate, setTodosByDate] = useState<{ date: string; todos: Todo[] }[]>([]);
  const [activeRecording, setActiveRecording] = useState<Recording | null>(null);
  const [calendarDays, setCalendarDays] = useState<CalendarDay[]>([]);
  const [incompleteTodoDates, setIncompleteTodoDates] = useState<Set<string>>(new Set());
  const [categoryFilter, setCategoryFilter] = useState<'all' | 'work' | 'personal' | 'not_meaningful'>('all');
  const [currentMonth, setCurrentMonth] = useState(() => new Date());
  // Track previous active recording so we can remove it when a new one arrives
  const prevActiveRef = useRef<Recording | null>(null);

  // Active recording polling
  const loadActive = useCallback(() => {
    api.getActiveRecording().then(setActiveRecording).catch(() => setActiveRecording(null));
  }, []);

  // Merge active recording into the correct day's recordings so it shows as a block in the day view.
  // Also removes the PREVIOUS active recording when it changes so finished recordings don't linger.
  useEffect(() => {
    const prev = prevActiveRef.current;
    setRecordingsByDate(next => {
      const map = new Map(next);

      // Remove the previous active recording from its date so finished recordings don't linger
      if (prev) {
        const prevDate = dateKey(toUTCDate(prev.timestamp));
        const existing = map.get(prevDate) ?? [];
        map.set(prevDate, existing.filter(r => r.id !== prev.id));
      }

      if (activeRecording) {
        const date = dateKey(toUTCDate(activeRecording.timestamp));
        const existing = map.get(date) ?? [];
        // Remove any recording with the same ID first (handles same-URL refresh)
        map.set(date, [...existing.filter(r => r.id !== activeRecording.id), activeRecording]);
      }

      return map;
    });
    prevActiveRef.current = activeRecording;
  }, [activeRecording]);

  // Shared scroll manager: all day-view scroll els registered here
  const scrollElsRef = useRef<Map<string, HTMLDivElement>>(new Map());
  const lastScrolledRef = useRef<string | null>(null);

  const handleDayViewMount = useCallback((date: string, el: HTMLDivElement) => {
    scrollElsRef.current.set(date, el);
  }, []);

  const handleDayViewScroll = useCallback((date: string, el: HTMLDivElement) => {
    // Ignore scroll events from columns we programmatically scrolled (feedback loop guard)
    if (lastScrolledRef.current === date) {
      lastScrolledRef.current = null;
      return;
    }
    const scrollTop = el.scrollTop;
    lastScrolledRef.current = date;
    for (const [otherDate, otherEl] of scrollElsRef.current) {
      if (otherDate !== date && otherEl) {
        otherEl.scrollTop = scrollTop;
      }
    }
  }, []);

  // Build ordered array of selected date strings — memoized so useEffect deps are stable.
  const fromTime = selected?.from instanceof Date ? selected.from.getTime() : undefined;
  const toTime = selected?.to instanceof Date ? selected.to.getTime() : undefined;
  const selectedDates = useMemo(() => {
    if (!selected?.from || !selected?.to) return [] as string[];
    const dates: string[] = [];
    let d = selected.from;
    while (d <= selected.to) {
      dates.push(dateKey(d));
      d = addDays(d, 1);
    }
    return dates;
  }, [fromTime, toTime]);

  // Fetch booked dates for current month view
  useEffect(() => {
    const year = currentMonth.getFullYear();
    const month = currentMonth.getMonth() + 1;
    api.getCalendar(year, month).then((data: { dates: CalendarDay[] }) => {
      setCalendarDays(data.dates);
    });
  }, [currentMonth]);

  // Fetch incomplete todos for the entire visible month (for dot indicators)
  useEffect(() => {
    const year = currentMonth.getFullYear();
    const month = currentMonth.getMonth() + 1;
    // Get all days in the month for dot indicators
    const daysInMonth = new Date(year, month, 0).getDate();
    const dates = Array.from({ length: daysInMonth }, (_, i) => {
      const d = new Date(year, month - 1, i + 1);
      return dateKey(d);
    });
    Promise.all(dates.map(date => api.getTodosForDate(date)))
      .then(results => {
        const incomplete = new Set<string>();
        dates.forEach((date, i) => {
          const todos: Todo[] = results[i].todos ?? [];
          if (todos.some((t: Todo) => !t.completed)) {
            incomplete.add(date);
          }
        });
        setIncompleteTodoDates(incomplete);
      });
  }, [currentMonth]);

  // Fetch recordings for all selected dates in parallel
  useEffect(() => {
 
 
    setLoading(true);
    Promise.all(selectedDates.map(date => api.getRecordings(date, categoryFilter === 'all' ? undefined : categoryFilter)))
      .then(results => {
        const map = new Map<string, Recording[]>();
        selectedDates.forEach((date, i) => {
          map.set(date, results[i].recordings ?? []);
        });
 
 
        setRecordingsByDate(map);
        setLoading(false);
      });
  }, [selectedDates, categoryFilter]);

  // Load todos for all selected dates
  useEffect(() => {
    if (selectedDates.length === 0) return;
    Promise.all(selectedDates.map(date => api.getTodosForDate(date)))
      .then(results => {
        const grouped = selectedDates.map((date, i) => ({
          date,
          todos: results[i].todos ?? [],
        })).filter(g => g.todos.length > 0);
        setTodosByDate(grouped);
      })
      .catch(() => { setTodosByDate([]); });
  }, [selectedDates]);
  // Active recording polling
  useEffect(() => { loadActive(); }, [loadActive]);
  useEffect(() => {
    const interval = setInterval(loadActive, 5000);
    return () => clearInterval(interval);
  }, [loadActive]);

  // Poll today's recordings and todos every 60s when today is in the selected range
  const todayStr = todayKey();
  const refreshToday = useCallback(() => {
    if (!selectedDates.includes(todayStr)) return;
    api.getRecordings(todayStr, categoryFilter === 'all' ? undefined : categoryFilter).then(
      (data: { recordings: Recording[] }) => {
        setRecordingsByDate(prev => {
          const map = new Map(prev);
          map.set(todayStr, data.recordings ?? []);
          return map;
        });
      }
    );
    api.getTodosForDate(todayStr).then((data: { todos: Todo[] }) => {
      setTodosByDate(prev => {
        const filtered = prev.filter(g => g.date !== todayStr);
        if (data.todos.length > 0) {
          filtered.push({ date: todayStr, todos: data.todos });
        }
        return filtered;
      });
    });
  }, [selectedDates, todayStr, categoryFilter]);

  useEffect(() => {
    const interval = setInterval(refreshToday, 60_000);
    return () => clearInterval(interval);
  }, [refreshToday]);

  const bookedDates = useMemo(() =>
    new Set(calendarDays.filter(d => d.count > 0).map(d => d.date)),
    [calendarDays]
  );

  // Track dates with incomplete todos for dot indicator
  const todoDates = useMemo(() =>
    incompleteTodoDates,
    [incompleteTodoDates]
  );

  function handlePreset(preset: 'today' | 'yesterday' | 'this-week' | 'last-week') {
    const today = new Date();
    switch (preset) {
      case 'today': {
        const next = { from: today, to: today };
        setSelected(next);
        selectedRef.current = next;
        setSelectedDay(today);
        break;
      }
      case 'yesterday': {
        const yesterday = addDays(today, -1);
        const next = { from: yesterday, to: yesterday };
        setSelected(next);
        selectedRef.current = next;
        setSelectedDay(yesterday);
        break;
      }
      case 'this-week': {
        const next = getThisWeekRange(weekStartsOn);
        setSelected(next);
        selectedRef.current = next;
        setSelectedDay(next.from);
        break;
      }
      case 'last-week': {
        const next = getLastWeekRange(weekStartsOn);
        setSelected(next);
        selectedRef.current = next;
        setSelectedDay(next.from);
        break;
      }
    }
  }
  function handleToggleTodo(todo: Todo) {
    const newCompleted = !todo.completed;
    api.completeTodo(todo.id, newCompleted).then(() => {
      setTodosByDate(prev =>
        prev.map(group => ({
          ...group,
          todos: group.todos.map(t =>
            t.id === todo.id
              ? { ...t, completed: newCompleted, completed_at: newCompleted ? new Date().toISOString() : null }
              : t
          ),
        }))
      );
    });
  }

  // Calendar only (for mobile drawer)
  // In mobile, use single day selection; in desktop, use range selection
  const handleMobileSelect = (day: Date | undefined) => {
    if (day) {
      setSelectedDay(day);
      setSelectedState({ from: day, to: day });
      onCalendarToggle();
    }
  };

  // Mobile calendar - single day selection
  const mobileCalendar = (
    <div className="calendar-sidebar">
      <div className="active-recording-panel">
        {activeRecording && (
          <Button
            variant="destructive"
            size="sm"
            className="w-full"
            onClick={async () => {
              if (!activeRecording) return;
              const sessionId = activeRecording.session_id;
              if (!sessionId) return;
              try {
                await api.endSession(sessionId);
                loadActive();
              } catch (err) {
                console.error('Failed to end session:', err);
              }
            }}
          >
            End Recording
          </Button>
        )}
        <Button size="sm" className="w-full" style={{ background: '#2c3e50', color: '#fff' }} onClick={() => setUploadOpen(true)}>
          Upload Recording
        </Button>
      </div>
      <ShadcnCalendar
        mode="single"
        selected={selectedDay}
        onSelect={handleMobileSelect}
        numberOfMonths={1}
        weekStartsOn={weekStartsOn}
        onMonthChange={setCurrentMonth}
        modifiers={{
          booked: (date) => bookedDates.has(dateKey(date)),
          todo: (date) => todoDates.has(dateKey(date)),
        }}
        modifiersClassNames={{
          booked: 'has-recording-dot',
          todo: 'has-todo-dot',
        }}
        className="w-full h-full"
        classNames={{
          months: 'flex w-full flex-col flex-1',
          month: 'w-full flex flex-col',
          week: 'flex w-full',
        }}
      />
    </div>
  );

  // Desktop calendar - range selection
  const desktopCalendar = (
    <div className="calendar-sidebar">
      <ShadcnCalendar
        mode="range"
        selected={selected}
        onSelect={setSelected}
        numberOfMonths={1}
        weekStartsOn={weekStartsOn}
        onMonthChange={setCurrentMonth}
        modifiers={{
          booked: (date) => bookedDates.has(dateKey(date)),
          todo: (date) => todoDates.has(dateKey(date)),
        }}
        modifiersClassNames={{
          booked: 'has-recording-dot',
          todo: 'has-todo-dot',
        }}
        className="w-full h-full"
        classNames={{
          months: 'flex w-full flex-col flex-1',
          month: 'w-full flex flex-col',
          week: 'flex w-full',
        }}
      />
    </div>
  );

  const calendarInDrawer = isMobile ? mobileCalendar : desktopCalendar;

  // Full sidebar content (calendar + todos - for desktop)
  const sidebarContent = (
    <div className="calendar-sidebar">
      <div className="active-recording-panel">
        {activeRecording && (
          <Button
            variant="destructive"
            size="sm"
            className="w-full"
            onClick={async () => {
              if (!activeRecording) return;
              const sessionId = activeRecording.session_id;
              if (!sessionId) return;
              try {
                await api.endSession(sessionId);
                loadActive();
              } catch (err) {
                console.error('Failed to end session:', err);
              }
            }}
          >
            End Recording
          </Button>
        )}
        <Button size="sm" className="w-full" style={{ background: '#2c3e50', color: '#fff' }} onClick={() => setUploadOpen(true)}>
          Upload Recording
        </Button>
      </div>
      <ShadcnCalendar
        mode="range"
        selected={selected}
        onSelect={setSelected}
        numberOfMonths={1}
        weekStartsOn={weekStartsOn}
        onMonthChange={setCurrentMonth}
        modifiers={{
          booked: (date) => bookedDates.has(dateKey(date)),
          todo: (date) => todoDates.has(dateKey(date)),
        }}
        modifiersClassNames={{
          booked: 'has-recording-dot',
          todo: 'has-todo-dot',
        }}
      />

      {todosByDate.length > 0 && (
        <div className="day-todos">
          {todosByDate.map(({ date, todos }) => (
            <div key={date} className="todo-date-group">
              <h3>{formatDateLabel(date)}</h3>
              <div className="todo-table-container">
                <Table>
                  <TableBody>
                    {todos.map(todo => (
                      <TableRow
                        key={todo.id}
                        className={todo.completed ? 'completed' : ''}
                      >
                        <TableCell className="w-8">
                          <Checkbox
                            id={`todo-${todo.id}-checkbox`}
                            checked={todo.completed}
                            onCheckedChange={() => handleToggleTodo(todo)}
                          />
                        </TableCell>
                        <TableCell className={todo.completed ? 'line-through text-muted-foreground' : 'font-medium'}>
                          {todo.task}
                        </TableCell>
                      </TableRow>
                    ))}
                  </TableBody>
                </Table>
              </div>
            </div>
          ))}
        </div>
      )}
    </div>
  );

  return (
    <div className="calendar-view">
      {/* Preset quick-select buttons */}
      <div className="calendar-presets">
        <ButtonGroup orientation="horizontal">
          <Button variant="outline" size="sm" onClick={() => handlePreset('yesterday')}>Yesterday</Button>
          <Button variant="outline" size="sm" onClick={() => handlePreset('today')}>Today</Button>
          {!isMobile && (
            <>
              <Button variant="outline" size="sm" onClick={() => handlePreset('this-week')}>This Week</Button>
              <Button variant="outline" size="sm" onClick={() => handlePreset('last-week')}>Last Week</Button>
            </>
          )}
        </ButtonGroup>
        <ButtonGroup orientation="horizontal">
          <Button variant={categoryFilter === 'all' ? 'selected' : 'outline'} size="sm" onClick={() => setCategoryFilter('all')}>Both</Button>
          <Button variant={categoryFilter === 'work' ? 'selected' : 'outline'} size="sm" onClick={() => setCategoryFilter('work')}>Work</Button>
          <Button variant={categoryFilter === 'personal' ? 'selected' : 'outline'} size="sm" onClick={() => setCategoryFilter('personal')}>Home</Button>
          {!isMobile && (
            <Button variant={categoryFilter === 'not_meaningful' ? 'selected' : 'outline'} size="sm" onClick={() => setCategoryFilter('not_meaningful')}>Other</Button>
          )}
        </ButtonGroup>
      </div>
      {isMobile ? (
        <div className="calendar-body calendar-body-mobile">
          {/* Day view stack - always visible on mobile */}
          <div className="day-views-scroll" style={{ flex: 1 }}>
            {loading ? (
              <p>Loading...</p>
            ) : selectedDates.length === 0 ? (
              <p>Select a date range to view recordings</p>
            ) : (
              <div className="day-views-row">
                {[...selectedDates].sort().map((date, i) => {
                  const isLeftmost = i === 0;
                  const isRightmost = i === selectedDates.length - 1;
                  const hourLabelPosition: 'left' | 'right' | 'none' =
                    selectedDates.length === 1
                      ? 'left'
                      : (isLeftmost ? 'left' : isRightmost ? 'right' : 'none');
                  return (
                    <div key={date} className="day-view-column">
                      <DayHeading
                        date={date}
                        onOpen={() => setSummaryDate(date)}
                        preview={summaryPreviews[date]}
                        onHover={() => handleHeadingHover(date)}
                      />
                      <DayView
                        date={date}
                        recordings={recordingsByDate.get(date) ?? []}
                        onRecordingClick={(id) => navigate(`/recording/${id}`)}
                        hourLabelPosition={hourLabelPosition}
                        onMount={handleDayViewMount}
                        onDayScroll={handleDayViewScroll}
                        isRightmost={isRightmost}
                      />
                    </div>
                  );
                })}
              </div>
            )}
          </div>
          {/* Backdrop - click to close */}
          {calendarOpen && (
            <div className="mobile-calendar-backdrop" onClick={onCalendarToggle} />
          )}
          {/* Slide-up calendar panel - appears above footer */}
          <div className={`mobile-calendar-panel ${calendarOpen ? 'open' : ''}`}>
            <div className="mobile-calendar-panel-content">
              {calendarInDrawer}
            </div>
          </div>

        </div>
      ) : (
        <div className="calendar-body">
          <div className="calendar-sidebar-wrap">
            <Separator orientation="vertical" className="sidebar-divider" />
            {sidebarContent}
          </div>

          {/* Day view stack */}
          <div className="day-views-scroll">
            {loading ? (
              <p>Loading...</p>
            ) : selectedDates.length === 0 ? (
              <p>Select a date range to view recordings</p>
            ) : (
              <div className="day-views-row">
                {[...selectedDates].sort().map((date, i) => {
                  const isLeftmost = i === 0;
                  const isRightmost = i === selectedDates.length - 1;
                  const hourLabelPosition: 'left' | 'right' | 'none' =
                    selectedDates.length === 1
                      ? 'left'
                      : (isLeftmost ? 'left' : isRightmost ? 'right' : 'none');
                  return (
                    <div key={date} className="day-view-column">
                      <DayHeading
                        date={date}
                        onOpen={() => setSummaryDate(date)}
                        preview={summaryPreviews[date]}
                        onHover={() => handleHeadingHover(date)}
                      />
                      <DayView
                        date={date}
                        recordings={recordingsByDate.get(date) ?? []}
                        onRecordingClick={(id) => navigate(`/recording/${id}`)}
                        hourLabelPosition={hourLabelPosition}
                        onMount={handleDayViewMount}
                        onDayScroll={handleDayViewScroll}
                        isRightmost={isRightmost}
                      />
                    </div>
                  );
                })}
              </div>
            )}
          </div>
        </div>
      )}

      <UploadModal open={uploadOpen} onOpenChange={setUploadOpen} />
      <DailySummaryModal date={summaryDate} onClose={() => setSummaryDate(null)} />
    </div>
  );
}
