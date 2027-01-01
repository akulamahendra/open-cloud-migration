import { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Link } from 'react-router';
import { api, unwrap, type Schemas } from '../api/client';
import { errorMessageKey } from '../lib/errors';
import { useFormatters } from '../lib/format';

// Migration_Plans waiting for approval or already applied (Req 20.2, 21.7).

type PlanPage = Schemas['Page_PlanOut_'];

export function PlansPage() {
  const { t, i18n } = useTranslation();
  const format = useFormatters();
  const [page, setPage] = useState<PlanPage | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let active = true;
    unwrap(api.GET('/api/v1/plans', { params: { query: { limit: 200 } } }))
      .then((result) => active && setPage(result))
      .catch((caught: unknown) => active && setError(errorMessageKey(caught, i18n)));
    return () => {
      active = false;
    };
  }, [i18n]);

  return (
    <section aria-labelledby="plans-title">
      <h2 id="plans-title">{t('plans.title')}</h2>
      <p>{t('plans.intro')}</p>
      {error && (
        <p className="banner error" role="alert">
          {t(error)}
        </p>
      )}
      {page === null && !error && <p>{t('common.loading')}</p>}
      {page && page.items.length === 0 && <p>{t('plans.empty')}</p>}
      {page && page.items.length > 0 && (
        <table className="table">
          <caption className="visually-hidden">{t('plans.title')}</caption>
          <thead>
            <tr>
              <th scope="col">{t('plans.name')}</th>
              <th scope="col">{t('plans.version')}</th>
              <th scope="col">{t('plans.status')}</th>
              <th scope="col">{t('plans.origin')}</th>
              <th scope="col">{t('plans.created')}</th>
            </tr>
          </thead>
          <tbody>
            {page.items.map((plan) => (
              <tr key={plan.id}>
                <td>
                  <Link to={`/plans/${plan.id}`}>
                    <bdi>{plan.name}</bdi>
                  </Link>
                </td>
                <td>{format.number(plan.version)}</td>
                <td>{t(`plans.statuses.${plan.status}`)}</td>
                <td>{t(`plans.origins.${plan.origin}`)}</td>
                <td>{format.dateTime(plan.created_at)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </section>
  );
}
