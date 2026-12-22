'use client';

import { colors } from '@/components/charts/palette';
import { number } from '@/lib/format';

/* Panels both Home views (Market and Our team) draw. */

const WEEKDAYS = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'];
const HOURS = Array.from({ length: 24 }, (_, hour) => hour);
const clockHour = (hour: number) => String(hour).padStart(2, '0');

export function PostingHeatmap({ title, counts, color }: { title: string; counts: number[][]; color: string }) {
  const totals = HOURS.map((hour) => counts.reduce((sum, day) => sum + day[hour], 0));
  const peak = Math.max(...totals);
  const busiestHours = HOURS.filter((hour) => totals[hour] === peak);
  const maxCell = Math.max(...counts.flat());
  return (
    <section className="min-w-0 space-y-2">
      <h3 className="text-sm font-semibold text-foreground">{title}</h3>
      {peak > 0 ? (
        <>
          <p className="text-sm text-muted">
            Busiest {busiestHours.length === 1 ? 'hour' : 'hours'}{' '}
            <strong className="text-foreground">
              {busiestHours.length === 24 ? 'All 24 hours' : busiestHours.map((hour) => (
                `${clockHour(hour)}:00–${clockHour(hour)}:59`
              )).join(', ')} WIB
            </strong>{' '}
            · {number(peak)} {busiestHours.length > 1 ? 'each' : 'total'}
          </p>
          {/* oxlint-disable-next-line jsx-a11y/no-noninteractive-tabindex -- Keyboard users need to reach the scroll container. */}
          <section className="overflow-x-auto focus-visible:outline-2 focus-visible:outline-accent" tabIndex={0} aria-label={`${title} heatmap, scroll to see all hours`}>
            <table className="w-full min-w-max border-separate border-spacing-1 text-center text-xs tabular-nums">
              <caption className="sr-only">{title} by weekday and hour in WIB</caption>
              <thead>
                <tr>
                  <th scope="col" className="text-left font-medium text-muted">Day</th>
                  {HOURS.map((hour) => <th key={hour} scope="col" className="min-w-8 font-medium text-muted">{clockHour(hour)}</th>)}
                </tr>
              </thead>
              <tbody>
                {WEEKDAYS.map((day, index) => (
                  <tr key={day}>
                    <th scope="row" className="pr-1 text-left font-medium text-muted">{day}</th>
                    {counts[index].map((count, hour) => (
                      <td key={hour} className={`h-7 rounded px-1 ${count ? 'font-medium text-foreground' : 'bg-default text-muted'}`}
                        style={count ? { backgroundColor: `color-mix(in srgb, ${color} ${12 + 36 * count / maxCell}%, transparent)` } : undefined}
                        title={`${day} ${clockHour(hour)}:00–${clockHour(hour)}:59 WIB · ${number(count)}`}>
                        {number(count)}
                      </td>
                    ))}
                  </tr>
                ))}
              </tbody>
            </table>
          </section>
          <p className="text-caption text-muted">Darker cells show more activity within this heatmap.</p>
        </>
      ) : <p className="text-sm text-muted">No posts in this period.</p>}
    </section>
  );
}

/** Buy vs rent share of the buyer requests, as one bar with both numbers. */
export function BuyRentSplit({ rows }: { rows: { key: string; label: string; value: number }[] }) {
  const total = rows.reduce((sum, row) => sum + row.value, 0) || 1;
  const palette: Record<string, string> = { sale: colors.blue, rent: colors.teal, both: colors.violet, unknown: colors.slate };
  return (
    <div>
      <p className="mb-2 text-sm font-semibold text-foreground">Buy or rent</p>
      <div className="flex h-3 overflow-hidden rounded-full bg-default" role="presentation">
        {rows.map((row) => <div key={row.key} style={{ width: `${(row.value / total) * 100}%`, background: palette[row.key] ?? colors.slate }} />)}
      </div>
      <ul className="mt-2 flex flex-wrap gap-x-4 gap-y-1 text-sm">
        {rows.map((row) => (
          <li key={row.key} className="flex items-center gap-1.5">
            <span aria-hidden="true" className="size-2.5 rounded-full" style={{ background: palette[row.key] ?? colors.slate }} />
            <span className="font-medium">{row.label}</span>
            <span className="font-bold tabular-nums">{number(row.value)}</span>
            <span className="text-muted tabular-nums">{Math.round((row.value / total) * 100)}%</span>
          </li>
        ))}
      </ul>
    </div>
  );
}
