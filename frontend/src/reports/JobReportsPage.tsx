import { useTranslation } from 'react-i18next';
import { Link, useParams } from 'react-router';
import { Tabs } from '../components/ui/Tabs';
import { AssessmentPanel } from './AssessmentPanel';
import { EstimatePanel } from './EstimatePanel';
import { SummaryPanel } from './SummaryPanel';
import { ValidationPanel } from './ValidationPanel';

// One job's reports: live progress and summary, assessment, validation, and cost
// estimate (Req 11.7, 12.1-12.3, 12.6, 13.5, 25.4).

export function JobReportsPage() {
  const { jobId = '' } = useParams();
  const { t } = useTranslation();
  const tabs = [
    { value: 'summary', label: t('reports.summary.tab'), content: <SummaryPanel jobId={jobId} /> },
    { value: 'assessment', label: t('reports.assessment.tab'), content: <AssessmentPanel jobId={jobId} /> },
    { value: 'validation', label: t('reports.validation.tab'), content: <ValidationPanel jobId={jobId} /> },
    { value: 'estimate', label: t('reports.estimate.tab'), content: <EstimatePanel jobId={jobId} /> },
  ];
  return (
    <section aria-labelledby="reports-title">
      <p>
        <Link to="/">{t('common.back')}</Link>
      </p>
      <h2 id="reports-title">{t('reports.title')}</h2>
      <Tabs label={t('reports.tabs')} items={tabs} />
    </section>
  );
}
