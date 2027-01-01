import { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Link } from 'react-router';
import { api, unwrap, type Schemas } from '../api/client';
import { useAuth } from '../auth/AuthProvider';
import { SETUP_PATH } from '../components/AppShell';
import { errorMessageKey } from '../lib/errors';
import { useFormatters } from '../lib/format';
import { useSetupStatus } from '../setup/SetupStatusProvider';

type JobPage = Schemas['Page_JobOut_'];

export function HomePage() {
  const { t, i18n } = useTranslation();
  const auth = useAuth();
  const setup = useSetupStatus();
  const format = useFormatters();
  const [jobs, setJobs] = useState<JobPage | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let active = true;
    unwrap(api.GET('/api/v1/jobs', { params: { query: { limit: 10 } } }))
      .then((page) => active && setJobs(page))
      .catch((caught: unknown) => active && setError(errorMessageKey(caught, i18n)));
    return () => {
      active = false;
    };
  }, [i18n]);

  const needsSettings =
    auth.can('settings:manage') && setup.status !== null && !setup.status.settings_configured;

  return (
    <section aria-labelledby="home-title">
      <h2 id="home-title">{t('home.title')}</h2>
      {auth.user && (
        <p>{t('home.signedInAs', { email: auth.user.email, role: t(`roles.${auth.user.role}`) })}</p>
      )}
      {needsSettings && (
        <p className="banner info">
          {t('home.finishSetup')} <Link to={SETUP_PATH}>{t('home.finishSetupLink')}</Link>
        </p>
      )}
      <h3>{t('home.recentJobs')}</h3>
      {error && (
        <p className="banner error" role="alert">
          {t(error)}
        </p>
      )}
      {jobs && jobs.items.length === 0 && <p>{t('home.noJobs')}</p>}
      {jobs && jobs.items.length > 0 && (
        <>
          <p>{t('home.jobCount', { count: jobs.total, formatted: format.number(jobs.total) })}</p>
          <table className="table">
            <caption className="visually-hidden">{t('home.recentJobs')}</caption>
            <thead>
              <tr>
                <th scope="col">{t('jobs.id')}</th>
                <th scope="col">{t('jobs.status')}</th>
                <th scope="col">{t('jobs.created')}</th>
                <th scope="col">{t('jobs.mappings')}</th>
                <th scope="col">{t('jobs.batches')}</th>
                <th scope="col">{t('jobs.schedule')}</th>
                <th scope="col">{t('jobs.reports')}</th>
              </tr>
            </thead>
            <tbody>
              {jobs.items.map((job) => (
                <tr key={job.id}>
                  <td>
                    <code>{job.id.slice(0, 8)}</code>
                  </td>
                  <td>{t(`jobs.statuses.${job.status}`)}</td>
                  <td>{job.created_at ? format.dateTime(job.created_at) : ''}</td>
                  <td>
                    <Link to={`/jobs/${job.id}/mappings`}>{t('jobs.reviewMappings')}</Link>
                  </td>
                  <td>
                    <Link to={`/jobs/${job.id}/batches`}>{t('jobs.openBatches')}</Link>
                  </td>
                  <td>
                    <Link to={`/jobs/${job.id}/schedule`}>{t('jobs.openSchedule')}</Link>
                  </td>
                  <td>
                    <Link to={`/jobs/${job.id}/reports`}>{t('jobs.openReports')}</Link>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </>
      )}
    </section>
  );
}
