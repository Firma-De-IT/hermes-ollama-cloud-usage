// Ollama Cloud Usage — Hermes Desktop plugin
// Full sidebar page (/ollama-cloud-usage) + right status bar chip with quick popover.
// Reads live data through the companion backend at /api/plugins/ollama-cloud-usage/.

import {
  Badge,
  Button,
  compactNumber,
  ErrorState,
  host,
  icons,
  PALETTE_AREA,
  Popover,
  PopoverContent,
  PopoverTrigger,
  queryClient,
  ROUTES_AREA,
  SegmentedControl,
  Separator,
  SIDEBAR_NAV_AREA,
  Skeleton,
  STATUSBAR_AREAS,
  StatusDot,
  useQuery,
  useValue,
} from '@hermes/plugin-sdk';
import { useState } from 'react';
import { jsx, jsxs } from 'react/jsx-runtime';

const ID = 'ollama-cloud-usage';
const ROUTE_PATH = '/ollama-cloud-usage';
const QUERY_ROOT = ['plugin', ID];
const SUMMARY_POLL_MS = 120_000;
const OVERVIEW_POLL_MS = 120_000;

const RANGE_OPTIONS = [
  { id: '24h', label: '24h' },
  { id: '7d', label: '7d' },
  { id: '30d', label: '30d' },
];

const CSS = `
.ocu-chip {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  height: 100%;
  padding: 0 6px;
  border: none;
  background: transparent;
  color: var(--ui-text-secondary);
  font-size: 11px;
  line-height: 1;
  cursor: pointer;
  white-space: nowrap;
  border-radius: 3px;
  transition: background 120ms ease, color 120ms ease;
}
.ocu-chip:hover {
  background: var(--ui-bg-tertiary);
  color: var(--ui-text-primary);
}
.ocu-chip-bar {
  display: inline-block;
  width: 28px;
  height: 4px;
  border-radius: 999px;
  background: var(--ui-stroke-secondary);
  overflow: hidden;
  flex-shrink: 0;
}
.ocu-chip-fill {
  display: block;
  height: 100%;
  border-radius: 999px;
  transition: width 240ms ease;
}
.ocu-popover {
  width: 320px;
  padding: 14px;
  font-size: 12px;
  color: var(--ui-text-primary);
}
.ocu-progress-track {
  width: 100%;
  height: 8px;
  border-radius: 999px;
  background: var(--ui-bg-tertiary);
  overflow: hidden;
}
.ocu-progress-fill {
  height: 100%;
  border-radius: 999px;
  transition: width 240ms ease;
}
.ocu-page {
  height: 100%;
  overflow-y: auto;
  padding: 24px 28px 40px;
  color: var(--ui-text-primary);
}
.ocu-shell {
  max-width: 1080px;
  display: flex;
  flex-direction: column;
  gap: 20px;
}
.ocu-card {
  background: var(--ui-bg-secondary);
  border: 1px solid var(--ui-stroke-secondary);
  border-radius: 10px;
  padding: 16px 18px;
}
.ocu-stat-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(180px, 1fr));
  gap: 12px;
}
.ocu-chart-bars {
  display: flex;
  align-items: flex-end;
  gap: 4px;
  height: 148px;
  padding-top: 12px;
}
.ocu-bar-col {
  flex: 1 1 0;
  min-width: 4px;
  height: 100%;
  display: flex;
  flex-direction: column;
  justify-content: flex-end;
  align-items: stretch;
  position: relative;
}
.ocu-bar-fill {
  width: 100%;
  border-radius: 3px 3px 1px 1px;
  background: var(--ui-accent, #3b82f6);
  opacity: 0.85;
  transition: opacity 120ms ease, height 200ms ease;
}
.ocu-bar-col:hover .ocu-bar-fill {
  opacity: 1;
}
.ocu-table {
  width: 100%;
  border-collapse: collapse;
  font-size: 12.5px;
}
.ocu-table th {
  text-align: left;
  font-weight: 500;
  font-size: 11px;
  text-transform: uppercase;
  letter-spacing: 0.04em;
  color: var(--ui-text-tertiary);
  padding: 8px 10px;
  border-bottom: 1px solid var(--ui-stroke-secondary);
}
.ocu-table td {
  padding: 9px 10px;
  border-bottom: 1px solid var(--ui-stroke-secondary);
  color: var(--ui-text-primary);
  vertical-align: middle;
}
.ocu-table tr:last-child td {
  border-bottom: none;
}
.ocu-num {
  font-variant-numeric: tabular-nums;
}
.ocu-table th.ocu-num,
.ocu-table td.ocu-num {
  text-align: right;
  white-space: nowrap;
}
.ocu-mono {
  font-family: var(--font-mono, ui-monospace, SFMono-Regular, monospace);
}
`;

function fmtUsd(value) {
  if (value === null) return '—';
  const num = Number(value || 0);
  if (num === 0) return '$0.00';
  if (num > 0 && num < 0.0001) return '< $0.0001';
  if (num < 0.01) return `$${num.toFixed(4)}`;
  return `$${num.toFixed(2)}`;
}

// null = the source does not report it; never show that as zero.
function fmtCount(value) {
  return value === null ? '—' : compactNumber(value || 0);
}

function fmtPct(value) {
  return value === null ? '—' : `${Number(value || 0).toFixed(1)}%`;
}

function meteringNote(usage, multi) {
  const m = usage?.metering;
  if (m?.source === 'none') {
    return multi
      ? 'Ollama reports only request counts on this plan. Choose All to see spend and tokens recorded by Hermes.'
      : 'Ollama reports only request counts on this plan, and Hermes has no usage records to read.';
  }
  if (m?.source !== 'hermes') return null;
  const unpriced = m.unpriced?.length ? ` No price for: ${m.unpriced.join(', ')}.` : '';
  return `Ollama reports only request counts on this plan. Spend and tokens come from this Hermes profile (${compactNumber(m.hermes_requests || 0)} calls recorded, ${compactNumber(usage?.totals?.request_count || 0)} requests at Ollama). Spend is an estimate at list prices, not a charge.${unpriced}`;
}

function fmtPlan(plan) {
  if (!plan) return 'Cloud';
  return String(plan).charAt(0).toUpperCase() + String(plan).slice(1);
}

function toneForUsedPct(pct) {
  if (pct >= 90) return 'bad';
  if (pct >= 75) return 'warn';
  return 'good';
}

function fillColorForPct(pct) {
  if (pct >= 90) return 'var(--ui-danger, #ef4444)';
  if (pct >= 75) return 'var(--ui-warning, #f59e0b)';
  return 'var(--ui-accent, #22c55e)';
}

function fmtResetCountdown(iso) {
  if (!iso) return '—';
  const target = Date.parse(iso);
  if (Number.isNaN(target)) return iso;
  const diffMs = target - Date.now();
  if (diffMs <= 0) return 'Resetting soon';
  const totalMins = Math.floor(diffMs / 60_000);
  const days = Math.floor(totalMins / (60 * 24));
  const hours = Math.floor((totalMins % (60 * 24)) / 60);
  const mins = totalMins % 60;
  if (days > 0) return `${days}d ${hours}h`;
  if (hours > 0) return `${hours}h ${mins}m`;
  return `${mins}m`;
}

function fmtDateShort(iso) {
  if (!iso) return '—';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return String(iso);
  return d.toLocaleDateString(undefined, { month: 'short', day: 'numeric', year: 'numeric' });
}

function fmtBucketLabel(iso, granularity) {
  if (!iso) return '';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return String(iso);
  if (granularity === 'hour') {
    return d.toLocaleTimeString(undefined, { hour: '2-digit', minute: '2-digit' });
  }
  return d.toLocaleDateString(undefined, { month: 'short', day: 'numeric' });
}

function fmtUpdatedAgo(iso) {
  if (!iso) return '';
  const ts = Date.parse(iso);
  if (Number.isNaN(ts)) return '';
  const sec = Math.max(0, Math.floor((Date.now() - ts) / 1000));
  if (sec < 10) return 'just now';
  if (sec < 60) return `${sec}s ago`;
  const min = Math.floor(sec / 60);
  return `${min}m ago`;
}

function errorMessage(error) {
  if (!error) return 'Unknown error';
  if (typeof error === 'string') return error;
  if (error.detail && typeof error.detail === 'object' && error.detail.message) return error.detail.message;
  if (error.message) return error.message;
  return String(error);
}

function limitLabel(inc) {
  if (inc?.limit_name === 'session') return 'Session limit';
  if (inc?.limit_name === 'weekly') return 'Weekly limit';
  return 'Available balance';
}

// The other legacy limit (the one that is NOT driving the headline number).
function otherLimit(inc) {
  if (inc?.kind !== 'legacy') return null;
  const other = inc?.limit_name === 'session' ? 'weekly' : 'session';
  const value = inc?.legacy?.[other];
  return value ? { name: other === 'session' ? 'Session' : 'Weekly', value } : null;
}

// Only the limits this plan really has: a missing one is not "0% left".
function legacyLimitsText(inc) {
  return [['Session', inc?.legacy?.session], ['Weekly', inc?.legacy?.weekly]]
    .filter(([, limit]) => limit)
    .map(([name, limit]) => `${name} ${Number(limit.remaining_percent || 0).toFixed(0)}%`)
    .join(' · ');
}

// No included allowance: the account runs on purchased credits alone.
function isPrepaid(bal) {
  return bal?.included?.kind === 'credits' && !(Number(bal.included.allowance_usd) > 0);
}

function shortLabel(acc) {
  if (!acc) return '';
  const label = String(acc.label || `#${acc.index}`);
  return label === 'OLLAMA_API_KEY' ? `#${acc.index}` : label.length > 14 ? `${label.slice(0, 13)}…` : label;
}

function accountRemainingText(acc) {
  const inc = acc?.balance?.included;
  if (!inc) return acc?.error?.message || 'No data';
  if (inc.kind === 'legacy') {
    const s = inc.legacy?.session;
    const w = inc.legacy?.weekly;
    const parts = [];
    if (s) parts.push(`S ${Number(s.remaining_percent || 0).toFixed(0)}%`);
    if (w) parts.push(`W ${Number(w.remaining_percent || 0).toFixed(0)}%`);
    return `${parts.join(' · ')} left`;
  }
  if (isPrepaid(acc.balance)) return `${fmtUsd(acc.balance.purchased?.balance_usd)} left`;
  return `${fmtUsd(inc.remaining_usd)} / ${fmtUsd(inc.allowance_usd)} left`;
}

function accountState(acc) {
  if (acc?.pool_status === 'dead') return { tone: 'bad', text: 'Key rejected' };
  if (acc?.pool_status === 'exhausted') {
    return {
      tone: 'bad',
      text: acc.pool_status_until ? `Paused ${fmtResetCountdown(acc.pool_status_until)}` : 'Paused',
    };
  }
  if (acc?.error) return { tone: 'bad', text: 'Error' };
  const used = Number(acc?.balance?.included?.used_pct || 0);
  return { tone: toneForUsedPct(used), text: acc?.active ? 'In use' : 'Ready' };
}

function AccountsList({ accounts, selectedId, onSelect }) {
  return jsx('div', {
    style: { display: 'flex', flexDirection: 'column', gap: '4px' },
    children: accounts.map((acc) => {
      const state = accountState(acc);
      const selected = selectedId === acc.id;
      return jsxs(onSelect ? 'button' : 'div', {
        type: onSelect ? 'button' : undefined,
        onClick: onSelect ? () => onSelect(acc.id) : undefined,
        title: acc.error?.message || `${acc.label}: ${accountRemainingText(acc)}`,
        style: {
          display: 'grid',
          gridTemplateColumns: 'auto 1fr auto',
          alignItems: 'center',
          gap: '8px',
          padding: '5px 8px',
          borderRadius: '6px',
          border: 'none',
          textAlign: 'left',
          font: 'inherit',
          color: 'inherit',
          cursor: onSelect ? 'pointer' : 'default',
          background: selected || acc.active ? 'var(--ui-bg-tertiary)' : 'transparent',
          fontSize: '11.5px',
        },
        children: [
          jsx(StatusDot, { tone: state.tone }),
          jsxs('span', {
            style: { display: 'flex', flexDirection: 'column', minWidth: 0 },
            children: [
              jsx('span', {
                style: { fontWeight: acc.active ? 600 : 500, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' },
                children: `${acc.index}. ${acc.label}`,
              }),
              jsx('span', { style: { color: 'var(--ui-text-tertiary)', fontSize: '10.5px' }, children: state.text }),
            ],
          }),
          jsx('span', {
            className: 'ocu-num',
            style: { whiteSpace: 'nowrap', color: acc.error ? 'var(--ui-text-tertiary)' : undefined },
            children: acc.error ? '—' : accountRemainingText(acc),
          }),
        ],
      }, acc.id);
    }),
  });
}

function StatCard({ label, value, sub, icon: Icon }) {
  return jsxs('div', {
    className: 'ocu-card',
    style: { display: 'flex', flexDirection: 'column', gap: '6px' },
    children: [
      jsxs('div', {
        style: {
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'space-between',
          color: 'var(--ui-text-tertiary)',
          fontSize: '11.5px',
          fontWeight: 500,
        },
        children: [
          jsx('span', { children: label }),
          Icon ? jsx(Icon, { className: 'size-3.5' }) : null,
        ],
      }),
      jsx('div', {
        className: 'ocu-num',
        style: { textAlign: 'left', fontSize: '22px', fontWeight: 600, letterSpacing: '-0.02em' },
        children: value,
      }),
      sub
        ? jsx('div', {
            style: { fontSize: '11.5px', color: 'var(--ui-text-secondary)' },
            children: sub,
          })
        : null,
    ],
  });
}

function SpendChart({ buckets, granularity }) {
  if (!buckets || buckets.length === 0) {
    return jsx('div', {
      style: { padding: '24px 0', textAlign: 'center', color: 'var(--ui-text-tertiary)', fontSize: '12px' },
      children: 'No usage recorded in this window.',
    });
  }
  const maxUsd = Math.max(...buckets.map(b => Number(b.usage_usd || 0)), 0.0001);
  const firstLabel = fmtBucketLabel(buckets[0]?.timestamp, granularity);
  const midLabel = fmtBucketLabel(buckets[Math.floor(buckets.length / 2)]?.timestamp, granularity);
  const lastLabel = fmtBucketLabel(buckets[buckets.length - 1]?.timestamp, granularity);

  return jsxs('div', {
    children: [
      jsx('div', {
        className: 'ocu-chart-bars',
        role: 'img',
        'aria-label': 'Ollama Cloud spend over time',
        children: buckets.map((b, idx) => {
          const usd = Number(b.usage_usd || 0);
          const pct = usd > 0 ? Math.max(4, Math.round((usd / maxUsd) * 100)) : 0;
          const label = fmtBucketLabel(b.timestamp, granularity);
          const title = `${label}: ${fmtUsd(usd)} · ${compactNumber(b.request_count || 0)} req · ${compactNumber((b.input_tokens || 0) + (b.output_tokens || 0))} tok`;
          return jsx(
            'div',
            {
              className: 'ocu-bar-col',
              title,
              children: jsx('div', {
                className: 'ocu-bar-fill',
                style: {
                  height: usd > 0 ? `${pct}%` : '2px',
                  opacity: usd > 0 ? undefined : 0.18,
                },
              }),
            },
            b.timestamp || idx
          );
        }),
      }),
      jsxs('div', {
        style: {
          display: 'flex',
          justifyContent: 'space-between',
          marginTop: '6px',
          fontSize: '11px',
          color: 'var(--ui-text-tertiary)',
        },
        children: [
          jsx('span', { children: firstLabel }),
          jsx('span', { children: midLabel }),
          jsx('span', { children: lastLabel }),
        ],
      }),
    ],
  });
}

function ModelsTable({ models, remainder }) {
  const rows = remainder ? [...(models || []), remainder] : (models || []);
  if (rows.length === 0) {
    return jsx('div', {
      style: { padding: '18px 0', textAlign: 'center', color: 'var(--ui-text-tertiary)', fontSize: '12px' },
      children: 'No model requests in this period.',
    });
  }
  return jsxs('table', {
    className: 'ocu-table',
    children: [
      jsx('thead', {
        children: jsxs('tr', {
          children: [
            jsx('th', { children: 'Model' }),
            jsx('th', { className: 'ocu-num', children: 'Spend' }),
            jsx('th', { className: 'ocu-num', children: 'Share' }),
            jsx('th', { className: 'ocu-num', children: 'Requests' }),
            jsx('th', { className: 'ocu-num', children: 'Input' }),
            jsx('th', { className: 'ocu-num', children: 'Cached' }),
            jsx('th', { className: 'ocu-num', children: 'Output' }),
            jsx('th', { className: 'ocu-num', children: 'Cache Hit' }),
          ],
        }),
      }),
      jsx('tbody', {
        children: rows.map(row =>
          jsxs(
            'tr',
            {
              children: [
                jsx('td', {
                  className: 'ocu-mono',
                  style: { fontSize: '12px', fontWeight: 500 },
                  children: row.model,
                }),
                jsx('td', { className: 'ocu-num', style: { fontWeight: 600 }, children: fmtUsd(row.usage_usd) }),
                jsx('td', {
                  className: 'ocu-num',
                  style: { color: 'var(--ui-text-secondary)' },
                  children: fmtPct(row.share_pct),
                }),
                jsx('td', { className: 'ocu-num', children: fmtCount(row.request_count) }),
                jsx('td', { className: 'ocu-num', children: fmtCount(row.input_tokens) }),
                jsx('td', { className: 'ocu-num', children: fmtCount(row.cached_input_tokens) }),
                jsx('td', { className: 'ocu-num', children: fmtCount(row.output_tokens) }),
                jsx('td', {
                  className: 'ocu-num',
                  style: { color: 'var(--ui-text-secondary)' },
                  children: fmtPct(row.cache_hit_pct),
                }),
              ],
            },
            row.model
          )
        ),
      }),
    ],
  });
}

function NotConfiguredCard({ message }) {
  return jsxs('div', {
    className: 'ocu-card',
    style: { display: 'flex', flexDirection: 'column', gap: '8px', maxWidth: '560px' },
    children: [
      jsxs('div', {
        style: { display: 'flex', alignItems: 'center', gap: '8px', fontWeight: 600, fontSize: '14px' },
        children: [
          jsx(icons.KeyRound, { className: 'size-4' }),
          jsx('span', { children: 'OLLAMA_API_KEY not configured' }),
        ],
      }),
      jsx('p', {
        style: { margin: 0, color: 'var(--ui-text-secondary)', fontSize: '13px', lineHeight: 1.5 },
        children: message || 'Set OLLAMA_API_KEY with `hermes plugins config ollama-cloud-usage` to display live Ollama Cloud usage.',
      }),
    ],
  });
}

function UsagePage({ ctx, cacheRoot }) {
  const connection = useValue(host.state.connectionId) || 'local';
  const profile = useValue(host.state.profile) || 'default';
  const [range, setRange] = useState('30d');
  const [account, setAccount] = useState('all');
  const [refreshing, setRefreshing] = useState(false);

  const accountQs = account !== 'active' ? `&account=${encodeURIComponent(account)}` : '';
  const queryKey = [...cacheRoot, connection, profile, 'overview', range, account];
  const query = useQuery({
    queryKey,
    retry: false,
    refetchInterval: OVERVIEW_POLL_MS,
    queryFn: () => ctx.rest(`/overview?range=${encodeURIComponent(range)}${accountQs}`),
  });

  async function handleForceRefresh() {
    setRefreshing(true);
    try {
      const fresh = await ctx.rest(`/overview?range=${encodeURIComponent(range)}${accountQs}&force=true`);
      queryClient.setQueryData(queryKey, fresh);
      queryClient.invalidateQueries({ queryKey: [...cacheRoot, connection, profile, 'summary'] });
    } catch {
      await query.refetch();
    } finally {
      setRefreshing(false);
    }
  }

  const data = query.data;
  const bal = data?.balance;
  const inc = bal?.included;
  const usage = data?.usage;
  const totals = usage?.totals;
  const usedPct = Number(inc?.used_pct || 0);
  const isLegacy = inc?.kind === 'legacy';
  const prepaid = isPrepaid(bal);
  const accounts = data?.accounts || [];
  const multi = accounts.length > 1;
  const shownAcc = accounts.find((a) => a.id === data?.account_id);
  const usageLabel = data?.usage_account === 'all' ? 'all accounts' : shownAcc?.label;
  const estimated = usage?.metering?.source === 'hermes';
  const note = meteringNote(usage, multi);
  const accountOptions = [
    { id: 'active', label: 'In use' },
    ...accounts.map((a) => ({ id: a.id, label: shortLabel(a) })),
    { id: 'all', label: 'All' },
  ];

  return jsx('main', {
    className: 'ocu-page',
    children: jsxs('div', {
      className: 'ocu-shell',
      children: [
        jsxs('header', {
          style: {
            display: 'flex',
            flexWrap: 'wrap',
            alignItems: 'center',
            justifyContent: 'space-between',
            gap: '12px',
          },
          children: [
            jsxs('div', {
              style: { display: 'flex', flexDirection: 'column', gap: '4px' },
              children: [
                jsxs('div', {
                  style: { display: 'flex', alignItems: 'center', gap: '10px' },
                  children: [
                    jsx(icons.Cloud, { className: 'size-5' }),
                    jsx('h1', {
                      style: { margin: 0, fontSize: '20px', fontWeight: 600, letterSpacing: '-0.02em' },
                      children: 'Ollama Cloud Usage',
                    }),
                    bal?.plan
                      ? jsx(Badge, { variant: 'muted', children: `${fmtPlan(bal.plan)} Plan` })
                      : null,
                  ],
                }),
                jsx('div', {
                  style: { fontSize: '12px', color: 'var(--ui-text-secondary)' },
                  children: data?.configured
                    ? `Profile: ${profile} · ${multi ? `Account: ${shownAcc?.label} · Usage: ${usageLabel}` : `Key: ${data.key_source}`} · Updated ${fmtUpdatedAgo(data.usage_fetched_at || data.fetched_at)}${data.usage_skipped?.length ? ` · Skipped: ${data.usage_skipped.join(', ')}` : ''}`
                    : `Profile: ${profile}`,
                }),
              ],
            }),
            jsxs('div', {
              style: { display: 'flex', flexWrap: 'wrap', alignItems: 'center', gap: '10px' },
              children: [
                multi
                  ? jsx(SegmentedControl, {
                      options: accountOptions,
                      value: account,
                      onChange: setAccount,
                    })
                  : null,
                jsx(SegmentedControl, {
                  options: RANGE_OPTIONS,
                  value: range,
                  onChange: setRange,
                }),
                jsxs(Button, {
                  variant: 'outline',
                  size: 'sm',
                  disabled: refreshing || query.isFetching,
                  onClick: handleForceRefresh,
                  children: [
                    jsx(icons.RefreshCw, {
                      className: refreshing || query.isFetching ? 'size-3.5 animate-spin' : 'size-3.5',
                    }),
                    jsx('span', { children: 'Refresh' }),
                  ],
                }),
              ],
            }),
          ],
        }),

        query.isPending
          ? jsxs('div', {
              style: { display: 'flex', flexDirection: 'column', gap: '12px' },
              children: [
                jsx(Skeleton, { className: 'h-28 w-full' }),
                jsx(Skeleton, { className: 'h-48 w-full' }),
                jsx(Skeleton, { className: 'h-56 w-full' }),
              ],
            })
          : query.isError
            ? jsx(ErrorState, {
                title: 'Could not load Ollama Cloud usage',
                description: errorMessage(query.error),
                children: jsx(Button, {
                  variant: 'outline',
                  size: 'sm',
                  onClick: () => query.refetch(),
                  children: 'Retry',
                }),
              })
            : !data?.configured
              ? jsx(NotConfiguredCard, { message: data?.error?.message })
              : jsxs('div', {
                  style: { display: 'flex', flexDirection: 'column', gap: '18px' },
                  children: [
                    multi
                      ? jsxs('section', {
                          className: 'ocu-card',
                          style: { display: 'flex', flexDirection: 'column', gap: '8px' },
                          children: [
                            jsx('div', {
                              style: { fontSize: '13px', fontWeight: 600 },
                              children: `Accounts in rotation · ${data.accounts_usable}/${accounts.length} usable`,
                            }),
                            jsx(AccountsList, {
                              accounts,
                              selectedId: data.usage_account === 'all' ? null : data.account_id,
                              onSelect: setAccount,
                            }),
                          ],
                        })
                      : null,
                    // Quota progress card
                    jsxs('section', {
                      className: 'ocu-card',
                      style: { display: 'flex', flexDirection: 'column', gap: '12px' },
                      children: [
                        jsxs('div', {
                          style: {
                            display: 'flex',
                            flexWrap: 'wrap',
                            alignItems: 'baseline',
                            justifyContent: 'space-between',
                            gap: '8px',
                          },
                          children: [
                            jsxs('div', {
                              style: { display: 'flex', alignItems: 'baseline', gap: '8px' },
                              children: [
                                jsx('span', {
                                  className: 'ocu-num',
                                  style: { fontSize: '26px', fontWeight: 700, letterSpacing: '-0.02em' },
                                  children: isLegacy
                                    ? `${Number(inc?.remaining_pct || 0).toFixed(0)}% ${inc?.limit_name || 'weekly'} remaining`
                                    : fmtUsd(prepaid ? bal?.purchased?.balance_usd : inc?.remaining_usd),
                                }),
                                jsx('span', {
                                  style: { fontSize: '13px', color: 'var(--ui-text-secondary)' },
                                  children: isLegacy
                                    ? `${legacyLimitsText(inc)} remaining`
                                    : prepaid
                                      ? 'purchased credits remaining'
                                      : `remaining of ${fmtUsd(inc?.allowance_usd)} included allowance`,
                                }),
                              ],
                            }),
                            jsxs('div', {
                              style: {
                                display: 'flex',
                                alignItems: 'center',
                                gap: '12px',
                                fontSize: '12px',
                                color: 'var(--ui-text-secondary)',
                              },
                              children: [
                                jsxs('span', {
                                  style: { display: 'inline-flex', alignItems: 'center', gap: '5px' },
                                  children: [
                                    jsx(icons.Clock, { className: 'size-3.5' }),
                                    prepaid ? 'No reset' : `Resets in ${fmtResetCountdown(inc?.period_until)} (${fmtDateShort(inc?.period_until)})`,
                                  ],
                                }),
                              ],
                            }),
                          ],
                        }),
                        jsx('div', {
                          className: 'ocu-progress-track',
                          children: jsx('div', {
                            className: 'ocu-progress-fill',
                            style: {
                              width: `${Math.min(100, Math.max(0, usedPct))}%`,
                              background: fillColorForPct(usedPct),
                            },
                          }),
                        }),
                        jsxs('div', {
                          style: {
                            display: 'flex',
                            flexWrap: 'wrap',
                            justifyContent: 'space-between',
                            gap: '8px',
                            fontSize: '12px',
                            color: 'var(--ui-text-secondary)',
                          },
                          children: [
                            jsx('span', {
                              children: isLegacy
                                ? `${limitLabel(inc)} used: ${usedPct.toFixed(1)}%`
                                : `Used this cycle: ${fmtUsd(inc?.used_usd)} (${usedPct.toFixed(1)}%)`,
                            }),
                            jsx('span', {
                              children: `Purchased credits: ${fmtUsd(bal?.purchased?.balance_usd)}`,
                            }),
                          ],
                        }),
                      ],
                    }),

                    // Window KPI strip
                    jsxs('section', {
                      className: 'ocu-stat-grid',
                      children: [
                        jsx(StatCard, {
                          label: `${estimated ? 'Estimated spend' : 'Spend'} (${range})`,
                          value: fmtUsd(totals?.usage_usd),
                          sub: `${usage?.buckets?.length || 0} ${usage?.granularity === 'hour' ? 'hourly' : 'daily'} buckets`,
                          icon: icons.CreditCard,
                        }),
                        jsx(StatCard, {
                          label: `Requests (${range})`,
                          value: compactNumber(totals?.request_count || 0),
                          sub: `${usage?.models?.length || 0} active models`,
                          icon: icons.Activity,
                        }),
                        jsx(StatCard, {
                          label: 'Tokens Processed',
                          value: fmtCount(totals?.total_tokens),
                          sub: `${fmtCount(totals?.input_tokens)} in · ${fmtCount(totals?.output_tokens)} out`,
                          icon: icons.Cpu,
                        }),
                        jsx(StatCard, {
                          label: 'Prompt Cache Hit',
                          value: fmtPct(totals?.cache_hit_pct),
                          sub: `${fmtCount(totals?.cached_input_tokens)} cached input tokens`,
                          icon: icons.Zap,
                        }),
                      ],
                    }),

                    note
                      ? jsx('div', {
                          style: { fontSize: '12px', lineHeight: 1.5, color: 'var(--ui-text-secondary)' },
                          children: note,
                        })
                      : null,

                    // Spend timeseries chart
                    jsxs('section', {
                      className: 'ocu-card',
                      children: [
                        jsxs('div', {
                          style: {
                            display: 'flex',
                            alignItems: 'center',
                            justifyContent: 'space-between',
                            marginBottom: '6px',
                          },
                          children: [
                            jsx('h2', {
                              style: { margin: 0, fontSize: '14px', fontWeight: 600 },
                              children: `${estimated ? 'Estimated Spend' : 'Spend'} Over Time (${range})`,
                            }),
                            jsx('span', {
                              style: { fontSize: '11.5px', color: 'var(--ui-text-tertiary)' },
                              children: 'Hover a bar for exact spend & tokens',
                            }),
                          ],
                        }),
                        jsx(SpendChart, { buckets: usage?.buckets, granularity: usage?.granularity }),
                      ],
                    }),

                    // Per-model breakdown table
                    jsxs('section', {
                      className: 'ocu-card',
                      style: { overflowX: 'auto' },
                      children: [
                        jsxs('div', {
                          style: {
                            display: 'flex',
                            alignItems: 'center',
                            justifyContent: 'space-between',
                            marginBottom: '8px',
                          },
                          children: [
                            jsx('h2', {
                              style: { margin: 0, fontSize: '14px', fontWeight: 600 },
                              children: `Breakdown by Model (${range})`,
                            }),
                            jsx('span', {
                              style: { fontSize: '11.5px', color: 'var(--ui-text-tertiary)' },
                              children: 'Sorted by USD spend',
                            }),
                          ],
                        }),
                        jsx(ModelsTable, { models: usage?.models, remainder: usage?.remainder }),
                      ],
                    }),
                  ],
                }),
      ],
    }),
  });
}

function StatusbarChip({ ctx, cacheRoot }) {
  const connection = useValue(host.state.connectionId) || 'local';
  const profile = useValue(host.state.profile) || 'default';
  const [open, setOpen] = useState(false);
  const [refreshing, setRefreshing] = useState(false);

  const queryKey = [...cacheRoot, connection, profile, 'summary'];
  const query = useQuery({
    queryKey,
    retry: false,
    refetchInterval: SUMMARY_POLL_MS,
    queryFn: () => ctx.rest('/summary'),
  });

  async function handleRefresh() {
    setRefreshing(true);
    try {
      const fresh = await ctx.rest('/summary?force=true');
      queryClient.setQueryData(queryKey, fresh);
      queryClient.invalidateQueries({ queryKey: [...cacheRoot, connection, profile, 'overview'] });
    } catch {
      await query.refetch();
    } finally {
      setRefreshing(false);
    }
  }

  const data = query.data;
  const bal = data?.balance;
  const inc = bal?.included;
  const usedPct = Number(inc?.used_pct || 0);
  const isLegacy = inc?.kind === 'legacy';
  const prepaid = isPrepaid(bal);
  const accounts = data?.accounts || [];
  const multi = accounts.length > 1;
  const activeAcc = accounts.find((a) => a.id === data?.account_id);
  const other = otherLimit(inc);

  let chipText = 'Ollama …';
  let tone = 'muted';
  if (query.isError) {
    chipText = 'Ollama err';
    tone = 'bad';
  } else if (data && !data.configured) {
    chipText = 'Ollama unconfigured';
    tone = 'muted';
  } else if (inc) {
    const who = multi ? ` ${shortLabel(activeAcc)}` : '';
    chipText = isLegacy
      ? `Ollama${who} ${Math.round(Number(inc.remaining_pct || 0))}% left`
      : prepaid
        ? `Ollama${who} ${fmtUsd(bal.purchased?.balance_usd)} left`
        : `Ollama${who} ${Math.round(usedPct)}% · ${fmtUsd(inc.remaining_usd)} left`;
    if (multi) chipText += ` · ${data.accounts_usable}/${accounts.length}`;
    tone = toneForUsedPct(usedPct);
  }

  return jsxs(Popover, {
    open,
    onOpenChange: setOpen,
    children: [
      jsx(PopoverTrigger, {
        asChild: true,
        children: jsxs('button', {
          type: 'button',
          className: 'ocu-chip',
          title: inc
            ? isLegacy
              ? `Ollama Cloud${multi ? ` (${activeAcc?.label})` : ''} legacy plan: ${legacyLimitsText(inc)} remaining · Resets in ${fmtResetCountdown(inc.period_until)}`
              : prepaid
                ? `Ollama Cloud (${fmtPlan(bal?.plan)}): ${fmtUsd(bal.purchased?.balance_usd)} purchased credits left`
                : `Ollama Cloud (${fmtPlan(bal?.plan)}): ${fmtUsd(inc.used_usd)} / ${fmtUsd(inc.allowance_usd)} used · Resets in ${fmtResetCountdown(inc.period_until)}`
            : 'Ollama Cloud Usage',
          children: [
            jsx(StatusDot, { tone }),
            jsx('span', { children: chipText }),
            inc
              ? jsx('span', {
                  className: 'ocu-chip-bar',
                  children: jsx('span', {
                    className: 'ocu-chip-fill',
                    style: {
                      width: `${Math.min(100, Math.max(0, usedPct))}%`,
                      background: fillColorForPct(usedPct),
                    },
                  }),
                })
              : null,
          ],
        }),
      }),
      jsx(PopoverContent, {
        side: 'top',
        align: 'end',
        className: 'ocu-popover',
        children: query.isError
          ? jsxs('div', {
              style: { display: 'flex', flexDirection: 'column', gap: '8px' },
              children: [
                jsx('div', { style: { fontWeight: 600 }, children: 'Ollama Cloud error' }),
                jsx('div', {
                  style: { color: 'var(--ui-text-secondary)', fontSize: '11.5px' },
                  children: errorMessage(query.error),
                }),
                jsx(Button, {
                  size: 'sm',
                  variant: 'outline',
                  onClick: handleRefresh,
                  children: 'Retry',
                }),
              ],
            })
          : !data?.configured
            ? jsxs('div', {
                style: { display: 'flex', flexDirection: 'column', gap: '8px' },
                children: [
                  jsx('div', { style: { fontWeight: 600 }, children: 'Ollama Cloud not configured' }),
                  jsx('div', {
                    style: { color: 'var(--ui-text-secondary)', fontSize: '11.5px' },
                    children: data?.error?.message || 'Set OLLAMA_API_KEY with `hermes plugins config ollama-cloud-usage`.',
                  }),
                ],
              })
            : jsxs('div', {
                style: { display: 'flex', flexDirection: 'column', gap: '10px' },
                children: [
                  jsxs('div', {
                    style: { display: 'flex', alignItems: 'center', justifyContent: 'space-between' },
                    children: [
                      jsxs('div', {
                        style: { display: 'flex', alignItems: 'center', gap: '6px', fontWeight: 600 },
                        children: [
                          jsx(icons.Cloud, { className: 'size-3.5' }),
                          jsx('span', { children: multi ? `Ollama Cloud · ${activeAcc?.label}` : 'Ollama Cloud' }),
                        ],
                      }),
                      bal?.plan ? jsx(Badge, { variant: 'muted', children: fmtPlan(bal.plan) }) : null,
                    ],
                  }),
                  jsxs('div', {
                    style: { display: 'flex', flexDirection: 'column', gap: '10px' },
                    children: [
                      jsxs('div', {
                        style: { display: 'flex', flexDirection: 'column', gap: '3px' },
                        children: [
                          jsx('span', {
                            style: {
                              fontSize: '10px',
                              fontWeight: 600,
                              letterSpacing: '0.05em',
                              textTransform: 'uppercase',
                              color: 'var(--ui-text-tertiary)',
                            },
                            children: prepaid ? 'Purchased credits' : limitLabel(inc),
                          }),
                          jsx('span', {
                            className: 'ocu-num',
                            style: { fontSize: '22px', fontWeight: 700, lineHeight: 1.2 },
                            children: isLegacy
                              ? `${Number(inc?.remaining_pct || 0).toFixed(0)}% remaining`
                              : `${fmtUsd(prepaid ? bal?.purchased?.balance_usd : inc?.remaining_usd)} left`,
                          }),
                        ],
                      }),
                      (isLegacy ? other : !prepaid)
                        ? jsxs('div', {
                        style: {
                          display: 'flex',
                          alignItems: 'center',
                          justifyContent: 'space-between',
                          gap: '12px',
                          padding: '7px 9px',
                          borderRadius: '6px',
                          background: 'var(--ui-bg-tertiary)',
                          fontSize: '11.5px',
                        },
                        children: [
                          jsx('span', {
                            style: { color: 'var(--ui-text-secondary)' },
                            children: isLegacy ? `${other.name} limit` : 'Included usage',
                          }),
                          jsx('span', {
                            className: 'ocu-num',
                            style: { fontWeight: 600, whiteSpace: 'nowrap' },
                            children: isLegacy
                              ? `${Number(other.value.remaining_percent || 0).toFixed(0)}% remaining`
                              : `${fmtUsd(inc?.used_usd)} / ${fmtUsd(inc?.allowance_usd)}`,
                          }),
                        ],
                      })
                        : null,
                      prepaid ? null : jsx('div', {
                        className: 'ocu-progress-track',
                        children: jsx('div', {
                          className: 'ocu-progress-fill',
                          style: {
                            width: `${Math.min(100, Math.max(0, usedPct))}%`,
                            background: fillColorForPct(usedPct),
                          },
                        }),
                      }),
                      prepaid ? null : jsxs('div', {
                        style: {
                          display: 'flex',
                          justifyContent: 'space-between',
                          fontSize: '11px',
                          color: 'var(--ui-text-secondary)',
                        },
                        children: [
                          jsx('span', { children: `${usedPct.toFixed(1)}% used` }),
                          jsx('span', { children: `Resets in ${fmtResetCountdown(inc?.period_until)}` }),
                        ],
                      }),
                    ],
                  }),
                  multi
                    ? jsxs('div', {
                        style: { display: 'flex', flexDirection: 'column', gap: '6px' },
                        children: [
                          jsx('span', {
                            style: {
                              fontSize: '10px',
                              fontWeight: 600,
                              letterSpacing: '0.05em',
                              textTransform: 'uppercase',
                              color: 'var(--ui-text-tertiary)',
                            },
                            children: `Accounts in rotation · ${data.accounts_usable}/${accounts.length} usable`,
                          }),
                          jsx(AccountsList, { accounts }),
                        ],
                      })
                    : null,
                  !prepaid && bal?.purchased?.balance_usd > 0
                    ? jsxs('div', {
                        style: {
                          display: 'flex',
                          justifyContent: 'space-between',
                          fontSize: '11.5px',
                          color: 'var(--ui-text-secondary)',
                        },
                        children: [
                          jsx('span', { children: 'Purchased credits' }),
                          jsx('span', { className: 'ocu-num', children: fmtUsd(bal.purchased.balance_usd) }),
                        ],
                      })
                    : null,
                  jsx(Separator, {}),
                  jsxs('div', {
                    style: { display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: '6px' },
                    children: [
                      jsxs(Button, {
                        size: 'sm',
                        variant: 'ghost',
                        disabled: refreshing,
                        onClick: handleRefresh,
                        children: [
                          jsx(icons.RefreshCw, { className: refreshing ? 'size-3 animate-spin' : 'size-3' }),
                          jsx('span', { children: 'Refresh' }),
                        ],
                      }),
                      jsxs(Button, {
                        size: 'sm',
                        variant: 'secondary',
                        onClick: () => {
                          setOpen(false);
                          host.navigate(ROUTE_PATH);
                        },
                        children: [
                          jsx('span', { children: 'Full Usage' }),
                          jsx(icons.ArrowUpRight, { className: 'size-3' }),
                        ],
                      }),
                    ],
                  }),
                ],
              }),
      }),
    ],
  });
}

export default {
  id: ID,
  name: 'Ollama Cloud Usage',
  description: 'Displays live Ollama Cloud credit balance, reset countdown, spend chart, and per-model usage.',
  defaultEnabled: true,
  register(ctx) {
    const cacheRoot = [...QUERY_ROOT, ctx.source];
    const style = document.createElement('style');
    style.textContent = CSS;
    document.head.append(style);

    ctx.onDispose(() => {
      style.remove();
      void queryClient.cancelQueries({ queryKey: cacheRoot });
      queryClient.removeQueries({ queryKey: cacheRoot });
    });

    ctx.registerMany([
      {
        id: 'page',
        area: ROUTES_AREA,
        title: 'Ollama Cloud',
        data: { path: ROUTE_PATH },
        render: () => jsx(UsagePage, { ctx, cacheRoot }),
      },
      {
        id: 'nav',
        area: SIDEBAR_NAV_AREA,
        order: 60,
        data: { path: ROUTE_PATH, label: 'Ollama Cloud', codicon: 'cloud' },
      },
      {
        id: 'statusbar',
        area: STATUSBAR_AREAS.right,
        order: 25,
        toggleLabel: 'Ollama Cloud Usage',
        render: () => jsx(StatusbarChip, { ctx, cacheRoot }),
      },
      {
        id: 'palette-open',
        area: PALETTE_AREA,
        data: {
          id: `${ID}.open`,
          label: 'Open Ollama Cloud Usage',
          keywords: ['ollama', 'cloud', 'usage', 'quota', 'balance', 'billing', 'credits'],
          run: () => host.navigate(ROUTE_PATH),
        },
      },
      {
        id: 'palette-refresh',
        area: PALETTE_AREA,
        data: {
          id: `${ID}.refresh`,
          label: 'Refresh Ollama Cloud Usage',
          keywords: ['ollama', 'cloud', 'usage', 'refresh', 'balance'],
          run: () => {
            void queryClient.invalidateQueries({ queryKey: cacheRoot });
          },
        },
      },
    ]);
  },
};
