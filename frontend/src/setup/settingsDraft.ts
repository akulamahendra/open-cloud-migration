import type { Schemas } from '../api/client';

// Form state of the setup wizard and its conversion to the PUT /api/v1/setup/settings body.
// Validation mirrors the backend rules so each step reports errors before submitting.

export type TlsMode = Schemas['TlsSettings']['mode'] & string;
export type LlmProvider = Schemas['LlmSettings']['provider'] & string;
export type PlatformSettings = Schemas['PlatformSettings'];
export type SettingsOut = Schemas['SettingsOut'];

export const TLS_MODES: readonly TlsMode[] = ['self_signed', 'acme', 'provided', 'proxy'];
export const LLM_PROVIDERS: readonly LlmProvider[] = ['ollama', 'openai', 'anthropic'];
export const MIN_PASSWORD_LENGTH = 12;

export interface AdminDraft {
  email: string;
  password: string;
  confirm: string;
  /** The install's one-time setup token; required when the server has one. */
  setupToken?: string;
}

export interface SettingsDraft {
  tls: {
    mode: TlsMode;
    hostname: string;
    acmeEmail: string;
    certificatePem: string;
    privateKeyPem: string;
    hasPrivateKey: boolean;
  };
  notifications: {
    emailEnabled: boolean;
    smtpHost: string;
    smtpPort: string;
    smtpUsername: string;
    smtpPassword: string;
    hasSmtpPassword: boolean;
    smtpStarttls: boolean;
    fromAddress: string;
    recipients: string;
    webhookEnabled: boolean;
    webhookUrl: string;
  webhookSecret: string;
  hasWebhookSecret: boolean;
  };
  llm: {
    enabled: boolean;
    provider: LlmProvider;
    baseUrl: string;
    model: string;
    apiKey: string;
    hasApiKey: boolean;
    externalConfirmed: boolean;
  };
}

/** Field name -> i18n key of the error message. */
export type FieldErrors = Record<string, string>;

export function emptyDraft(): SettingsDraft {
  return {
    tls: {
      mode: 'self_signed',
      hostname: '',
      acmeEmail: '',
      certificatePem: '',
      privateKeyPem: '',
      hasPrivateKey: false,
    },
    notifications: {
      emailEnabled: false,
      smtpHost: '',
      smtpPort: '587',
      smtpUsername: '',
      smtpPassword: '',
      hasSmtpPassword: false,
      smtpStarttls: true,
      fromAddress: '',
      recipients: '',
      webhookEnabled: false,
      webhookUrl: '',
    webhookSecret: '',
    hasWebhookSecret: false,
    },
    llm: {
      enabled: false,
      provider: 'ollama',
      baseUrl: '',
      model: '',
      apiKey: '',
      hasApiKey: false,
      externalConfirmed: false,
    },
  };
}

export function draftFromSettings(settings: SettingsOut): SettingsDraft {
  const { tls, notifications: n, llm } = settings;
  return {
    tls: {
      mode: tls.mode as TlsMode,
      hostname: tls.hostname ?? '',
      acmeEmail: tls.acme_email ?? '',
      certificatePem: tls.certificate_pem ?? '',
      privateKeyPem: '',
      hasPrivateKey: tls.has_private_key,
    },
    notifications: {
      emailEnabled: n.email_enabled,
      smtpHost: n.smtp_host ?? '',
      smtpPort: String(n.smtp_port),
      smtpUsername: n.smtp_username ?? '',
      smtpPassword: '',
      hasSmtpPassword: n.has_smtp_password,
      smtpStarttls: n.smtp_starttls,
      fromAddress: n.from_address ?? '',
      recipients: n.recipients.join(', '),
      webhookEnabled: n.webhook_enabled,
      webhookUrl: n.webhook_url ?? '',
    webhookSecret: '',
    hasWebhookSecret: n.has_webhook_secret,
    },
    llm: {
      enabled: llm.enabled,
      provider: llm.provider as LlmProvider,
      baseUrl: llm.base_url ?? '',
      model: llm.model ?? '',
      apiKey: '',
      hasApiKey: llm.has_api_key,
      externalConfirmed: llm.external_confirmed,
    },
  };
}

const orNull = (value: string): string | null => (value.trim() ? value.trim() : null);

export function splitRecipients(value: string): string[] {
  return value
    .split(/[,;\s]+/)
    .map((entry) => entry.trim())
    .filter(Boolean);
}

export function isEmail(value: string): boolean {
  return /^[^\s@]+@[^\s@]+$/.test(value.trim());
}

export function isHttpUrl(value: string): boolean {
  try {
    const url = new URL(value.trim());
    return url.protocol === 'http:' || url.protocol === 'https:';
  } catch {
    return false;
  }
}

/** Empty secrets are sent as null, which keeps the stored value. */
export function toRequest(draft: SettingsDraft): PlatformSettings {
  const { tls, notifications: n, llm } = draft;
  return {
    tls: {
      mode: tls.mode,
      hostname: orNull(tls.hostname),
      acme_email: orNull(tls.acmeEmail),
      certificate_pem: orNull(tls.certificatePem),
      private_key_pem: orNull(tls.privateKeyPem),
    },
    notifications: {
      email_enabled: n.emailEnabled,
      smtp_host: orNull(n.smtpHost),
      smtp_port: Number.parseInt(n.smtpPort, 10) || 587,
      smtp_username: orNull(n.smtpUsername),
      smtp_password: n.smtpPassword ? n.smtpPassword : null,
      smtp_starttls: n.smtpStarttls,
      from_address: orNull(n.fromAddress),
      recipients: splitRecipients(n.recipients),
      webhook_enabled: n.webhookEnabled,
      webhook_url: orNull(n.webhookUrl),
      webhook_secret: n.webhookSecret ? n.webhookSecret : null,
    },
    llm: {
      enabled: llm.enabled,
      provider: llm.provider,
      base_url: orNull(llm.baseUrl),
      model: orNull(llm.model),
      api_key: llm.apiKey ? llm.apiKey : null,
      external_confirmed: llm.enabled && llm.provider !== 'ollama' && llm.externalConfirmed,
    },
  };
}

export function validateAdmin(admin: AdminDraft): FieldErrors {
  const errors: FieldErrors = {};
  if (!isEmail(admin.email)) errors.email = 'validation.email';
  if (admin.password.length < MIN_PASSWORD_LENGTH) errors.password = 'validation.passwordLength';
  else if (admin.password !== admin.confirm) errors.confirm = 'validation.passwordMismatch';
  return errors;
}

export function validateTls({ tls }: SettingsDraft): FieldErrors {
  const errors: FieldErrors = {};
  const needsHost = tls.mode === 'acme' || tls.mode === 'provided';
  if (needsHost && !tls.hostname.trim()) errors.hostname = 'validation.required';
  if (tls.mode === 'acme' && !isEmail(tls.acmeEmail)) errors.acmeEmail = 'validation.email';
  if (tls.mode === 'provided') {
    if (!tls.certificatePem.trim()) errors.certificatePem = 'validation.required';
    if (!tls.privateKeyPem.trim() && !tls.hasPrivateKey) errors.privateKeyPem = 'validation.required';
  }
  return errors;
}

export function validateNotifications({ notifications: n }: SettingsDraft): FieldErrors {
  const errors: FieldErrors = {};
  if (n.emailEnabled) {
    if (!n.smtpHost.trim()) errors.smtpHost = 'validation.required';
    const port = Number(n.smtpPort);
    if (!Number.isInteger(port) || port < 1 || port > 65535) errors.smtpPort = 'validation.port';
    if (!isEmail(n.fromAddress)) errors.fromAddress = 'validation.email';
    if (!splitRecipients(n.recipients).every(isEmail)) errors.recipients = 'validation.recipients';
  }
  if (n.webhookEnabled && !isHttpUrl(n.webhookUrl)) errors.webhookUrl = 'validation.url';
  return errors;
}

export function validateLlm({ llm }: SettingsDraft): FieldErrors {
  const errors: FieldErrors = {};
  if (llm.enabled && llm.baseUrl.trim() && !isHttpUrl(llm.baseUrl)) errors.baseUrl = 'validation.url';
  // An external provider needs an API key (Req 19.2); a saved key is kept.
  if (llm.enabled && llm.provider !== 'ollama' && !llm.apiKey && !llm.hasApiKey) {
    errors.apiKey = 'validation.required';
  }
  return errors;
}

/** An external LLM_Provider sends prompts off the network, so the Admin must confirm it. */
export function needsExternalConfirmation({ llm }: SettingsDraft): boolean {
  return llm.enabled && llm.provider !== 'ollama' && !llm.externalConfirmed;
}
