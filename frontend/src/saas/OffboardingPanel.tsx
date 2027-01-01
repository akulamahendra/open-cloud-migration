import { useCallback, useEffect, useState, type FormEvent } from 'react';
import { useTranslation } from 'react-i18next';
import { api, unwrap, type Schemas } from '../api/client';
import { useAuth } from '../auth/AuthProvider';
import { CheckboxField, TextField } from '../components/Field';
import { ConfirmDialog } from '../components/ui/Dialog';
import { Select } from '../components/ui/Select';
import { errorMessageKey } from '../lib/errors';
import { useFormatters } from '../lib/format';
import { PROVIDERS, type Provider } from './providers';

// User offboarding (Req 17.4): a plan of steps (data transfer job, license removal, account
// suspension) is saved first; nothing changes until an Administrator confirms it.

type Connector = Schemas['ConnectorOut'];
type Plan = Schemas['OffboardingOut'];
type JobKind = Schemas['JobKind'];

const EMAIL = /^[^@\s]+@[^@\s]+$/;
const KINDS: readonly JobKind[] = ['storage', 'mail', 'chat'];
const NONE = 'none';

export interface OffboardingDraft {
  connectorId: string;
  provider: Provider;
  user: string;
  transferSource: string; // NONE: no transfer job
  transferDest: string;
  transferKind: JobKind;
  removeLicenses: boolean;
  suspend: boolean;
}

/** The POST /saas/offboarding body, or the i18n key of the first problem. */
export function offboardingBody(draft: OffboardingDraft): Schemas['OffboardingCreate'] | { error: string } {
  const user = draft.user.trim();
  if (!EMAIL.test(user)) return { error: 'saas.offboarding.userInvalid' };
  if (!draft.connectorId) return { error: 'saas.offboarding.connectorRequired' };
  const transfer =
    draft.transferSource === NONE
      ? null
      : { source_conn: draft.transferSource, dest_conn: draft.transferDest, kind: draft.transferKind };
  if (transfer && (!transfer.dest_conn || transfer.dest_conn === NONE)) {
    return { error: 'saas.offboarding.destRequired' };
  }
  if (!transfer && !draft.removeLicenses && !draft.suspend) return { error: 'saas.offboarding.noSteps' };
  return {
    connector_id: draft.connectorId,
    provider: draft.provider,
    user,
    transfer,
    remove_licenses: draft.removeLicenses,
    suspend: draft.suspend,
  };
}

export function OffboardingPanel({ connectors }: { connectors: Connector[] }) {
  const { t, i18n } = useTranslation();
  const format = useFormatters();
  const auth = useAuth();
  const allowed = auth.can('users:manage');
  const [plans, setPlans] = useState<Plan[]>([]);
  const [draft, setDraft] = useState<OffboardingDraft>({
    connectorId: '',
    provider: 'microsoft',
    user: '',
    transferSource: NONE,
    transferDest: NONE,
    transferKind: 'storage',
    removeLicenses: true,
    suspend: true,
  });
  const [formError, setFormError] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [confirming, setConfirming] = useState<Plan | null>(null);

  const load = useCallback(async () => {
    const page = await unwrap(api.GET('/api/v1/saas/offboarding', { params: { query: { limit: 50 } } }));
    setPlans(page.items);
  }, []);

  useEffect(() => {
    if (!allowed) return;
    load().catch((caught: unknown) => setError(errorMessageKey(caught, i18n)));
  }, [allowed, load, i18n]);

  useEffect(() => {
    const first = connectors[0];
    if (!draft.connectorId && first) setDraft((d) => ({ ...d, connectorId: first.id }));
  }, [connectors, draft.connectorId]);

  if (!allowed) return null;

  async function create(event: FormEvent) {
    event.preventDefault();
    setError(null);
    const body = offboardingBody(draft);
    if ('error' in body) {
      setFormError(body.error);
      return;
    }
    setFormError(null);
    try {
      await unwrap(api.POST('/api/v1/saas/offboarding', { body }));
      setDraft({ ...draft, user: '' });
      await load();
    } catch (caught) {
      setError(errorMessageKey(caught, i18n));
    }
  }

  async function confirm(plan: Plan) {
    setConfirming(null);
    setError(null);
    try {
      await unwrap(
        api.POST('/api/v1/saas/offboarding/{plan_id}/confirm', {
          params: { path: { plan_id: plan.id } },
          body: { confirm: true },
        }),
      );
      await load();
    } catch (caught) {
      setError(errorMessageKey(caught, i18n));
    }
  }

  const connectorOptions = connectors.map((c) => ({ value: c.id, label: c.name }));
  const transferOptions = [{ value: NONE, label: t('saas.offboarding.noTransfer') }, ...connectorOptions];
  const stepLabel = (step: Record<string, unknown>) =>
    t('saas.offboarding.step', {
      step: t(`saas.offboarding.steps.${String(step.step)}`),
      status: t(`saas.offboarding.stepStatus.${String(step.status)}`, { defaultValue: String(step.status) }),
    });

  return (
    <>
      <h3>{t('saas.offboarding.title')}</h3>
      <p>{t('saas.offboarding.intro')}</p>
      {error && (
        <p className="banner error" role="alert">
          {t(error)}
        </p>
      )}
      <form onSubmit={(event) => void create(event)} noValidate>
        <TextField
          id="offboard-user"
          label={t('saas.offboarding.user')}
          type="email"
          required
          value={draft.user}
          error={formError === 'saas.offboarding.userInvalid' ? t(formError) : undefined}
          onChange={(event) => setDraft({ ...draft, user: event.target.value })}
        />
        {connectorOptions.length > 0 && (
          <Select
            id="offboard-connector"
            label={t('saas.connector')}
            value={draft.connectorId}
            options={connectorOptions}
            onValueChange={(value) => setDraft({ ...draft, connectorId: value })}
          />
        )}
        <Select
          id="offboard-provider"
          label={t('saas.provider')}
          value={draft.provider}
          options={PROVIDERS.map((p) => ({ value: p, label: t(`saas.providers.${p}`) }))}
          onValueChange={(value) => setDraft({ ...draft, provider: value as Provider })}
        />
        <Select
          id="offboard-transfer-source"
          label={t('saas.offboarding.transferSource')}
          value={draft.transferSource}
          options={transferOptions}
          onValueChange={(value) => setDraft({ ...draft, transferSource: value })}
        />
        {draft.transferSource !== NONE && (
          <>
            <Select
              id="offboard-transfer-dest"
              label={t('saas.offboarding.transferDest')}
              value={draft.transferDest}
              options={transferOptions}
              onValueChange={(value) => setDraft({ ...draft, transferDest: value })}
            />
            <Select
              id="offboard-transfer-kind"
              label={t('saas.offboarding.transferKind')}
              value={draft.transferKind}
              options={KINDS.map((k) => ({ value: k, label: t(`saas.offboarding.kinds.${k}`) }))}
              onValueChange={(value) => setDraft({ ...draft, transferKind: value as JobKind })}
            />
          </>
        )}
        <CheckboxField
          id="offboard-remove-licenses"
          label={t('saas.offboarding.removeLicenses')}
          checked={draft.removeLicenses}
          onChange={(checked) => setDraft({ ...draft, removeLicenses: checked })}
        />
        <CheckboxField
          id="offboard-suspend"
          label={t('saas.offboarding.suspend')}
          checked={draft.suspend}
          onChange={(checked) => setDraft({ ...draft, suspend: checked })}
        />
        {formError && formError !== 'saas.offboarding.userInvalid' && (
          <p className="field-error" role="alert">
            {t(formError)}
          </p>
        )}
        <button type="submit" className="button">
          {t('saas.offboarding.create')}
        </button>
      </form>

      {plans.length === 0 ? (
        <p>{t('saas.offboarding.empty')}</p>
      ) : (
        <table className="table">
          <caption>{t('saas.offboarding.caption')}</caption>
          <thead>
            <tr>
              <th scope="col">{t('saas.offboarding.user')}</th>
              <th scope="col">{t('saas.status')}</th>
              <th scope="col">{t('saas.offboarding.stepsTitle')}</th>
              <th scope="col">{t('saas.offboarding.created')}</th>
              <th scope="col">
                <span className="visually-hidden">{t('saas.offboarding.actions')}</span>
              </th>
            </tr>
          </thead>
          <tbody>
            {plans.map((plan) => (
              <tr key={plan.id}>
                <td>
                  <bdi>{plan.user}</bdi>
                </td>
                <td>{t(`saas.offboarding.status.${plan.status}`)}</td>
                <td>
                  <ul>
                    {plan.steps.map((step, index) => (
                      <li key={index}>{stepLabel(step)}</li>
                    ))}
                  </ul>
                  {plan.error && <p className="field-error">{plan.error}</p>}
                </td>
                <td>{plan.created_at ? format.dateTime(plan.created_at) : ''}</td>
                <td>
                  {plan.status === 'planned' && (
                    <button type="button" className="button primary" onClick={() => setConfirming(plan)}>
                      {t('saas.offboarding.run')}
                    </button>
                  )}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
      <ConfirmDialog
        open={confirming !== null}
        onOpenChange={(open) => !open && setConfirming(null)}
        title={t('saas.offboarding.confirmTitle')}
        description={t('saas.offboarding.confirmBody', {
          user: confirming?.user ?? '',
          steps: (confirming?.steps ?? []).map((s) => t(`saas.offboarding.steps.${String(s.step)}`)).join(', '),
        })}
        confirmLabel={t('saas.offboarding.confirm')}
        cancelLabel={t('common.cancel')}
        onConfirm={() => confirming && void confirm(confirming)}
      />
    </>
  );
}
