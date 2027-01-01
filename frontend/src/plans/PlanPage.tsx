import { useCallback, useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Link, useParams } from 'react-router';
import { api, unwrap, type Schemas } from '../api/client';
import { useAuth, type Permission } from '../auth/AuthProvider';
import { ConfirmDialog } from '../components/ui/Dialog';
import { errorMessageKey } from '../lib/errors';
import { useFormatters } from '../lib/format';

// One Migration_Plan version: its actions (AI-proposed and destructive ones marked), the
// changes from the previous version, the plan hash, and the approval gate. Approving names
// the hash shown here; the server refuses it if the plan changed since (Req 21.8), and
// applying needs an approval of the current hash (20.2, 21.7).

type Plan = Schemas['PlanOut'];
type Diff = Schemas['PlanDiffOut'];
type Action = Plan['actions'][number];

const DESTRUCTIVE = new Set(['database_overwrite']);
const PLANS_APPROVE: Permission = 'plans:approve';
const PLANS_WRITE: Permission = 'plans:write';

/** The job, ref or schedule an action targets, for the actions table. */
export function actionTarget(action: Action): string {
  const value = action.job ?? action.ref ?? '';
  return typeof value === 'string' ? value : '';
}

export function PlanPage() {
  const { planId = '' } = useParams();
  const { t, i18n } = useTranslation();
  const auth = useAuth();
  const format = useFormatters();
  const [plan, setPlan] = useState<Plan | null>(null);
  const [diff, setDiff] = useState<Diff | null>(null);
  const [dialog, setDialog] = useState<'approve' | 'apply' | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  const load = useCallback(async () => {
    const path = { params: { path: { plan_id: planId } } };
    const [nextPlan, nextDiff] = await Promise.all([
      unwrap(api.GET('/api/v1/plans/{plan_id}', path)),
      unwrap(api.GET('/api/v1/plans/{plan_id}/diff', path)),
    ]);
    setPlan(nextPlan);
    setDiff(nextDiff);
  }, [planId]);

  useEffect(() => {
    load().catch((caught: unknown) => setError(errorMessageKey(caught, i18n)));
  }, [load, i18n]);

  async function approve() {
    if (!plan) return;
    setDialog(null);
    setError(null);
    try {
      setPlan(
        await unwrap(
          api.POST('/api/v1/plans/{plan_id}/approve', {
            params: { path: { plan_id: plan.id } },
            body: { plan_hash: plan.plan_hash },
          }),
        ),
      );
      setNotice(t('plans.detail.approvedNotice'));
    } catch (caught) {
      setError(errorMessageKey(caught, i18n));
    }
  }

  async function apply() {
    if (!plan) return;
    setDialog(null);
    setError(null);
    try {
      const result = await unwrap(
        api.POST('/api/v1/plans/{plan_id}/apply', { params: { path: { plan_id: plan.id } } }),
      );
      setPlan(result.plan);
      setNotice(
        t('plans.detail.appliedNotice', {
          jobs: Object.keys(result.jobs).length,
          batches: result.batches.length,
          schedules: result.schedules.length,
        }),
      );
    } catch (caught) {
      setError(errorMessageKey(caught, i18n));
    }
  }

  const open = plan && (plan.status === 'pending_approval' || plan.status === 'approved');
  const changes = diff ? diff.added.length + diff.removed.length + diff.changed.length : 0;

  return (
    <section aria-labelledby="plan-title">
      <p>
        <Link to="/plans">{t('plans.back')}</Link>
      </p>
      <h2 id="plan-title">{plan ? <bdi>{plan.name}</bdi> : t('plans.detail.title')}</h2>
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
      {plan === null && !error && <p>{t('common.loading')}</p>}
      {plan && (
        <>
          <dl className="summary">
            <div>
              <dt>{t('plans.version')}</dt>
              <dd>{format.number(plan.version)}</dd>
            </div>
            <div>
              <dt>{t('plans.status')}</dt>
              <dd>{t(`plans.statuses.${plan.status}`)}</dd>
            </div>
            <div>
              <dt>{t('plans.origin')}</dt>
              <dd>{t(`plans.origins.${plan.origin}`)}</dd>
            </div>
            <div>
              <dt>{t('plans.detail.aiShare')}</dt>
              <dd>
                {format.percent(plan.actions.length ? plan.ai_proposed_actions / plan.actions.length : 0)}
                {' ('}{format.number(plan.ai_proposed_actions)}{' / '}{format.number(plan.actions.length)}{')'}
              </dd>
            </div>
            <div>
              <dt>{t('plans.detail.hash')}</dt>
              <dd>
                <code>{plan.plan_hash}</code>
              </dd>
            </div>
            <div>
              <dt>{t('plans.detail.approval')}</dt>
              <dd>{plan.approved ? t('plans.detail.approved') : t('plans.detail.notApproved')}</dd>
            </div>
          </dl>
          {plan.destructive_actions > 0 && (
            <p className="banner warning">
              {t('plans.detail.destructiveWarning', { count: plan.destructive_actions })}
            </p>
          )}

          <h3>{t('plans.detail.actions')}</h3>
          <table className="table">
            <caption className="visually-hidden">{t('plans.detail.actions')}</caption>
            <thead>
              <tr>
                <th scope="col">{t('plans.detail.actionId')}</th>
                <th scope="col">{t('plans.detail.actionType')}</th>
                <th scope="col">{t('plans.detail.target')}</th>
                <th scope="col">{t('plans.detail.flags')}</th>
              </tr>
            </thead>
            <tbody>
              {plan.actions.map((action) => {
                const type = String(action.type ?? '');
                const flags = [
                  DESTRUCTIVE.has(type) ? t('plans.detail.destructive') : null,
                  action.ai_proposed ? t('plans.detail.aiProposed') : null,
                ].filter(Boolean);
                return (
                  <tr key={String(action.id)}>
                    <td>
                      <code>{String(action.id)}</code>
                    </td>
                    <td>{t(`plans.actionTypes.${type}`, { defaultValue: type })}</td>
                    <td>
                      <bdi>{actionTarget(action)}</bdi>
                    </td>
                    <td>{flags.join(', ')}</td>
                  </tr>
                );
              })}
            </tbody>
          </table>

          {diff && (
            <section aria-labelledby="plan-diff-title">
              <h3 id="plan-diff-title">
                {diff.from_version
                  ? t('plans.detail.diffTitle', { version: diff.from_version })
                  : t('plans.detail.diffFirst')}
              </h3>
              {changes === 0 ? (
                <p>{t('plans.detail.diffNone')}</p>
              ) : (
                <p>
                  {t('plans.detail.diffCounts', {
                    added: diff.added.length,
                    removed: diff.removed.length,
                    changed: diff.changed.length,
                  })}
                </p>
              )}
            </section>
          )}

          {open && (
            <div className="actions">
              {auth.can(PLANS_APPROVE) && !plan.approved && (
                <button type="button" className="button" onClick={() => setDialog('approve')}>
                  {t('plans.detail.approve')}
                </button>
              )}
              {auth.can(PLANS_WRITE) && (
                <button
                  type="button"
                  className="button primary"
                  disabled={!plan.approved}
                  onClick={() => setDialog('apply')}
                >
                  {t('plans.detail.apply')}
                </button>
              )}
            </div>
          )}
          <ConfirmDialog
            open={dialog === 'approve'}
            onOpenChange={(isOpen) => !isOpen && setDialog(null)}
            title={t('plans.detail.approveTitle', { version: plan.version })}
            description={t('plans.detail.approveBody', {
              hash: plan.plan_hash,
              count: plan.actions.length,
            })}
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
        </>
      )}
    </section>
  );
}
