import React, { useState, useEffect, useRef, lazy, Suspense } from 'react';
import { BrowserRouter, HashRouter, Routes, Route, Navigate, useNavigate, useLocation } from 'react-router-dom';
import { ProjectProvider, useProject } from './context/ProjectContext';
import { AuthProvider, useAuth } from './context/AuthContext';
import { ToastProvider, useToast } from './context/ToastContext';
import MainMenu from './pages/MainMenu';
import BackgroundEffects from './components/BackgroundEffects';
import LicensePage from './pages/LicensePage';
import LoginPage from './pages/LoginPage';
import SignupPage from './pages/SignupPage';
import ForgotPasswordPage from './pages/ForgotPasswordPage';
import LicenseGuard from './components/LicenseGuard';
import TitleBar from './components/TitleBar';
import UpdateManagerModal from './components/UpdateManagerModal';
import UpdateGate from './components/UpdateGate';
import ErrorBoundary from './components/ErrorBoundary';
import PageLoader from './components/PageLoader';
import { API_BASE_URL } from './config';
import { waitForBackend, canReplaceProject } from './utils/openProjectFile';
import { customConfirm } from './utils/dialogs';
import { manageFiles } from './web/filePicker';

// The big screens load when first opened, so the app starts without waiting for all of them
const ParcelCalculator = lazy(() => import('./pages/ParcelCalculator'));
const DataFiles = lazy(() => import('./pages/DataFiles'));
const WorkMode = lazy(() => import('./pages/WorkMode'));
const Plotting = lazy(() => import('./pages/Plotting'));
const Assistant = lazy(() => import('./pages/Assistant'));
const DxfImport = lazy(() => import('./pages/DxfImport'));
const AdminPanel = lazy(() => import('./pages/AdminPanel'));

// ── Inner component with routing + file-open handling ────────────────────────
function AppContent() {
  const navigate = useNavigate();
  const location = useLocation();
  const { user, loading } = useAuth();
  const toast = useToast();
  const {
    loadProjectData,
    projectPath,
    hasUnsavedChanges,
    saveActiveProject
  } = useProject();

  // The website has a stand-in electronAPI, but no window frame or desktop updater
  const isElectron = typeof window !== 'undefined' && !!window.electronAPI && !window.electronAPI.isWeb;

  // Append is-electron class to body when in Electron mode
  useEffect(() => {
    if (isElectron) {
      document.body.classList.add('is-electron');
    } else {
      document.body.classList.remove('is-electron');
    }
  }, [isElectron]);

  // Redirect to login if not authenticated (both demo and premium require login)
  useEffect(() => {
    if (!loading && !user) {
      const publicPaths = ['/login', '/signup', '/forgot-password'];
      if (!publicPaths.includes(location.pathname)) {
        navigate('/login');
      }
    }
  }, [user, loading, location.pathname, navigate]);

  // Open double-clicked project files. The ref gives the async code below the current values.
  const latest = useRef(null);
  latest.current = { loadProjectData, projectPath, hasUnsavedChanges, saveActiveProject, navigate, toast, path: location.pathname };
  const openingFile = useRef(false);

  useEffect(() => {
    // Nothing is taken before login: the file stays waiting and opens right after it
    if (!window.electronAPI?.takePendingProjectFile || loading || !user) return;

    const openFile = async (filePath) => {
      try {
        const replace = await canReplaceProject({
          hasUnsavedChanges: latest.current.hasUnsavedChanges,
          projectPath: latest.current.projectPath,
          save: () => latest.current.saveActiveProject(),
          confirm: () => customConfirm(`The open project has unsaved changes that will be lost.\n\nOpen ${filePath} anyway?`),
        });
        if (!replace) return;

        const res = await fetch(`${API_BASE_URL}/api/project/load`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ filePath }),
        });
        if (!res.ok) {
          const err = await res.json().catch(() => ({}));
          throw new Error(err?.error || 'Failed to load project');
        }
        const { projectData } = await res.json();

        // Close the current screen first, so nothing it remembers (such as its save path) reaches the new project
        if (latest.current.path !== '/') {
          latest.current.navigate('/');
          await new Promise((resolve) => setTimeout(resolve, 100));
        }
        latest.current.loadProjectData(projectData, filePath);

        const hasCad = Boolean(projectData.cadFilePath || (projectData.cadEntities && projectData.cadEntities.length > 0) || projectData.cadFileName);
        latest.current.navigate(hasCad ? '/dxf-import' : '/parcel-calculator');
        latest.current.toast.success(`✅ Opened: ${projectData.projectName || 'Untitled'}`);

        setTimeout(() => {
          const inp = document.querySelector('input[placeholder="Enter parcel number"]');
          if (inp) { inp.focus(); inp.select(); }
        }, 500);
      } catch (err) {
        latest.current.toast.error(`❌ Could not open project: ${err.message}`);
      }
    };

    const openPendingFiles = async () => {
      if (openingFile.current) return;
      openingFile.current = true;
      try {
        if (!await waitForBackend(fetch, `${API_BASE_URL}/api/health`)) {
          latest.current.toast.error('❌ Could not open project: the Parcel Tools engine did not start.');
          return;
        }
        let filePath;
        while ((filePath = await window.electronAPI.takePendingProjectFile())) {
          await openFile(filePath);
        }
      } finally {
        openingFile.current = false;
      }
    };

    window.electronAPI.onLoadProjectFile(openPendingFiles);
    openPendingFiles();

    return () => window.electronAPI.removeLoadProjectFileListener();
  }, [user, loading]);

  return (
    <div className="flex flex-col h-full overflow-hidden w-full relative">
      {isElectron && <TitleBar />}
      {window.electronAPI?.isWeb && user && location.pathname === '/' && (
        <button type="button" onClick={manageFiles} className="web-btn web-my-files">📁 My files</button>
      )}
      <div className="flex-1 overflow-hidden relative w-full">
        <BackgroundEffects />

        {/* Global End-to-End Update Manager UI */}
        {isElectron && <UpdateManagerModal />}
        <UpdateGate />

        {/* A crash on one screen shows a message instead of a black window; moving to another screen clears it */}
        <ErrorBoundary key={location.pathname}>
        {/* Each page fades in. Opacity only: a transform here would misplace full-screen dialogs. */}
        <div className="page-fade h-full w-full">
        <Suspense fallback={<PageLoader />}>
        <Routes>
          {/* Public routes */}
          <Route path="/login"  element={<LoginPage />} />
          <Route path="/signup" element={<SignupPage />} />
          <Route path="/forgot-password" element={<ForgotPasswordPage />} />
          <Route path="/license" element={<LicensePage />} />

          {/* Admin route — accessible to admin users */}
          <Route path="/admin" element={
            loading ? null : (user && (user.isAdmin || user.email === 'nsayegh2003@yahoo.com') ? <AdminPanel /> : <Navigate to="/" replace />)
          } />

          {/* Protected routes — wrapped in LicenseGuard */}
          <Route path="/" element={
            <LicenseGuard><MainMenu /></LicenseGuard>
          } />
          <Route path="/assistant" element={
            <LicenseGuard><Assistant /></LicenseGuard>
          } />
          <Route path="/parcel-calculator" element={
            <LicenseGuard><ParcelCalculator /></LicenseGuard>
          } />
          <Route path="/data-files" element={
            <LicenseGuard><DataFiles /></LicenseGuard>
          } />
          <Route path="/work-mode" element={
            <LicenseGuard><WorkMode /></LicenseGuard>
          } />
          <Route path="/plotting" element={
            <LicenseGuard><Plotting /></LicenseGuard>
          } />
          <Route path="/dxf-import" element={
            <LicenseGuard><DxfImport /></LicenseGuard>
          } />

          <Route path="*" element={<Navigate to="/" replace />} />
        </Routes>
        </Suspense>
        </div>
        </ErrorBoundary>
      </div>
    </div>
  );
}

// ── Loading screen ───────────────────────────────────────────────────────────
function SplashScreen() {
  return (
    <div className="page-container items-center justify-center bg-dark-900">
      <div className="flex flex-col items-center gap-5">
        {/* Animated logo */}
        <div className="relative">
          <div className="w-20 h-20 rounded-2xl bg-gradient-to-br from-primary to-primary-dark
                          flex items-center justify-center shadow-glow animate-pulse-glow">
            <span className="text-4xl">📐</span>
          </div>
          {/* Rotating ring */}
          <div className="absolute -inset-2 rounded-[20px] border-2 border-primary/30
                          border-t-primary animate-spin" style={{ animationDuration: '1.5s' }} />
        </div>

        <div className="text-center">
          <h1 className="text-2xl font-bold gradient-text">PARCEL TOOLS</h1>
          <p className="text-dark-400 text-sm mt-1">Professional Surveying Software</p>
        </div>

        <div className="flex gap-1.5 mt-2">
          {[0, 1, 2].map(i => (
            <div key={i}
              className="w-2 h-2 rounded-full bg-primary/60 animate-bounce"
              style={{ animationDelay: `${i * 0.15}s` }}
            />
          ))}
        </div>
      </div>
    </div>
  );
}

// ── Root App ────────────────────────────────────────────────────────────────
function App() {
  const isElectron = typeof window !== 'undefined' && !!window.electronAPI;
  const Router = isElectron ? HashRouter : BrowserRouter;
  const [ready, setReady] = useState(false);

  useEffect(() => {
    // Give the backend a moment to boot up
    const t = setTimeout(() => setReady(true), 600);
    return () => clearTimeout(t);
  }, []);

  if (!ready) return <SplashScreen />;

  return (
    <AuthProvider>
      <ToastProvider>
        <ProjectProvider>
          <Router future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
            <AppContent />
          </Router>
        </ProjectProvider>
      </ToastProvider>
    </AuthProvider>
  );
}

export default App;
