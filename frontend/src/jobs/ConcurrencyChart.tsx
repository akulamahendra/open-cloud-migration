import { useTranslation } from 'react-i18next';
import type { Schemas } from '../api/client';
import { useFormatters } from '../lib/format';

// Concurrency over time from the Throughput_Controller's changes (Req 10.5): a step chart
// per provider account, with the same data in a table for screen readers and keyboard use.

type Event = Schemas['ConcurrencyEventOut'];

const WIDTH = 600;
const HEIGHT = 160;
const PAD = 24;
const COLORS = ['#2563eb', '#d97706', '#059669', '#7c3aed'];

export interface Point {
  x: number;
  y: number;
}

/** Step-line points for one account's events, scaled into the chart area. */
export function stepPoints(
  events: readonly Pick<Event, 'ts' | 'old' | 'new'>[],
  range: { start: number; end: number; max: number },
): Point[] {
  const span = Math.max(range.end - range.start, 1);
  const scaleX = (t: number) => PAD + ((t - range.start) / span) * (WIDTH - 2 * PAD);
  const scaleY = (v: number) => HEIGHT - PAD - (v / Math.max(range.max, 1)) * (HEIGHT - 2 * PAD);
  const points: Point[] = [];
  events.forEach((event, index) => {
    const x = scaleX(Date.parse(event.ts));
    if (index === 0) points.push({ x: scaleX(range.start), y: scaleY(event.old) });
    points.push({ x, y: points[points.length - 1]?.y ?? scaleY(event.old) });
    points.push({ x, y: scaleY(event.new) });
  });
  const last = points[points.length - 1];
  if (last) points.push({ x: scaleX(range.end), y: last.y });
  return points;
}

interface ConcurrencyChartProps {
  events: readonly Event[];
  max: number;
}

export function ConcurrencyChart({ events, max }: ConcurrencyChartProps) {
  const { t } = useTranslation();
  const format = useFormatters();
  if (events.length === 0) return <p>{t('throughput.empty')}</p>;
  const times = events.map((e) => Date.parse(e.ts));
  const range = { start: Math.min(...times), end: Math.max(...times), max };
  const accounts = [...new Set(events.map((e) => e.connector_account))];
  const viewBox = `0 0 ${WIDTH} ${HEIGHT}`;
  return (
    <figure className="chart">
      <svg
        viewBox={viewBox}
        width="100%"
        role="img"
        aria-label={t('throughput.chartLabel', { count: events.length })}
      >
        {accounts.map((account, index) => (
          <polyline
            key={account}
            data-account={account}
            fill="none"
            stroke={COLORS[index % COLORS.length]}
            strokeWidth={2}
            points={stepPoints(
              events.filter((e) => e.connector_account === account),
              range,
            )
              .map((p) => `${p.x.toFixed(1)},${p.y.toFixed(1)}`)
              .join(' ')}
          />
        ))}
      </svg>
      <table className="table">
        <caption>{t('throughput.tableCaption')}</caption>
        <thead>
          <tr>
            <th scope="col">{t('throughput.time')}</th>
            <th scope="col">{t('throughput.account')}</th>
            <th scope="col">{t('throughput.old')}</th>
            <th scope="col">{t('throughput.new')}</th>
            <th scope="col">{t('throughput.trigger')}</th>
          </tr>
        </thead>
        <tbody>
          {events.map((event) => (
            <tr key={`${event.ts}-${event.connector_account}-${event.new}`}>
              <td>{format.dateTime(event.ts)}</td>
              <td>
                <code>{event.connector_account.slice(0, 8)}</code>
              </td>
              <td>{format.number(event.old)}</td>
              <td>{format.number(event.new)}</td>
              <td>{t(`throughput.triggers.${event.trigger}`, { defaultValue: event.trigger })}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </figure>
  );
}
