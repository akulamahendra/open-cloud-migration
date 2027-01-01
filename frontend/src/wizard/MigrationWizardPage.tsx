import { useCallback, useEffect, useRef, useState, type FormEvent } from 'react';
import { useTranslation } from 'react-i18next';
import { Link, useSearchParams } from 'react-router';
import { api, unwrap, type Schemas } from '../api/client';
import { useAuth, type Permission } from '../auth/AuthProvider';
import { CheckboxField, TextField } from '../components/Field';
import { ConfirmDialog } from '../components/ui/Dialog';
import { Select } from '../components/ui/Select';
import { errorMessageKey } from '../lib/errors';
import { useFormatters } from '../lib/format';
import { AssessmentPanel } from '../reports/AssessmentPanel';

// Migration_Wizard (Req 21): six screens from source and destination to one Plan_Approval.
// Every proposal (mappings, Batches, schedule, destructive options) is editable on its
// screen; without an LLM_Provider the backend proposes by rules (21.9).

export const WIZARD_STEPS = ['connect', 'discover', 'map', 'plan', 'estimate', 'approve'] as const;
export type WizardStep = (typeof WIZARD_STEPS)[number];

type Connector = Schemas['ConnectorOut'];
type Plan = Schemas['PlanOut'];
type Method = Schemas['WizardMappingOut']['method'];

const PLANS_APPROVE: Permission = 'plans:approve';
const DEFAULT_TYPE = 'google_drive';
const EDITED: Method = 'manual';

export interface MappingRow {
  source_identity: string;
  dest_identity: string;
  method: Method;
  confidence: number;
  include: boolean;
}

export interface BatchRow {
  name: string;
  owners: string;
}

interface SummaryBatch {
  name: string;
  owners: string[];
  bytes?: number;
  item_count?: number;
}

/** Owners typed as a comma- or newline-separated list. */
export function parseList(text: string): string[] {
  return text
    .split(/[\n,]/)
    .map((part) => part.trim())
    .filter(Boolean);
}

/** The request body of the Plan screen from the reviewed rows. */
export function planRequest(
  rows: MappingRow[],
  tz: string,
  batches: BatchRow[] | null,
  overwrite: string,
): Schemas['WizardPlanIn'] {
  return {
    tz,
    mappings: rows
      .filter((row) => row.include && row.dest_identity.trim())
      .map((row) => ({
        source_identity: row.source_identity,
        dest_identity: row.dest_identity.trim(),
        method: row.method,
      })),
    batches: batches?.map((b) => ({ name: b.name.trim() || '-', owners: parseList(b.owners) })) ?? null,
    overwrite_objects: parseList(overwrite),
    use_ai: true,
    workers: 8,
  };
}

function summaryBatches(plan: Plan | null): SummaryBatch[] {
  const batches = (plan?.summary as { batches?: SummaryBatch[] } | undefined)?.batches;
  return Array.isArray(batches) ? batches : [];
}

function summaryText(plan: Plan | null, key: string): string {
  const value = (plan?.summary as Record<string, unknown> | undefined)?.[key];
  return typeof value === 'string' ? value : '';
}

export function MigrationWizardPage() {
  const { t, i18n } = useTranslation();
  const auth = useAuth();
  const format = useFormatters();
  const heading = useRef<HTMLHeadingElement>(null);
  const [index, setIndex] = useState(0);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [connectors, setConnectors] = useState<Connector[]>([]);
  // ?source=&dest= preselect connectors (links from elsewhere in the app).
  const [params] = useSearchParams();
  const [source, setSource] = useState(params.get('source') ?? '');
  const [dest, setDest] = useState(params.get('dest') ?? '');
  const [newName, setNewName] = useState('');
  const [newType, setNewType] = useState(DEFAULT_TYPE);
  const [newToken, setNewToken] = useState('');
  const [jobId, setJobId] = useState<string | null>(null);
  const [rows, setRows] = useState<MappingRow[] | null>(null);
  const [provider, setProvider] = useState<string | null>(null);
  const [tz, setTz] = useState('UTC');
  const [batches, setBatches] = useState<BatchRow[] | null>(null);
  const [overwrite, setOverwrite] = useState('');
  const [plan, setPlan] = useState<Plan | null>(null);
  const [dialog, setDialog] = useState<'approve' | 'apply' | null>(null);
  const [applied, setApplied] = useState(false);
  const step: WizardStep = WIZARD_STEPS[index] ?? 'approve';

  const fail = useCallback((caught: unknown) => setError(errorMessageKey(caught, i18n)), [i18n]);

  const loadConnectors = useCallback(async () => {
    const page = await unwrap(api.GET('/api/v1/connectors', { params: { query: { limit: 200 } } }));
    setConnectors(page.items);
  }, []);

  useEffect(() => {
    loadConnectors().catch(fail);
  }, [loadConnectors, fail]);

  useEffect(() => {
    heading.current?.focus();
  }, [index]);

  async function run(action: () => Promise<void>) {
    setBusy(true);
    setError(null);
    try {
      await action();
    } catch (caught) {
      fail(caught);
    } finally {
      setBusy(false);
    }
  }

  const addConnector = (event: FormEvent) => {
    event.preventDefault();
    if (!newName.trim()) return;
    void run(async () => {
      const created = await unwrap(
        api.POST('/api/v1/connectors', {
          body: {
            name: newName.trim(),
            type: newType.trim(),
            credentials: newToken ? { access_token: newToken } : null,
          },
        }),
      );
      setNewName('');
      setNewToken('');
      await loadConnectors();
      if (!source) setSource(created.id);
      else if (!dest) setDest(created.id);
    });
  };

  const discover = () =>
    run(async () => {
      const job = await unwrap(
        api.POST('/api/v1/jobs', {
          body: {
            source_conn: source,
            dest_conn: dest,
            kind: 'storage',
            self_healing: true,
            adaptive: true,
            concurrency_min: 1,
            concurrency_max: 8,
            max_retries: 3,
          },
        }),
      );
      await unwrap(
        api.POST('/api/v1/jobs/{job_id}/assessment', { params: { path: { job_id: job.id } } }),
      );
      setJobId(job.id);
    });

  const proposeMappings = () =>
    run(async () => {
      if (!jobId) return;
      const result = await unwrap(
        api.POST('/api/v1/jobs/{job_id}/wizard/mappings', { params: { path: { job_id: jobId } } }),
      );
      setProvider(result.provider ?? null);
      setRows(result.proposals.map((p) => ({ ...p, include: true })));
    });

  const buildPlan = (edited: BatchRow[] | null) =>
    run(async () => {
      if (!jobId) return;
      const next = await unwrap(
        api.POST('/api/v1/jobs/{job_id}/wizard/plan', {
          params: { path: { job_id: jobId } },
          body: planRequest(rows ?? [], tz.trim() || 'UTC', edited, overwrite),
        }),
      );
      setPlan(next);
      setBatches(summaryBatches(next).map((b) => ({ name: b.name, owners: b.owners.join(', ') })));
    });

  async function approve() {
    setDialog(null);
    await run(async () => {
      if (!plan) return;
      setPlan(
        await unwrap(
          api.POST('/api/v1/plans/{plan_id}/approve', {
            params: { path: { plan_id: plan.id } },
            body: { plan_hash: plan.plan_hash },
          }),
        ),
      );
    });
  }

  async function apply() {
    setDialog(null);
    await run(async () => {
      if (!plan) return;
      const result = await unwrap(
        api.POST('/api/v1/plans/{plan_id}/apply', { params: { path: { plan_id: plan.id } } }),
      );
      setPlan(result.plan);
      setApplied(true);
    });
  }

  const canNext: Record<WizardStep, boolean> = {
    connect: Boolean(source && dest && source !== dest),
    discover: jobId !== null,
    map: rows !== null,
    plan: plan !== null,
    estimate: plan !== null,
    approve: false,
  };

  const options = connectors.map((c) => ({ value: c.id, label: `${c.name} (${c.type})` }));
  const estimate = (plan?.estimate ?? null) as Record<string, number | string | null> | null;
  const initialAt = summaryText(plan, 'initial_at');
  const cutoverAt = summaryText(plan, 'cutover_at');
  const planTz = summaryText(plan, 'tz');
  const cost =
    estimate?.cost != null && estimate.currency
      ? format.number(Number(estimate.cost), { style: 'currency', currency: String(estimate.currency) })
      : null;

  return (
    <section aria-labelledby="wizard-title" className="wizard">
      <h2 id="wizard-title">{t('wizard.title')}</h2>
      <p>{t('wizard.intro')}</p>
      <ol className="steps" aria-label={t('wizard.progress')}>
        {WIZARD_STEPS.map((id, i) => (
          <li key={id} aria-current={i === index ? 'step' : undefined}>
            {t(`wizard.steps.${id}`)}
          </li>
        ))}
      </ol>
      <h3 id="wizard-step-title" ref={heading} tabIndex={-1}>
        {t('wizard.stepOf', { step: index + 1, total: WIZARD_STEPS.length })}{' '}
        {t(`wizard.steps.${step}`)}
      </h3>
      {error && (
        <p className="banner error" role="alert">
          {t(error)}
        </p>
      )}

      {step === 'connect' && (
        <div>
          <p>{t('wizard.connect.intro')}</p>
          <Select
            id="wizard-source"
            label={t('wizard.connect.source')}
            value={source}
            options={options}
            onValueChange={setSource}
          />
          <Select
            id="wizard-dest"
            label={t('wizard.connect.destination')}
            value={dest}
            options={options}
            onValueChange={setDest}
          />
          {source && source === dest && <p className="field-error">{t('wizard.connect.same')}</p>}
          <form onSubmit={addConnector} aria-labelledby="wizard-add-title">
            <h4 id="wizard-add-title">{t('wizard.connect.addTitle')}</h4>
            <TextField
              id="wizard-new-name"
              label={t('wizard.connect.name')}
              value={newName}
              onChange={(e) => setNewName(e.target.value)}
            />
            <TextField
              id="wizard-new-type"
              label={t('wizard.connect.type')}
              hint={t('wizard.connect.typeHint')}
              value={newType}
              onChange={(e) => setNewType(e.target.value)}
            />
            <TextField
              id="wizard-new-token"
              type="password"
              autoComplete="off"
              label={t('wizard.connect.token')}
              hint={t('wizard.connect.tokenHint')}
              value={newToken}
              onChange={(e) => setNewToken(e.target.value)}
            />
            <button type="submit" className="button secondary" disabled={busy}>
              {t('wizard.connect.add')}
            </button>
          </form>
        </div>
      )}

      {step === 'discover' && (
        <div>
          <p>{t('wizard.discover.intro')}</p>
          {jobId === null ? (
            <button type="button" className="button primary" disabled={busy} onClick={() => void discover()}>
              {t('wizard.discover.start')}
            </button>
          ) : (
            <AssessmentPanel jobId={jobId} />
          )}
        </div>
      )}

      {step === 'map' && (
        <div>
          <p>{t('wizard.map.intro')}</p>
          {rows === null ? (
            <button type="button" className="button primary" disabled={busy} onClick={() => void proposeMappings()}>
              {t('wizard.map.propose')}
            </button>
          ) : (
            <>
              <p role="status">
                {provider ? t('wizard.map.byAi', { provider }) : t('wizard.map.byRules')}
              </p>
              {rows.length === 0 ? (
                <p>{t('wizard.map.none')}</p>
              ) : (
                <table className="table">
                  <caption className="visually-hidden">{t('wizard.map.caption')}</caption>
                  <thead>
                    <tr>
                      <th scope="col">{t('wizard.map.include')}</th>
                      <th scope="col">{t('wizard.map.source')}</th>
                      <th scope="col">{t('wizard.map.dest')}</th>
                      <th scope="col">{t('wizard.map.method')}</th>
                      <th scope="col">{t('wizard.map.confidence')}</th>
                    </tr>
                  </thead>
                  <tbody>
                    {rows.map((row, n) => (
                      <tr key={row.source_identity}>
                        <td>
                          <CheckboxField
                            id={`wizard-include-${n}`}
                            label={t('wizard.map.includeRow', { source: row.source_identity })}
                            checked={row.include}
                            onChange={(checked) =>
                              setRows(rows.map((r, i) => (i === n ? { ...r, include: checked } : r)))
                            }
                          />
                        </td>
                        <td>
                          <bdi>{row.source_identity}</bdi>
                        </td>
                        <td>
                          <TextField
                            id={`wizard-dest-${n}`}
                            label={t('wizard.map.destFor', { source: row.source_identity })}
                            value={row.dest_identity}
                            onChange={(e) =>
                              setRows(
                                rows.map((r, i) =>
                                  i === n ? { ...r, dest_identity: e.target.value, method: EDITED } : r,
                                ),
                              )
                            }
                          />
                        </td>
                        <td>{t(`wizard.methods.${row.method}`)}</td>
                        <td>{format.percent(row.confidence)}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              )}
            </>
          )}
        </div>
      )}

      {step === 'plan' && (
        <div>
          <p>{t('wizard.plan.intro')}</p>
          <TextField
            id="wizard-tz"
            label={t('wizard.plan.tz')}
            hint={t('wizard.plan.tzHint')}
            value={tz}
            onChange={(e) => setTz(e.target.value)}
          />
          {plan === null ? (
            <button type="button" className="button primary" disabled={busy} onClick={() => void buildPlan(null)}>
              {t('wizard.plan.build')}
            </button>
          ) : (
            <>
              <p role="status">
                {t('wizard.plan.planner', { planner: t(`wizard.planners.${summaryText(plan, 'planner') || 'rules'}`) })}
              </p>
              <dl className="summary">
                <div>
                  <dt>{t('wizard.plan.initial')}</dt>
                  <dd>{initialAt}</dd>
                </div>
                <div>
                  <dt>{t('wizard.plan.cutover')}</dt>
                  <dd>{cutoverAt}</dd>
                </div>
                <div>
                  <dt>{t('wizard.plan.timezone')}</dt>
                  <dd>{planTz}</dd>
                </div>
              </dl>
              <table className="table">
                <caption>{t('wizard.plan.batches')}</caption>
                <thead>
                  <tr>
                    <th scope="col">{t('wizard.plan.batchName')}</th>
                    <th scope="col">{t('wizard.plan.owners')}</th>
                  </tr>
                </thead>
                <tbody>
                  {(batches ?? []).map((batch, n) => (
                    <tr key={n}>
                      <td>
                        <TextField
                          id={`wizard-batch-${n}`}
                          label={t('wizard.plan.batchNameFor', { number: n + 1 })}
                          value={batch.name}
                          onChange={(e) =>
                            setBatches((batches ?? []).map((b, i) => (i === n ? { ...b, name: e.target.value } : b)))
                          }
                        />
                      </td>
                      <td>
                        <TextField
                          id={`wizard-owners-${n}`}
                          label={t('wizard.plan.ownersFor', { number: n + 1 })}
                          value={batch.owners}
                          onChange={(e) =>
                            setBatches((batches ?? []).map((b, i) => (i === n ? { ...b, owners: e.target.value } : b)))
                          }
                        />
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
              <button type="button" className="button secondary" disabled={busy} onClick={() => void buildPlan(batches)}>
                {t('wizard.plan.rebuild')}
              </button>
            </>
          )}
        </div>
      )}

      {step === 'estimate' && plan && (
        <div>
          <p>{t('wizard.estimate.intro')}</p>
          <dl className="summary">
            <div>
              <dt>{t('wizard.estimate.duration')}</dt>
              <dd>{t('wizard.estimate.hours', { hours: format.number(Number(estimate?.duration_s ?? 0) / 3600, { maximumFractionDigits: 1 }) })}</dd>
            </div>
            <div>
              <dt>{t('wizard.estimate.items')}</dt>
              <dd>{format.number(Number(estimate?.total_items ?? 0))}</dd>
            </div>
            <div>
              <dt>{t('wizard.estimate.size')}</dt>
              <dd>{format.bytes(Number(estimate?.total_bytes ?? 0))}</dd>
            </div>
            <div>
              <dt>{t('wizard.estimate.cost')}</dt>
              <dd>
                {cost ?? t('wizard.estimate.noPrices')}
              </dd>
            </div>
          </dl>
          <h4>{t('wizard.estimate.destructiveTitle')}</h4>
          <TextField
            id="wizard-overwrite"
            label={t('wizard.estimate.overwrite')}
            hint={t('wizard.estimate.overwriteHint')}
            value={overwrite}
            onChange={(e) => setOverwrite(e.target.value)}
          />
          <button type="button" className="button secondary" disabled={busy} onClick={() => void buildPlan(batches)}>
            {t('wizard.estimate.update')}
          </button>
          {plan.destructive_actions > 0 && (
            <p className="banner warning">
              {t('plans.detail.destructiveWarning', { count: plan.destructive_actions })}
            </p>
          )}
        </div>
      )}

      {step === 'approve' && plan && (
        <div>
          <p>{t('wizard.approve.intro', { count: plan.actions.length })}</p>
          <dl className="summary">
            <div>
              <dt>{t('plans.detail.hash')}</dt>
              <dd>
                <code>{plan.plan_hash}</code>
              </dd>
            </div>
            <div>
              <dt>{t('plans.status')}</dt>
              <dd>{t(`plans.statuses.${plan.status}`)}</dd>
            </div>
          </dl>
          {applied ? (
            <p className="banner info" role="status">
              {t('wizard.approve.applied')} <Link to={`/plans/${plan.id}`}>{t('wizard.approve.viewPlan')}</Link>
            </p>
          ) : (
            <div className="actions">
              {auth.can(PLANS_APPROVE) && !plan.approved && (
                <button type="button" className="button" disabled={busy} onClick={() => setDialog('approve')}>
                  {t('plans.detail.approve')}
                </button>
              )}
              {!auth.can(PLANS_APPROVE) && !plan.approved && <p>{t('wizard.approve.needsAdmin')}</p>}
              <button
                type="button"
                className="button primary"
                disabled={busy || !plan.approved}
                onClick={() => setDialog('apply')}
              >
                {t('plans.detail.apply')}
              </button>
            </div>
          )}
          <ConfirmDialog
            open={dialog === 'approve'}
            onOpenChange={(isOpen) => !isOpen && setDialog(null)}
            title={t('plans.detail.approveTitle', { version: plan.version })}
            description={t('plans.detail.approveBody', { hash: plan.plan_hash, count: plan.actions.length })}
            confirmLabel={t('plans.detail.approve')}
            cancelLabel={t('common.cancel')}
            onConfirm={() => void approve()}
          />
          <ConfirmDialog
            open={dialog === 'apply'}
            onOpenChange={(isOpen) => !isOpen && setDialog(null)}
            title={t('plans.detail.applyTitle')}
            description={t('plans.detail.applyBody', { count: plan.actions.length })}
            confirmLabel={t('plans.detail.apply')}
            cancelLabel={t('common.cancel')}
            onConfirm={() => void apply()}
          />
        </div>
      )}

      <div className="actions wizard-nav">
        {index > 0 && (
          <button type="button" className="button secondary" onClick={() => setIndex(index - 1)}>
            {t('common.back')}
          </button>
        )}
        {index < WIZARD_STEPS.length - 1 && (
          <button
            type="button"
            className="button primary"
            disabled={!canNext[step] || busy}
            onClick={() => setIndex(index + 1)}
          >
            {t('common.next')}
          </button>
        )}
      </div>
    </section>
  );
}
