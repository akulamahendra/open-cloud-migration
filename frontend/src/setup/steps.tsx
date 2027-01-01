import { useTranslation } from 'react-i18next';
import { CheckboxField, TextAreaField, TextField } from '../components/Field';
import { Select } from '../components/ui/Select';
import { Tabs, type TabItem } from '../components/ui/Tabs';
import {
  LLM_PROVIDERS,
  MIN_PASSWORD_LENGTH,
  TLS_MODES,
  type AdminDraft,
  type FieldErrors,
  type LlmProvider,
  type SettingsDraft,
  type TlsMode,
} from './settingsDraft';

type Section<K extends keyof SettingsDraft> = SettingsDraft[K];

const EMAIL_FIELDS = ['smtpHost', 'smtpPort', 'fromAddress', 'recipients'] as const;

interface StepProps<T> {
  value: T;
  onChange(patch: Partial<T>): void;
  errors: FieldErrors;
}

/** Translates each field error; `options` supplies interpolation values. */
function useErrorMessages(errors: FieldErrors, options?: Record<string, unknown>) {
  const { t } = useTranslation();
  const messages: Partial<Record<string, string>> = {};
  for (const [field, key] of Object.entries(errors)) messages[field] = t(key, options);
  return messages;
}

export function AdminStep({ value, onChange, errors }: StepProps<AdminDraft>) {
  const { t } = useTranslation();
  const error = useErrorMessages(errors, { min: MIN_PASSWORD_LENGTH });
  return (
    <>
      <p>{t('setup.admin.intro')}</p>
      <TextField
        id="admin-email"
        label={t('auth.email')}
        type="email"
        autoComplete="username"
        required
        value={value.email}
        error={error.email}
        onChange={(event) => onChange({ email: event.target.value })}
      />
      <TextField
        id="admin-password"
        label={t('auth.password')}
        type="password"
        autoComplete="new-password"
        required
        minLength={MIN_PASSWORD_LENGTH}
        hint={t('setup.admin.passwordHint', { min: MIN_PASSWORD_LENGTH })}
        value={value.password}
        error={error.password}
        onChange={(event) => onChange({ password: event.target.value })}
      />
      <TextField
        id="admin-confirm"
        label={t('setup.admin.confirm')}
        type="password"
        autoComplete="new-password"
        required
        value={value.confirm}
        error={error.confirm}
        onChange={(event) => onChange({ confirm: event.target.value })}
      />
      <TextField
        id="admin-setup-token"
        label={t('setup.admin.setupToken')}
        type="password"
        autoComplete="off"
        hint={t('setup.admin.setupTokenHint')}
        value={value.setupToken ?? ''}
        onChange={(event) => onChange({ setupToken: event.target.value })}
      />
    </>
  );
}

export function TlsStep({ value, onChange, errors }: StepProps<Section<'tls'>>) {
  const { t } = useTranslation();
  const error = useErrorMessages(errors);
  const options = TLS_MODES.map((mode) => ({ value: mode, label: t(`setup.tls.modes.${mode}`) }));
  return (
    <>
      <p>{t('setup.tls.intro')}</p>
      <Select
        id="tls-mode"
        label={t('setup.tls.mode')}
        value={value.mode}
        options={options}
        description={t(`setup.tls.modeHints.${value.mode}`)}
        onValueChange={(mode) => onChange({ mode: mode as TlsMode })}
      />
      {(value.mode === 'acme' || value.mode === 'provided') && (
        <TextField
          id="tls-hostname"
          label={t('setup.tls.hostname')}
          required
          value={value.hostname}
          error={error.hostname}
          onChange={(event) => onChange({ hostname: event.target.value })}
        />
      )}
      {value.mode === 'acme' && (
        <TextField
          id="tls-acme-email"
          label={t('setup.tls.acmeEmail')}
          type="email"
          required
          value={value.acmeEmail}
          error={error.acmeEmail}
          onChange={(event) => onChange({ acmeEmail: event.target.value })}
        />
      )}
      {value.mode === 'provided' && (
        <>
          <TextAreaField
            id="tls-certificate"
            label={t('setup.tls.certificate')}
            rows={4}
            required
            spellCheck={false}
            value={value.certificatePem}
            error={error.certificatePem}
            onChange={(event) => onChange({ certificatePem: event.target.value })}
          />
          <TextAreaField
            id="tls-private-key"
            label={t('setup.tls.privateKey')}
            rows={4}
            required={!value.hasPrivateKey}
            spellCheck={false}
            autoComplete="off"
            hint={value.hasPrivateKey ? t('setup.secretStored') : undefined}
            value={value.privateKeyPem}
            error={error.privateKeyPem}
            onChange={(event) => onChange({ privateKeyPem: event.target.value })}
          />
        </>
      )}
    </>
  );
}

export function NotificationsStep({ value, onChange, errors }: StepProps<Section<'notifications'>>) {
  const { t } = useTranslation();
  const error = useErrorMessages(errors);
  const email = (
    <>
      <CheckboxField
        id="notify-email-enabled"
        label={t('setup.notifications.emailEnabled')}
        checked={value.emailEnabled}
        onChange={(emailEnabled) => onChange({ emailEnabled })}
      />
      {value.emailEnabled && (
        <>
          <TextField
            id="notify-smtp-host"
            label={t('setup.notifications.smtpHost')}
            required
            value={value.smtpHost}
            error={error.smtpHost}
            onChange={(event) => onChange({ smtpHost: event.target.value })}
          />
          <TextField
            id="notify-smtp-port"
            label={t('setup.notifications.smtpPort')}
            inputMode="numeric"
            required
            value={value.smtpPort}
            error={error.smtpPort}
            onChange={(event) => onChange({ smtpPort: event.target.value })}
          />
          <CheckboxField
            id="notify-smtp-starttls"
            label={t('setup.notifications.starttls')}
            checked={value.smtpStarttls}
            onChange={(smtpStarttls) => onChange({ smtpStarttls })}
          />
          <TextField
            id="notify-smtp-username"
            label={t('setup.notifications.smtpUsername')}
            autoComplete="off"
            value={value.smtpUsername}
            onChange={(event) => onChange({ smtpUsername: event.target.value })}
          />
          <TextField
            id="notify-smtp-password"
            label={t('setup.notifications.smtpPassword')}
            type="password"
            autoComplete="new-password"
            hint={value.hasSmtpPassword ? t('setup.secretStored') : undefined}
            value={value.smtpPassword}
            onChange={(event) => onChange({ smtpPassword: event.target.value })}
          />
          <TextField
            id="notify-from"
            label={t('setup.notifications.fromAddress')}
            type="email"
            required
            value={value.fromAddress}
            error={error.fromAddress}
            onChange={(event) => onChange({ fromAddress: event.target.value })}
          />
          <TextField
            id="notify-recipients"
            label={t('setup.notifications.recipients')}
            hint={t('setup.notifications.recipientsHint')}
            value={value.recipients}
            error={error.recipients}
            onChange={(event) => onChange({ recipients: event.target.value })}
          />
        </>
      )}
    </>
  );
  const webhook = (
    <>
      <CheckboxField
        id="notify-webhook-enabled"
        label={t('setup.notifications.webhookEnabled')}
        checked={value.webhookEnabled}
        onChange={(webhookEnabled) => onChange({ webhookEnabled })}
      />
      {value.webhookEnabled && (
        <TextField
          id="notify-webhook-url"
          label={t('setup.notifications.webhookUrl')}
          type="url"
          required
          value={value.webhookUrl}
          error={error.webhookUrl}
          onChange={(event) => onChange({ webhookUrl: event.target.value })}
        />
      )}
      {value.webhookEnabled && (
        <TextField
          id="notify-webhook-secret"
          label={t('setup.notifications.webhookSecret')}
          type="password"
          autoComplete="new-password"
          hint={
            value.hasWebhookSecret
              ? t('setup.secretStored')
              : t('setup.notifications.webhookSecretHint')
          }
          value={value.webhookSecret}
          onChange={(event) => onChange({ webhookSecret: event.target.value })}
        />
      )}
    </>
  );
  const tabs: TabItem[] = [
    { value: 'email', label: t('setup.notifications.email'), content: email },
    { value: 'webhook', label: t('setup.notifications.webhook'), content: webhook },
  ];
  // After a failed Next, open the tab that holds the first error.
  const emailHasError = EMAIL_FIELDS.some((field) => errors[field]);
  const openTab = errors.webhookUrl && !emailHasError ? 'webhook' : 'email';
  return (
    <>
      <p>{t('setup.notifications.intro')}</p>
      <Tabs key={openTab} label={t('setup.notifications.channels')} defaultValue={openTab} items={tabs} />
    </>
  );
}

export function LlmStep({ value, onChange, errors }: StepProps<Section<'llm'>>) {
  const { t } = useTranslation();
  const error = useErrorMessages(errors);
  const options = LLM_PROVIDERS.map((provider) => ({
    value: provider,
    label: t(`setup.llm.providers.${provider}`),
  }));
  return (
    <>
      <p>{t('setup.llm.intro')}</p>
      <CheckboxField
        id="llm-enabled"
        label={t('setup.llm.enabled')}
        hint={t('setup.llm.optional')}
        checked={value.enabled}
        onChange={(enabled) => onChange({ enabled })}
      />
      {value.enabled && (
        <>
          <Select
            id="llm-provider"
            label={t('setup.llm.provider')}
            value={value.provider}
            options={options}
            description={t(value.provider === 'ollama' ? 'setup.llm.localHint' : 'setup.llm.externalHint')}
            onValueChange={(provider) =>
              onChange({ provider: provider as LlmProvider, externalConfirmed: false })
            }
          />
          <TextField
            id="llm-base-url"
            label={t('setup.llm.baseUrl')}
            type="url"
            hint={t('setup.llm.baseUrlHint')}
            value={value.baseUrl}
            error={error.baseUrl}
            onChange={(event) => onChange({ baseUrl: event.target.value })}
          />
          <TextField
            id="llm-model"
            label={t('setup.llm.model')}
            value={value.model}
            onChange={(event) => onChange({ model: event.target.value })}
          />
          {value.provider !== 'ollama' && (
            <TextField
              id="llm-api-key"
              label={t('setup.llm.apiKey')}
              type="password"
              autoComplete="off"
              required={!value.hasApiKey}
              hint={value.hasApiKey ? t('setup.secretStored') : undefined}
              value={value.apiKey}
              error={error.apiKey}
              onChange={(event) => onChange({ apiKey: event.target.value })}
            />
          )}
        </>
      )}
    </>
  );
}

const yesNo = (t: (key: string) => string, value: boolean) => t(value ? 'common.yes' : 'common.no');

export function ReviewStep({ draft, adminEmail }: { draft: SettingsDraft; adminEmail: string | null }) {
  const { t } = useTranslation();
  const { tls, notifications: n, llm } = draft;
  const rows: [string, string][] = [
    ...(adminEmail ? ([[t('setup.review.admin'), adminEmail]] as [string, string][]) : []),
    [t('setup.tls.mode'), t(`setup.tls.modes.${tls.mode}`)],
    ...(tls.hostname ? ([[t('setup.tls.hostname'), tls.hostname]] as [string, string][]) : []),
    [t('setup.notifications.email'), yesNo(t, n.emailEnabled)],
    [t('setup.notifications.webhook'), yesNo(t, n.webhookEnabled)],
    [
      t('setup.review.assistant'),
      llm.enabled ? t(`setup.llm.providers.${llm.provider}`) : t('setup.review.assistantOff'),
    ],
  ];
  return (
    <>
      <p>{t('setup.review.intro')}</p>
      <dl className="summary">
        {rows.map(([term, detail]) => (
          <div key={term}>
            <dt>{term}</dt>
            <dd>{detail}</dd>
          </div>
        ))}
      </dl>
    </>
  );
}
