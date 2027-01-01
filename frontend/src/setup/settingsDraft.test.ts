import { describe, expect, it } from 'vitest';

import {
  draftFromSettings,
  emptyDraft,
  isEmail,
  isHttpUrl,
  needsExternalConfirmation,
  splitRecipients,
  toRequest,
  validateAdmin,
  validateLlm,
  validateNotifications,
  validateTls,
  type SettingsDraft,
  type SettingsOut,
} from './settingsDraft';

// Requirement 27.6: the setup wizard configures the Administrator, TLS, notifications,
// and an optional LLM_Provider. These rules mirror the backend validation.

type Patch = { [K in keyof SettingsDraft]?: Partial<SettingsDraft[K]> };

function draft(patch: Patch = {}): SettingsDraft {
  const base = emptyDraft();
  return {
    tls: { ...base.tls, ...patch.tls },
    notifications: { ...base.notifications, ...patch.notifications },
    llm: { ...base.llm, ...patch.llm },
  };
}

describe('helpers', () => {
  it('splits recipients on commas, semicolons, and whitespace', () => {
    expect(splitRecipients(' a@x.io, b@x.io;c@x.io\n d@x.io ,, ')).toEqual([
      'a@x.io',
      'b@x.io',
      'c@x.io',
      'd@x.io',
    ]);
    expect(splitRecipients('')).toEqual([]);
  });

  it('checks email addresses and http(s) URLs', () => {
    expect(isEmail(' admin@example.com ')).toBe(true);
    expect(isEmail('admin@')).toBe(false);
    expect(isEmail('a b@example.com')).toBe(false);
    expect(isHttpUrl('https://hooks.example.com/ocm')).toBe(true);
    expect(isHttpUrl('http://localhost:11434')).toBe(true);
    expect(isHttpUrl('ftp://example.com')).toBe(false);
    expect(isHttpUrl('not a url')).toBe(false);
  });
});

describe('validateAdmin', () => {
  it('accepts a valid email and a matching password of 12+ characters', () => {
    expect(validateAdmin({ email: 'admin@example.com', password: 'a'.repeat(12), confirm: 'a'.repeat(12) })).toEqual(
      {},
    );
  });

  it('rejects an invalid email and a short password', () => {
    expect(validateAdmin({ email: 'nope', password: 'short', confirm: 'short' })).toEqual({
      email: 'validation.email',
      password: 'validation.passwordLength',
    });
  });

  it('reports a mismatch only once the password is long enough', () => {
    const password = 'correct horse battery';
    expect(validateAdmin({ email: 'admin@example.com', password, confirm: 'other' })).toEqual({
      confirm: 'validation.passwordMismatch',
    });
  });
});

describe('validateTls', () => {
  it('needs nothing for self-signed or proxy mode', () => {
    expect(validateTls(draft({ tls: { mode: 'self_signed' } }))).toEqual({});
    expect(validateTls(draft({ tls: { mode: 'proxy' } }))).toEqual({});
  });

  it('needs a host name and contact email for ACME', () => {
    expect(validateTls(draft({ tls: { mode: 'acme' } }))).toEqual({
      hostname: 'validation.required',
      acmeEmail: 'validation.email',
    });
    expect(
      validateTls(draft({ tls: { mode: 'acme', hostname: 'ocm.example.com', acmeEmail: 'ops@example.com' } })),
    ).toEqual({});
  });

  it('needs a certificate and key for a provided certificate, unless a key is stored', () => {
    expect(validateTls(draft({ tls: { mode: 'provided', hostname: ' ' } }))).toEqual({
      hostname: 'validation.required',
      certificatePem: 'validation.required',
      privateKeyPem: 'validation.required',
    });
    expect(
      validateTls(
        draft({ tls: { mode: 'provided', hostname: 'ocm.example.com', certificatePem: 'PEM', hasPrivateKey: true } }),
      ),
    ).toEqual({});
  });
});

describe('validateNotifications', () => {
  it('needs nothing when every channel is off', () => {
    expect(validateNotifications(draft())).toEqual({});
  });

  it('checks the SMTP fields when email is on', () => {
    const errors = validateNotifications(
      draft({ notifications: { emailEnabled: true, smtpPort: '70000', recipients: 'ok@x.io, bad' } }),
    );
    expect(errors).toEqual({
      smtpHost: 'validation.required',
      smtpPort: 'validation.port',
      fromAddress: 'validation.email',
      recipients: 'validation.recipients',
    });
  });

  it.each(['0', '1.5', 'abc', '65536'])('rejects SMTP port %s', (smtpPort) => {
    const errors = validateNotifications(
      draft({
        notifications: { emailEnabled: true, smtpHost: 'smtp', smtpPort, fromAddress: 'ocm@x.io' },
      }),
    );
    expect(errors).toEqual({ smtpPort: 'validation.port' });
  });

  it('accepts a complete email setup', () => {
    const errors = validateNotifications(
      draft({
        notifications: {
          emailEnabled: true,
          smtpHost: 'smtp.example.com',
          smtpPort: '465',
          fromAddress: 'ocm@example.com',
          recipients: 'ops@example.com; it@example.com',
        },
      }),
    );
    expect(errors).toEqual({});
  });

  it('needs an http(s) URL when the webhook is on', () => {
    expect(validateNotifications(draft({ notifications: { webhookEnabled: true, webhookUrl: 'x' } }))).toEqual({
      webhookUrl: 'validation.url',
    });
    expect(
      validateNotifications(
        draft({ notifications: { webhookEnabled: true, webhookUrl: 'https://hooks.example.com' } }),
      ),
    ).toEqual({});
  });
});

describe('validateLlm and external confirmation', () => {
  it('ignores the fields while the assistant is off', () => {
    const off = draft({ llm: { enabled: false, provider: 'openai', baseUrl: 'bad' } });
    expect(validateLlm(off)).toEqual({});
    expect(needsExternalConfirmation(off)).toBe(false);
  });

  it('accepts local Ollama without an API key or confirmation', () => {
    const local = draft({ llm: { enabled: true, provider: 'ollama' } });
    expect(validateLlm(local)).toEqual({});
    expect(needsExternalConfirmation(local)).toBe(false);
  });

  it('rejects a base URL that is not http(s)', () => {
    expect(validateLlm(draft({ llm: { enabled: true, baseUrl: 'localhost:11434' } }))).toEqual({
      baseUrl: 'validation.url',
    });
  });

  it('needs an API key for an external provider, unless one is stored', () => {
    expect(validateLlm(draft({ llm: { enabled: true, provider: 'anthropic' } }))).toEqual({
      apiKey: 'validation.required',
    });
    expect(validateLlm(draft({ llm: { enabled: true, provider: 'anthropic', hasApiKey: true } }))).toEqual({});
  });

  it('asks for confirmation before using an external provider, once', () => {
    expect(needsExternalConfirmation(draft({ llm: { enabled: true, provider: 'openai' } }))).toBe(true);
    expect(
      needsExternalConfirmation(draft({ llm: { enabled: true, provider: 'openai', externalConfirmed: true } })),
    ).toBe(false);
  });
});

describe('toRequest', () => {
  it('converts the empty draft to the backend defaults', () => {
    expect(toRequest(emptyDraft())).toEqual({
      tls: { mode: 'self_signed', hostname: null, acme_email: null, certificate_pem: null, private_key_pem: null },
      notifications: {
        email_enabled: false,
        smtp_host: null,
        smtp_port: 587,
        smtp_username: null,
        smtp_password: null,
        smtp_starttls: true,
        from_address: null,
        recipients: [],
        webhook_enabled: false,
        webhook_url: null,
        webhook_secret: null,
      },
      llm: {
        enabled: false,
        provider: 'ollama',
        base_url: null,
        model: null,
        api_key: null,
        external_confirmed: false,
      },
    });
  });

  it('trims text, splits recipients, parses the port, and keeps secrets verbatim', () => {
    const request = toRequest(
      draft({
        tls: { mode: 'acme', hostname: ' ocm.example.com ', acmeEmail: 'ops@example.com ' },
        notifications: {
          emailEnabled: true,
          smtpHost: ' smtp.example.com',
          smtpPort: '465',
          smtpUsername: 'ocm',
          smtpPassword: ' secret ',
          fromAddress: 'ocm@example.com',
          recipients: 'a@example.com, b@example.com',
          webhookEnabled: true,
          webhookUrl: 'https://hooks.example.com ',
        },
        llm: {
          enabled: true,
          provider: 'openai',
          model: ' gpt-4o ',
          apiKey: 'sk-test',
          externalConfirmed: true,
        },
      }),
    );
    expect(request.tls).toMatchObject({ mode: 'acme', hostname: 'ocm.example.com', acme_email: 'ops@example.com' });
    expect(request.notifications).toMatchObject({
      smtp_host: 'smtp.example.com',
      smtp_port: 465,
      smtp_password: ' secret ',
      recipients: ['a@example.com', 'b@example.com'],
      webhook_url: 'https://hooks.example.com',
    });
    expect(request.llm).toEqual({
      enabled: true,
      provider: 'openai',
      base_url: null,
      model: 'gpt-4o',
      api_key: 'sk-test',
      external_confirmed: true,
    });
  });

  it('falls back to port 587 for an unparseable port', () => {
    expect(toRequest(draft({ notifications: { smtpPort: 'abc' } })).notifications.smtp_port).toBe(587);
  });

  it('sends external_confirmed only for an enabled external provider', () => {
    const confirmed = { externalConfirmed: true };
    expect(toRequest(draft({ llm: { ...confirmed, enabled: true, provider: 'ollama' } })).llm.external_confirmed).toBe(
      false,
    );
    expect(toRequest(draft({ llm: { ...confirmed, enabled: false, provider: 'openai' } })).llm.external_confirmed).toBe(
      false,
    );
    expect(toRequest(draft({ llm: { ...confirmed, enabled: true, provider: 'anthropic' } })).llm.external_confirmed).toBe(
      true,
    );
  });
});

describe('draftFromSettings', () => {
  const saved: SettingsOut = {
    configured: true,
    tls: {
      mode: 'provided',
      hostname: 'ocm.example.com',
      acme_email: null,
      certificate_pem: 'CERT',
      has_private_key: true,
    },
    notifications: {
      email_enabled: true,
      smtp_host: 'smtp.example.com',
      smtp_port: 25,
      smtp_username: null,
      has_smtp_password: true,
      smtp_starttls: false,
      from_address: 'ocm@example.com',
      recipients: ['a@example.com', 'b@example.com'],
      webhook_enabled: false,
      webhook_url: null,
      has_webhook_secret: false,
    },
    llm: {
      enabled: true,
      provider: 'anthropic',
      base_url: null,
      model: 'claude',
      has_api_key: true,
      external_confirmed: true,
    },
  };

  it('loads saved settings without exposing secrets', () => {
    const loaded = draftFromSettings(saved);
    expect(loaded.tls).toMatchObject({ privateKeyPem: '', hasPrivateKey: true, certificatePem: 'CERT' });
    expect(loaded.notifications).toMatchObject({
      smtpPort: '25',
      smtpPassword: '',
      hasSmtpPassword: true,
      smtpUsername: '',
      recipients: 'a@example.com, b@example.com',
    });
    expect(loaded.llm).toMatchObject({ apiKey: '', hasApiKey: true, externalConfirmed: true });
  });

  it('passes validation and keeps stored secrets by sending null', () => {
    const loaded = draftFromSettings(saved);
    expect(validateTls(loaded)).toEqual({});
    expect(validateNotifications(loaded)).toEqual({});
    expect(validateLlm(loaded)).toEqual({});
    expect(needsExternalConfirmation(loaded)).toBe(false);
    const request = toRequest(loaded);
    expect(request.tls.private_key_pem).toBeNull();
    expect(request.notifications.smtp_password).toBeNull();
    expect(request.notifications.recipients).toEqual(saved.notifications.recipients);
    expect(request.llm.api_key).toBeNull();
  });
});
