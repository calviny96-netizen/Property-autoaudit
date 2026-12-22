'use client';

import { useState, type ReactNode } from 'react';
import { Boxes, Lightbulb, MessageSquare, Target, UserRound, Users } from 'lucide-react';
import dynamic from 'next/dynamic';
import { colors } from '@/components/charts/palette';
import { BuyRentSplit, PostingHeatmap } from '@/components/app/dashboard-panels';
import { ChangeBadge, EmptyState, Panel, Segmented, StatCard } from '@/components/app/primitives';
import { categoryLabel, countLabel, number, shortDay } from '@/lib/format';
import type { MarketReport, ReportFact, ReportRegion, TeamReport } from '@/lib/types';

const BarsChart = dynamic(() => import('@/components/charts/charts').then((charts) => charts.BarsChart), { ssr: false });
const RingChart = dynamic(() => import('@/components/charts/charts').then((charts) => charts.RingChart), { ssr: false });

const percent = (part: number, whole: number) => `${whole ? ((part / whole) * 100).toFixed(1) : '0'}%`;

/** Home → Market: what everyone in the uploaded chats asks, next to the team's ready listings. The PDF prints the same answer. */
export function MarketView({ market, facts, loading, empty }: { market?: MarketReport; facts?: ReportFact[]; loading: boolean; empty: boolean }) {
  const [budgetKind, setBudgetKind] = useState<'sale' | 'rent'>('sale');
  const cards = market?.cards;
  const card = (key: 'buyers' | 'posts' | 'senders' | 'listings') => ({ value: cards?.[key].value ?? 0, change: cards ? cards[key].change : undefined, loading });
  const per = market?.posts.bucket === 'week' ? 'week' : 'day';
  return (
    <>
      <div className="grid grid-cols-2 gap-3 sm:gap-4 xl:grid-cols-4">
        <StatCard label="Unique buyers" icon={<Users />} tone="indigo" hint="The same request counts once" {...card('buyers')} />
        <StatCard label="Buyer posts" icon={<MessageSquare />} tone="cyan" hint="Reposts included" {...card('posts')} />
        <StatCard label="People asking" icon={<UserRound />} tone="hot" hint="Who posted a buyer request" {...card('senders')} />
        <StatCard label="Listings posted" icon={<Boxes />} tone="green" hint="The same listing counts once" {...card('listings')} />
      </div>

      {market && !empty && (
        <>
          <Highlights facts={facts ?? []} />

          <div className="grid gap-6 lg:grid-cols-2">
            <Panel className="lg:col-span-2" title="Where buyers are looking" description="Buyers from every chat compared with your team's ready listings. Neighbourhoods count for their region: Citraland is Surabaya Barat.">
              <RegionBars rows={market.regions} />
              <LocationNote market={market} />
            </Panel>

            {market.areas.map((panel) => (
              <Panel key={panel.region} title={`Neighbourhoods in ${panel.label}`} description="As buyers name them, with your team's ready listings there.">
                <BarsChart horizontal height={Math.max(220, panel.rows.length * 46)} ariaLabel={`Bar chart of buyers and ready listings per neighbourhood in ${panel.label}`}
                  labels={panel.rows.map((row) => row.label)}
                  series={[{ label: 'Buyers', data: panel.rows.map((row) => row.buyers), color: colors.blue }, { label: 'Our ready listings', data: panel.rows.map((row) => row.stock), color: colors.green }]} />
              </Panel>
            ))}

            <Panel className="lg:col-span-2" title="Opportunities for your team" description="Neighbourhood and property type with more buyers than your team has ready listings, biggest shortage first.">
              {market.opportunities.length ? (
                <Table head={['Neighbourhood', 'Type', 'Buy or rent', 'Buyers', 'Ready listings', 'Short']} numeric={3}
                  rows={market.opportunities.map((row) => ({
                    key: `${row.area}-${row.category}-${row.transaction}`,
                    cells: [row.area_label, categoryLabel(row.category), row.transaction_label, number(row.buyers), number(row.stock), number(row.short)],
                  }))} />
              ) : <EmptyState compact icon={<Target />} title="No clear shortage" description="Your ready listings cover what buyers asked for in this period." />}
            </Panel>

            <Panel title="Most wanted property types" description="Property types in the buyer requests, and whether buyers want to buy or rent.">
              {market.categories.length ? (
                <div className="space-y-5">
                  <RingChart caption="buyers" ariaLabel="Ring chart of the property types buyers ask for" items={market.categories.map((item) => ({ label: categoryLabel(item.key), value: item.value }))} />
                  <BuyRentSplit rows={market.transactions} />
                </div>
              ) : <EmptyState compact title="No buyer requests yet" />}
            </Panel>

            <Panel title="Buyer budgets" description="Buyers by the budget they mention. Rent budgets are per year (monthly rent counts as 12 months). Prices per m² are left out." bodyClassName="space-y-3">
              <Segmented label="Budget type" value={budgetKind} onChange={setBudgetKind} options={[{ id: 'sale', label: 'Buy' }, { id: 'rent', label: 'Rent' }]} />
              <BarsChart horizontal height={260} ariaLabel="Bar chart of buyer budgets" labels={budgetKind === 'rent' ? (market.budget.rent_labels ?? market.budget.labels) : market.budget.labels}
                series={[{ label: budgetKind === 'sale' ? 'Buyers (buy)' : 'Buyers (rent)', data: market.budget[budgetKind], color: budgetKind === 'sale' ? colors.blue : colors.teal }]} />
              {market.budget.skipped > 0 && <p className="text-caption text-muted">{countLabel(market.budget.skipped, 'buyer')} did not mention a budget that can be compared.</p>}
            </Panel>

            <Panel className="lg:col-span-2" title="Buyer posts" description={`Buyer requests posted per ${per}, reposts included, next to the period before.`}>
              <BarsChart height={260} ariaLabel="Bar chart of buyer posts compared with the period before"
                labels={market.posts.labels.map((iso) => (per === 'week' ? `Wk of ${shortDay(iso)}` : shortDay(iso)))}
                series={[{ label: 'Period before', data: market.posts.previous, color: colors.unmatched }, { label: 'This period', data: market.posts.current, color: colors.blue }]} />
            </Panel>

            <Panel className="lg:col-span-2" title="When buyers post" description="Buyer posts by weekday and hour sent (WIB), reposts included.">
              <PostingHeatmap title="Buyer posts" counts={market.hours} color={colors.blue} />
            </Panel>
          </div>
        </>
      )}
    </>
  );
}

function LocationNote({ market }: { market: MarketReport }) {
  const notes = ['A buyer who names two regions counts in both.'];
  if (market.no_location) notes.push(`${countLabel(market.no_location, 'buyer')} named no location.`);
  if (market.unknown_location) notes.push(`${countLabel(market.unknown_location, 'buyer')} named a place that is not recognised yet.`);
  return <p className="mt-3 text-caption text-muted">{notes.join(' ')}</p>;
}

/** Buyers per region with the change on the period before and the team's ready listings. */
export function RegionBars({ rows }: { rows: ReportRegion[] }) {
  if (!rows.length) return <EmptyState compact title="No locations found yet" />;
  const top = Math.max(...rows.map((row) => row.buyers), 1);
  return (
    <ul className="space-y-3.5">
      {rows.map((row) => (
        <li key={row.key}>
          <div className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-1 text-sm">
            <span className="font-medium text-foreground">{row.key === 'other' ? 'Other cities' : row.key === 'surabaya' ? 'Surabaya (no region)' : row.label}</span>
            <span className="flex items-center gap-2 text-muted tabular-nums">
              <strong className="font-semibold text-foreground">{countLabel(row.buyers, 'buyer')}</strong>
              <ChangeBadge change={row.change} />
              <span>{countLabel(row.stock, 'ready listing')}</span>
            </span>
          </div>
          <div className="mt-1.5 h-2.5 overflow-hidden rounded-full bg-default" role="presentation">
            <div className="h-full rounded-full" style={{ width: `${(row.buyers / top) * 100}%`, background: colors.blue }} />
          </div>
        </li>
      ))}
    </ul>
  );
}

export function Highlights({ facts }: { facts: ReportFact[] }) {
  if (!facts.length) return null;
  return (
    <Panel title={<span className="flex items-center gap-2"><Lightbulb className="size-5 text-warning" aria-hidden="true" />Highlights</span>} description="Worked out from the data of this period.">
      <ol className="space-y-3">
        {facts.map((fact, index) => {
          const [title, detail] = factText(fact);
          return (
            <li key={fact.kind} className="flex gap-3">
              <span aria-hidden="true" className="flex size-6 shrink-0 items-center justify-center rounded-full bg-accent/10 text-xs font-bold text-accent">{index + 1}</span>
              <span><span className="block font-semibold text-foreground">{title}</span><span className="block text-sm text-muted">{detail}</span></span>
            </li>
          );
        })}
      </ol>
    </Panel>
  );
}

function factText(fact: ReportFact): [string, string] {
  switch (fact.kind) {
    case 'region': return [
      `${fact.label} is wanted most: ${number(fact.buyers)} of ${countLabel(fact.total, 'buyer')} (${percent(fact.buyers, fact.total)}).`,
      fact.areas.length ? `Mostly ${fact.areas.map((area) => `${area.label} (${countLabel(area.buyers, 'buyer')})`).join(' and ')}.` : 'Counted from every WhatsApp chat.'];
    case 'opportunity': return [
      `Short on ${categoryLabel(fact.category).toLowerCase()} to ${fact.transaction === 'rent' ? 'rent' : 'buy'} in ${fact.area_label}.`,
      `${countLabel(fact.buyers, 'buyer')} asked; your team has ${fact.stock ? countLabel(fact.stock, 'ready listing') : 'no ready listings'}.`];
    case 'stale': return [
      `${countLabel(fact.listings, 'team listing')} not posted for more than 30 days.`,
      `That is ${percent(fact.listings, fact.total)} of your ready stock. Check whether they are still available.`];
  }
}

/** Home → Our team: how fresh the stock is, and one line per sales. */
export function TeamStock({ team }: { team: TeamReport }) {
  const parts = [
    { label: '7 days or less', value: team.ages.week, color: colors.green },
    { label: '8–30 days', value: team.ages.month, color: colors.cyan },
    { label: 'More than 30 days', value: team.ages.old, color: colors.amber },
  ];
  const total = parts.reduce((sum, part) => sum + part.value, 0);
  const active = team.sales.filter((row) => row.ready || row.listings || row.buyers);
  return (
    <>
      <Panel title="Stock age" description="Days since each ready listing was last posted.">
        {total ? <RingChart caption="ready listings" ariaLabel="Ring chart of ready listings by days since the last post" items={parts} /> : <EmptyState compact title="No ready listings yet" />}
      </Panel>
      <Panel className="lg:col-span-2" title="Activity per sales" description="Ready listings now, and what each sales posted in this period. A listing posted by two sales counts for both.">
        {active.length ? (
          <Table head={['Sales', 'Ready listings', 'Listings posted', 'Buyers', 'Not posted > 30 days']} numeric={1}
            rows={active.slice(0, 60).map((row) => ({
              key: row.key || 'none',
              cells: [<span key="name"><span className="font-medium text-foreground">{row.label}</span>{row.phone && <span className="block text-caption text-muted">{row.phone}</span>}</span>,
                number(row.ready), number(row.listings), number(row.buyers), row.ready ? `${number(row.old)} (${percent(row.old, row.ready)})` : '-'],
            }))} />
        ) : <EmptyState compact title="No listings yet" />}
      </Panel>
    </>
  );
}

/** A plain table; columns from ``numeric`` on are right-aligned numbers. */
function Table({ head, rows, numeric }: { head: string[]; rows: { key: string; cells: ReactNode[] }[]; numeric: number }) {
  const align = (index: number) => (index >= numeric ? 'text-right tabular-nums' : 'text-left');
  return (
    <div className="max-h-[32rem] overflow-auto">
      <table className="w-full min-w-[34rem] text-sm">
        <thead className="sticky top-0 bg-surface">
          <tr>{head.map((label, index) => <th key={label} scope="col" className={`border-b border-border px-2 py-2 text-caption font-semibold text-muted ${align(index)}`}>{label}</th>)}</tr>
        </thead>
        <tbody>
          {rows.map((row) => (
            <tr key={row.key} className="border-b border-separator last:border-0">
              {row.cells.map((cell, index) => <td key={head[index]} className={`px-2 py-2.5 ${align(index)} ${index === 0 ? 'font-medium text-foreground' : 'text-foreground'}`}>{cell}</td>)}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
