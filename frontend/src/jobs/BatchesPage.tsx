import { useCallback, useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Link, useParams } from 'react-router';
import { api, unwrap, type Schemas } from '../api/client';
import { errorMessageKey } from '../lib/errors';
import { useFormatters } from '../lib/format';

// The Batches of a job, each with a link to its rollback screen (Req 8.5).

type BatchPage = Schemas['Page_BatchOut_'];

export function BatchesPage() {
  const { jobId = '' } = useParams();
  const { t, i18n } = useTranslation();
  const format = useFormatters();
  const [page, setPage] = useState<BatchPage | null>(null);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(
    () =>
      unwrap(
        api.GET('/api/v1/jobs/{job_id}/batches', {
          params: { path: { job_id: jobId }, query: { limit: 200 } },
        }),
      ),
    [jobId],
  );

  useEffect(() => {
    let active = true;
    load()
      .then((result) => active && setPage(result))
      .catch((caught: unknown) => active && setError(errorMessageKey(caught, i18n)));
    return () => {
      active = false;
    };
  }, [load, i18n]);

  return (
    <section aria-labelledby="batches-title">
      <p>
        <Link to="/">{t('common.back')}</Link>
      </p>
      <h2 id="batches-title">{t('batches.title')}</h2>
      <p>{t('batches.intro')}</p>
      {error && (
        <p className="banner error" role="alert">
          {t(error)}
        </p>
      )}
      {page === null && !error && <p>{t('common.loading')}</p>}
      {page && page.items.length === 0 && <p>{t('batches.empty')}</p>}
      {page && page.items.length > 0 && (
        <table className="table">
          <caption className="visually-hidden">{t('batches.title')}</caption>
          <thead>
            <tr>
              <th scope="col">{t('batches.name')}</th>
              <th scope="col">{t('batches.status')}</th>
              <th scope="col">{t('batches.items')}</th>
              <th scope="col">
                <span className="visually-hidden">{t('batches.actions')}</span>
              </th>
            </tr>
          </thead>
          <tbody>
            {page.items.map((batch) => (
              <tr key={batch.id}>
                <td>
                  <bdi>{batch.name}</bdi>
                </td>
                <td>{t(`batches.statuses.${batch.status}`)}</td>
                <td>{format.number(batch.item_count)}</td>
                <td>
                  <Link
                    to={`/jobs/${jobId}/batches/${batch.id}/rollback`}
                    aria-label={t('batches.rollbackOne', { name: batch.name })}
                  >
                    {t('batches.rollback')}
                  </Link>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </section>
  );
}
