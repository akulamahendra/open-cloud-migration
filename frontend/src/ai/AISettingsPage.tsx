import { useCallback, useEffect, useState, type FormEvent } from 'react';
import { useTranslation } from 'react-i18next';
import { ApiError, api, unwrap, type Schemas } from '../api/client';
import { CheckboxField, TextAreaField, TextField } from '../components/Field';
import { ConfirmDialog } from '../components/ui/Dialog';
import { errorMessageKey } from '../lib/errors';

// AI_Assistant settings (Req 18, 19): the provider AI requests go to (local Ollama by
// default), the Metadata_Allowlist of fields the AI_Gateway may send, and external
// providers. Enabling OpenAI or Anthropic first shows the allowlist fields that will be
// sent and needs an explicit confirmation (19.3).

type Status = Schemas['AIStatusOut'];
type Providers = Schemas['ProvidersOut'];
type ProviderOut = Schemas['ProviderOut'];
type Allowlist = Schemas['AllowlistOut'];
type ProviderName = Schemas['LLMProviderName'];

export interface ProviderDraft {
  provider: ProviderName;
  enabled: boolean;
  model: string;
  region: string;
  apiKey: string;
}

const REGION = /^[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?$/;

/** Splits the allowlist text (one field per line, or commas) into unique field paths. */
export function parseFields(text: string): string[] {
  return [...new Set(text.split(/[\s,;]+/).map((part) => part.trim()).filter(Boolean))];
}

/** The PUT /ai/providers body; null when the region is not a valid label. */
export function providerBody(draft: ProviderDraft, confirmFields?: string[]): Schemas['ProviderPut'] | null {
  const region = draft.region.trim();
  if (region && !REGION.test(region)) return null;
  const body: Schemas['ProviderPut'] = {
    provider: draft.provider,
    enabled: draft.enabled,
    region: region || null,
  };
  if (draft.model.trim()) body.model = draft.model.trim();
  if (draft.apiKey) body.api_key = draft.apiKey;
  if (confirmFields) body.confirm_fields = confirmFields;
  return body;
}

function draftOf(provider: ProviderOut): ProviderDraft {
  return {
    provider: provider.provider,
    enabled: provider.enabled,
    model: provider.model,
    region: provider.region ?? '',
    apiKey: '',
  };
}

/** Fields listed in a 409 CONFIRMATION_REQUIRED envelope. */
function confirmationFields(error: unknown): string[] | null {
  if (!(error instanceof ApiError) || error.code !== 'CONFIRMATION_REQUIRED') return null;
  const details = error.details as { fields?: unknown } | undefined;
  return Array.isArray(details?.fields) ? details.fields.map(String) : [];
}

export function AISettingsPage() {
  const { t, i18n } = useTranslation();
  const [status, setStatus] = useState<Status | null>(null);
  const [providers, setProviders] = useState<Providers | null>(null);
  const [allowlist, setAllowlist] = useState<Allowlist | null>(null);
  const [fieldsText, setFieldsText] = useState('');
  const [drafts, setDrafts] = useState<Record<string, ProviderDraft>>({});
  const [regionErrors, setRegionErrors] = useState<Record<string, string>>({});
  const [confirm, setConfirm] = useState<{ draft: ProviderDraft; fields: string[] } | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  const showProviders = useCallback((result: Providers) => {
    setProviders(result);
    setDrafts(Object.fromEntries(result.providers.map((p) => [p.provider, draftOf(p)])));
  }, []);

  const load = useCallback(async () => {
    const [nextStatus, nextProviders, nextAllowlist] = await Promise.all([
      unwrap(api.GET('/api/v1/ai/status')),
      unwrap(api.GET('/api/v1/ai/providers')),
      unwrap(api.GET('/api/v1/ai/allowlist')),
    ]);
    setStatus(nextStatus);
    showProviders(nextProviders);
    setAllowlist(nextAllowlist);
    setFieldsText(nextAllowlist.fields.join('\n'));
  }, [showProviders]);

  useEffect(() => {
    load().catch((caught: unknown) => setError(errorMessageKey(caught, i18n)));
  }, [load, i18n]);

  async function send(draft: ProviderDraft, confirmFields?: string[]) {
    const body = providerBody(draft, confirmFields);
    if (!body) {
      setRegionErrors({ ...regionErrors, [draft.provider]: t('ai.providers.invalidRegion') });
      return;
    }
    setRegionErrors({ ...regionErrors, [draft.provider]: '' });
    try {
      showProviders(await unwrap(api.PUT('/api/v1/ai/providers', { body })));
      setStatus(await unwrap(api.GET('/api/v1/ai/status')));
      setNotice(t('ai.providers.saved'));
    } catch (caught) {
      const fields = confirmationFields(caught);
      if (fields) setConfirm({ draft, fields });
      else setError(errorMessageKey(caught, i18n));
    }
  }

  function saveProvider(event: FormEvent, provider: ProviderOut) {
    event.preventDefault();
    setError(null);
    setNotice(null);
    const draft = drafts[provider.provider] ?? draftOf(provider);
    if (provider.external && draft.enabled && providers) {
      // Show the fields that will leave the Platform before enabling (Req 19.3).
      setConfirm({ draft, fields: providers.allowlist_fields });
      return;
    }
    void send(draft);
  }

  async function saveAllowlist(event: FormEvent) {
    event.preventDefault();
    setError(null);
    setNotice(null);
    try {
      const saved = await unwrap(
        api.PUT('/api/v1/ai/allowlist', {
          body: { fields: parseFields(fieldsText), max_len: allowlist?.max_len ?? 1024 },
        }),
      );
      setAllowlist(saved);
      setFieldsText(saved.fields.join('\n'));
      showProviders(await unwrap(api.GET('/api/v1/ai/providers')));
      setNotice(t('ai.allowlist.saved', { version: saved.version }));
    } catch (caught) {
      setError(errorMessageKey(caught, i18n));
    }
  }

  function update(provider: ProviderName, change: Partial<ProviderDraft>) {
    const current = drafts[provider];
    if (current) setDrafts({ ...drafts, [provider]: { ...current, ...change } });
  }

  return (
    <section aria-labelledby="ai-title">
      <h2 id="ai-title">{t('ai.title')}</h2>
      <p>{t('ai.intro')}</p>
      {error && (
        <p className="banner error" role="alert">
          {t(error)}
        </p>
      )}
      {notice && (
        <p className="banner info" role="status">
          {notice}
        </p>
      )}
      {status === null && !error && <p>{t('common.loading')}</p>}
      {status && (
        <p className={status.available ? 'banner info' : 'banner warning'}>
          {status.available && status.provider
            ? t('ai.status.available', { provider: t(`ai.providerNames.${status.provider}`) })
            : t('ai.status.unavailable')}
        </p>
      )}

      {providers && (
        <section aria-labelledby="ai-providers-title">
          <h3 id="ai-providers-title">{t('ai.providers.title')}</h3>
          <p>{t('ai.providers.intro')}</p>
          {providers.providers.map((provider) => {
            const draft = drafts[provider.provider] ?? draftOf(provider);
            const name = t(`ai.providerNames.${provider.provider}`);
            const id = `ai-${provider.provider}`;
            return (
              <form
                key={provider.provider}
                className="card"
                aria-labelledby={`${id}-title`}
                onSubmit={(event) => saveProvider(event, provider)}
                noValidate
              >
                <h4 id={`${id}-title`}>
                  {name} {provider.selected && <span className="eyebrow">{t('ai.providers.selected')}</span>}
                </h4>
                <p className="hint">{provider.external ? t('ai.providers.external') : t('ai.providers.local')}</p>
                {provider.external && provider.enabled && !provider.confirmation_current && (
                  <p className="banner warning">{t('ai.providers.confirmationStale')}</p>
                )}
                <CheckboxField
                  id={`${id}-enabled`}
                  label={t('ai.providers.enabled', { provider: name })}
                  checked={draft.enabled}
                  onChange={(enabled) => update(provider.provider, { enabled })}
                />
                <TextField
                  id={`${id}-model`}
                  label={t('ai.providers.model')}
                  value={draft.model}
                  onChange={(event) => update(provider.provider, { model: event.target.value })}
                />
                <TextField
                  id={`${id}-region`}
                  label={t('ai.providers.region')}
                  hint={t('ai.providers.regionHint')}
                  value={draft.region}
                  error={regionErrors[provider.provider] || undefined}
                  onChange={(event) => update(provider.provider, { region: event.target.value })}
                />
                {provider.external && (
                  <TextField
                    id={`${id}-key`}
                    type="password"
                    autoComplete="off"
                    label={t('ai.providers.apiKey')}
                    hint={provider.has_api_key ? t('ai.providers.hasKey') : t('ai.providers.apiKeyHint')}
                    value={draft.apiKey}
                    onChange={(event) => update(provider.provider, { apiKey: event.target.value })}
                  />
                )}
                <button type="submit" className="button">
                  {t('ai.providers.save', { provider: name })}
                </button>
              </form>
            );
          })}
        </section>
      )}

      {allowlist && (
        <form aria-labelledby="ai-allowlist-title" onSubmit={(event) => void saveAllowlist(event)} noValidate>
          <h3 id="ai-allowlist-title">{t('ai.allowlist.title')}</h3>
          <p>{t('ai.allowlist.intro', { version: allowlist.version, maxLen: allowlist.max_len })}</p>
          <TextAreaField
            id="ai-allowlist-fields"
            label={t('ai.allowlist.fields')}
            hint={t('ai.allowlist.fieldsHint', { denied: allowlist.denylist.join(', ') })}
            rows={10}
            value={fieldsText}
            onChange={(event) => setFieldsText(event.target.value)}
          />
          <button type="submit" className="button">
            {t('ai.allowlist.save')}
          </button>
        </form>
      )}

      <ConfirmDialog
        open={confirm !== null}
        onOpenChange={(open) => !open && setConfirm(null)}
        title={t('ai.confirm.title', {
          provider: confirm ? t(`ai.providerNames.${confirm.draft.provider}`) : '',
        })}
        description={t('ai.confirm.body', { fields: (confirm?.fields ?? []).join(', ') })}
        confirmLabel={t('ai.confirm.accept')}
        cancelLabel={t('common.cancel')}
        onConfirm={() => {
          if (!confirm) return;
          const { draft, fields } = confirm;
          setConfirm(null);
          void send(draft, fields);
        }}
      />
    </section>
  );
}
