import { useEffect, useRef, useState, type FormEvent } from 'react';
import { useTranslation } from 'react-i18next';
import { useNavigate } from 'react-router';
import { ApiError, api, unwrap } from '../api/client';
import { useAuth } from '../auth/AuthProvider';
import { ConfirmDialog } from '../components/ui/Dialog';
import { errorMessageKey } from '../lib/errors';
import { Loading } from '../routes/guards';
import {
  draftFromSettings,
  emptyDraft,
  needsExternalConfirmation,
  toRequest,
  validateAdmin,
  validateLlm,
  validateNotifications,
  validateTls,
  type AdminDraft,
  type FieldErrors,
  type SettingsDraft,
} from './settingsDraft';
import { useSetupStatus } from './SetupStatusProvider';
import { AdminStep, LlmStep, NotificationsStep, ReviewStep, TlsStep } from './steps';

export type StepId = 'admin' | 'tls' | 'notifications' | 'llm' | 'review';

export function wizardSteps(includeAdmin: boolean): StepId[] {
  const settings: StepId[] = ['tls', 'notifications', 'llm', 'review'];
  return includeAdmin ? ['admin', ...settings] : settings;
}

interface SetupWizardProps {
  /** First run: start by creating the Administrator. Otherwise edit the saved settings. */
  includeAdmin: boolean;
}

/** First-run setup wizard: Administrator, TLS, notifications, optional LLM_Provider (Req 27.6). */
export function SetupWizard({ includeAdmin }: SetupWizardProps) {
  const { t, i18n } = useTranslation();
  const auth = useAuth();
  const setup = useSetupStatus();
  const navigate = useNavigate();
  const [steps] = useState(() => wizardSteps(includeAdmin));
  const [index, setIndex] = useState(0);
  const [admin, setAdmin] = useState<AdminDraft>({ email: '', password: '', confirm: '' });
  const [adminEmail, setAdminEmail] = useState<string | null>(null);
  const [draft, setDraft] = useState<SettingsDraft | null>(includeAdmin ? emptyDraft() : null);
  const [errors, setErrors] = useState<FieldErrors>({});
  const [failure, setFailure] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [confirmOpen, setConfirmOpen] = useState(false);
  const headingRef = useRef<HTMLHeadingElement>(null);
  const firstRender = useRef(true);
  const step = steps[index] ?? 'review';

  useEffect(() => {
    if (includeAdmin) return;
    let active = true;
    unwrap(api.GET('/api/v1/setup/settings'))
      .then((settings) => active && setDraft(draftFromSettings(settings)))
      .catch((caught: unknown) => {
        if (!active) return;
        setDraft(emptyDraft());
        setFailure(errorMessageKey(caught, i18n));
      });
    return () => {
      active = false;
    };
  }, [includeAdmin, i18n]);

  // Move focus to the new step's heading so keyboard and screen-reader users follow along.
  useEffect(() => {
    if (firstRender.current) {
      firstRender.current = false;
      return;
    }
    headingRef.current?.focus();
  }, [index]);

  if (!draft) return <Loading />;
  const current = draft;

  function patch<K extends keyof SettingsDraft>(section: K) {
    return (change: Partial<SettingsDraft[K]>) =>
      setDraft((prev) => (prev ? { ...prev, [section]: { ...prev[section], ...change } } : prev));
  }

  function advance() {
    setErrors({});
    setFailure(null);
    setIndex((i) => Math.min(i + 1, steps.length - 1));
  }

  function back() {
    setErrors({});
    setFailure(null);
    setIndex((i) => Math.max(i - 1, 0));
  }

  async function createAdmin() {
    const found = validateAdmin(admin);
    setErrors(found);
    if (Object.keys(found).length) return;
    setBusy(true);
    setFailure(null);
    try {
      const session = await unwrap(
        api.POST('/api/v1/setup/admin', {
        body: {
          email: admin.email,
          password: admin.password,
          ...(admin.setupToken ? { setup_token: admin.setupToken } : {}),
        },
      }),
      );
      auth.acceptSession(session);
      setAdminEmail(admin.email.trim().toLowerCase());
      setAdmin({ email: admin.email, password: '', confirm: '' });
      void setup.refresh();
      advance();
    } catch (caught) {
      setFailure(errorMessageKey(caught, i18n));
      if (caught instanceof ApiError && caught.code === 'SETUP_COMPLETE') void setup.refresh();
    } finally {
      setBusy(false);
    }
  }

  async function finish() {
    setBusy(true);
    setFailure(null);
    try {
      await unwrap(api.PUT('/api/v1/setup/settings', { body: toRequest(current) }));
      await setup.refresh();
      void navigate('/', { replace: true });
    } catch (caught) {
      setFailure(errorMessageKey(caught, i18n));
      setBusy(false);
    }
  }

  function onSubmit(event: FormEvent) {
    event.preventDefault();
    if (busy) return;
    const validators: Partial<Record<StepId, (d: SettingsDraft) => FieldErrors>> = {
      tls: validateTls,
      notifications: validateNotifications,
      llm: validateLlm,
    };
    if (step === 'admin') return void createAdmin();
    if (step === 'review') return void finish();
    const found = validators[step]?.(current) ?? {};
    setErrors(found);
    if (Object.keys(found).length) return;
    if (step === 'llm' && needsExternalConfirmation(current)) {
      setConfirmOpen(true);
      return;
    }
    advance();
  }

  const hasErrors = Object.keys(errors).length > 0;
  const onTls = patch('tls');
  const onNotifications = patch('notifications');
  const onLlm = patch('llm');
  const title = t(`setup.steps.${step}`);

  return (
    <section className="card wizard" aria-labelledby="setup-step-title">
      <p className="eyebrow">{t('setup.title')}</p>
      <ol className="steps" aria-label={t('setup.progress')}>
        {steps.map((id, i) => (
          <li
            key={id}
            aria-current={i === index ? 'step' : undefined}
            className={i < index ? 'done' : i === index ? 'current' : undefined}
          >
            {t(`setup.steps.${id}`)}
          </li>
        ))}
      </ol>
      <h2 id="setup-step-title" ref={headingRef} tabIndex={-1}>
        {t('setup.stepHeading', { current: index + 1, total: steps.length, title })}
      </h2>
      {(failure || hasErrors) && (
        <p className="banner error" role="alert">
          {t(failure ?? 'validation.fixErrors')}
        </p>
      )}
      <form onSubmit={onSubmit} noValidate>
        {step === 'admin' && (
          <AdminStep value={admin} onChange={(c) => setAdmin((a) => ({ ...a, ...c }))} errors={errors} />
        )}
        {step === 'tls' && <TlsStep value={current.tls} onChange={onTls} errors={errors} />}
        {step === 'notifications' && (
          <NotificationsStep value={current.notifications} onChange={onNotifications} errors={errors} />
        )}
        {step === 'llm' && <LlmStep value={current.llm} onChange={onLlm} errors={errors} />}
        {step === 'review' && <ReviewStep draft={current} adminEmail={adminEmail} />}
        <div className="actions">
          {index > 0 && steps[index - 1] !== 'admin' && (
            <button type="button" className="button secondary" onClick={back} disabled={busy}>
              {t('common.back')}
            </button>
          )}
          <button type="submit" className="button primary" disabled={busy}>
            {t(
              step === 'admin'
                ? 'setup.admin.create'
                : step === 'review'
                  ? 'setup.finish'
                  : 'common.next',
            )}
          </button>
        </div>
      </form>
      <ConfirmDialog
        open={confirmOpen}
        onOpenChange={setConfirmOpen}
        title={t('setup.llm.confirmTitle')}
        description={t('setup.llm.confirmBody', {
          provider: t(`setup.llm.providers.${current.llm.provider}`),
        })}
        confirmLabel={t('setup.llm.confirmAccept')}
        cancelLabel={t('common.cancel')}
        onConfirm={() => {
          onLlm({ externalConfirmed: true });
          setConfirmOpen(false);
          advance();
        }}
      />
    </section>
  );
}
