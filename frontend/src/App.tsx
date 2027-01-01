import { lazy, Suspense } from 'react';
import { DirectionProvider } from '@radix-ui/react-direction';
import { useTranslation } from 'react-i18next';
import { BrowserRouter, Route, Routes } from 'react-router';
const AISettingsPage = lazy(() => import('./ai/AISettingsPage').then(m => ({ default: m.AISettingsPage })));
import { AuthProvider } from './auth/AuthProvider';
import { AppShell, SETUP_PATH } from './components/AppShell';
const BatchesPage = lazy(() => import('./jobs/BatchesPage').then(m => ({ default: m.BatchesPage })));
const RollbackPage = lazy(() => import('./jobs/RollbackPage').then(m => ({ default: m.RollbackPage })));
const SchedulePage = lazy(() => import('./jobs/SchedulePage').then(m => ({ default: m.SchedulePage })));
const AuditPage = lazy(() => import('./compliance/AuditPage').then(m => ({ default: m.AuditPage })));
const ResidencyPage = lazy(() => import('./compliance/ResidencyPage').then(m => ({ default: m.ResidencyPage })));
const SaaSPage = lazy(() => import('./saas/SaaSPage').then(m => ({ default: m.SaaSPage })));
const JobReportsPage = lazy(() => import('./reports/JobReportsPage').then(m => ({ default: m.JobReportsPage })));
const MappingsPage = lazy(() => import('./mapping/MappingsPage').then(m => ({ default: m.MappingsPage })));
const RegistryPage = lazy(() => import('./pages/RegistryPage').then(m => ({ default: m.RegistryPage })));
import { HomePage } from './pages/HomePage';
import { LoginPage } from './pages/LoginPage';
import { NotFoundPage } from './pages/NotFoundPage';
const OidcCallbackPage = lazy(() => import('./pages/OidcCallbackPage').then(m => ({ default: m.OidcCallbackPage })));
const PlanPage = lazy(() => import('./plans/PlanPage').then(m => ({ default: m.PlanPage })));
const PlansPage = lazy(() => import('./plans/PlansPage').then(m => ({ default: m.PlansPage })));
import { RequireAuth } from './routes/guards';
const SetupPage = lazy(() => import('./setup/SetupPage').then(m => ({ default: m.SetupPage })));
import { SetupStatusProvider } from './setup/SetupStatusProvider';
const ChatPage = lazy(() => import('./assistant/ChatPage').then(m => ({ default: m.ChatPage })));
const MigrationWizardPage = lazy(() => import('./wizard/MigrationWizardPage').then(m => ({ default: m.MigrationWizardPage })));
import type { Permission } from './auth/AuthProvider';

const AUDIT_READ: Permission = 'audit:read';
const SETTINGS_MANAGE: Permission = 'settings:manage';
const PLANS_READ: Permission = 'plans:read';
const PLANS_WRITE: Permission = 'plans:write';

export function AppRoutes() {
  return (
    <Routes>
      <Route element={<AppShell />}>
        <Route path={SETUP_PATH} element={<SetupPage />} />
        <Route path="/login" element={<LoginPage />} />
        <Route path="/login/callback" element={<OidcCallbackPage />} />
        <Route element={<RequireAuth />}>
          <Route index element={<HomePage />} />
          <Route path="/jobs/:jobId/mappings" element={<MappingsPage />} />
          <Route path="/jobs/:jobId/batches" element={<BatchesPage />} />
          <Route path="/jobs/:jobId/batches/:batchId/rollback" element={<RollbackPage />} />
          <Route path="/jobs/:jobId/schedule" element={<SchedulePage />} />
          <Route path="/jobs/:jobId/reports" element={<JobReportsPage />} />
        </Route>
        <Route element={<RequireAuth permission={PLANS_READ} />}>
          <Route path="/plans" element={<PlansPage />} />
          <Route path="/plans/:planId" element={<PlanPage />} />
        </Route>
        <Route element={<RequireAuth permission={PLANS_WRITE} />}>
          <Route path="/wizard" element={<MigrationWizardPage />} />
          <Route path="/assistant" element={<ChatPage />} />
        </Route>
        <Route element={<RequireAuth permission={AUDIT_READ} />}>
          <Route path="/audit" element={<AuditPage />} />
        </Route>
        <Route element={<RequireAuth permission={SETTINGS_MANAGE} />}>
          <Route path="/settings/residency" element={<ResidencyPage />} />
          <Route path="/saas" element={<SaaSPage />} />
          <Route path="/settings/registry" element={<RegistryPage />} />
          <Route path="/settings/ai" element={<AISettingsPage />} />
        </Route>
        <Route path="*" element={<NotFoundPage />} />
      </Route>
    </Routes>
  );
}

export function App() {
  const { i18n } = useTranslation();
  // Radix primitives read the direction for arrow-key navigation and placement (Req 28.6).
  const dir = i18n.dir(i18n.resolvedLanguage ?? i18n.language);
  return (
    <DirectionProvider dir={dir}>
      <SetupStatusProvider>
        <AuthProvider>
          <BrowserRouter>
            <Suspense fallback={<progress />}><AppRoutes /></Suspense>
          </BrowserRouter>
        </AuthProvider>
      </SetupStatusProvider>
    </DirectionProvider>
  );
}
