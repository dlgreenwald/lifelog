import { BrowserRouter, Routes, Route, Link, Navigate } from 'react-router-dom';
import { AuthProvider, useAuth } from './auth/AuthContext';
import ProtectedRoute from './auth/ProtectedRoute';
import LoginPage from './pages/LoginPage';
import CallbackPage from './pages/CallbackPage';
import Calendar from './components/Calendar';
import RecordingDetail from './components/RecordingDetail';
import TodoList from './components/TodoList';
import DecisionsList from './components/DecisionsList';
import SpeakerLabel from './components/SpeakerLabel';
import SettingsPage from './pages/SettingsPage';
import SearchPage from './pages/SearchPage';
import { ThemeProvider } from './components/theme-provider';
import { useTheme } from 'next-themes';
import { MobileNav } from './components/MobileNav';
import { setAuthProvider } from './api/client';
import { useEffect, useState } from 'react';
import { useIsMobile } from './hooks/use-mobile';
import { FontAwesomeIcon } from '@fortawesome/react-fontawesome';
import { faSearch } from '@fortawesome/free-solid-svg-icons';
import { setTimezone } from './utils/format';
import { api } from './api/client';

function AppRoutes() {
  const { user, getAccessToken, userManager } = useAuth();
  const isMobile = useIsMobile();
  const [calendarOpen, setCalendarOpen] = useState(false);
  const [weekStartsOn, setWeekStartsOn] = useState<0 | 6>(0);
  useEffect(() => {
    setAuthProvider(getAccessToken, userManager);
  }, [getAccessToken, userManager]);
  useEffect(() => {
    if (!user) return;
    api.getSettings().then((settings) => {
      setTimezone(settings.timezone);
      setWeekStartsOn(settings.start_of_week === 'saturday' ? 6 : 0);
    });
  }, [user]);

  return (
    <div className="app">
      {user && !isMobile && (
        <header>
          <h1>LifeLog</h1>
          <nav>
            <Link to="/">Calendar</Link>
            <Link to="/todos">TODOs</Link>
            <Link to="/decisions">Decisions</Link>
            <Link to="/speakers">Speakers</Link>
            <Link to="/settings">Settings</Link>
            <Link to="/search" className="search-trigger">
              <FontAwesomeIcon icon={faSearch} />
            </Link>
          </nav>
        </header>
      )}
      <main>
        <Routes>
          <Route path="/login" element={user ? <Navigate to="/" replace /> : <LoginPage />} />
          <Route path="/callback" element={<CallbackPage />} />
          <Route path="/" element={<ProtectedRoute><Calendar calendarOpen={calendarOpen} onCalendarToggle={() => setCalendarOpen(o => !o)} weekStartsOn={weekStartsOn} /></ProtectedRoute>} />
          <Route path="/recording/:id" element={<ProtectedRoute><RecordingDetail /></ProtectedRoute>} />
          <Route path="/todos" element={<ProtectedRoute><TodoList /></ProtectedRoute>} />
          <Route path="/decisions" element={<ProtectedRoute><DecisionsList /></ProtectedRoute>} />
          <Route path="/speakers" element={<ProtectedRoute><SpeakerLabel /></ProtectedRoute>} />
          <Route path="/settings" element={<ProtectedRoute><SettingsPage /></ProtectedRoute>} />
          <Route path="/search" element={<ProtectedRoute><SearchPage /></ProtectedRoute>} />
        </Routes>
      </main>
      {user && isMobile && (
        <MobileNav onCalendarToggle={() => setCalendarOpen(o => !o)} />
      )}
    </div>
  );
}

export default function App() {
  return (
    <ThemeProvider attribute="data-theme" defaultTheme="system" storageKey="vite-ui-theme">
      <DarkModeSync />
      <BrowserRouter>
        <AuthProvider>
          <AppRoutes />
        </AuthProvider>
      </BrowserRouter>
    </ThemeProvider>
  );
}

function DarkModeSync() {
  const { resolvedTheme } = useTheme();
  useEffect(() => {
    if (resolvedTheme === 'dark') {
      document.documentElement.classList.add('dark');
    } else {
      document.documentElement.classList.remove('dark');
    }
  }, [resolvedTheme]);
  // Static .dark class forces Tailwind JIT to generate all dark: variants
  // (JIT only emits dark: CSS when .dark exists statically in source)
  return <div className="dark" style={{ display: 'none' }} aria-hidden="true" />;
}
