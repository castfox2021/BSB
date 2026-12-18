'use client';
import { useEffect, useState } from 'react';
import Link from 'next/link';
import AdminShell from './admin-shell';
import {
  BuyControlPanel,
  DetailDrawer,
  EmptyState,
  formatUnitPrice,
  MetricCard,
  PositionRow,
  PositionTable,
  RiskBanner,
  SectionHeader,
  StatusBadge,
} from './components/admin-ui';
import { formatKrw, krPnlColor, krPnlPrefix, TOKENS } from './design-tokens';
import { useAdminStatus } from './runtime-status';
import { api, kst, openBithumb } from '../trading-types';
import { quantityText } from '../quiet-types';

type RealAccount = { currency: string; balance: string; locked: string; average_price?: string };
type TickerItem = { symbol: string; coin_name?: string; price: string | null };
type WatchItem = { symbol: string; coin_name: string; drops: string[]; base_bars: number };
type LiveTrade = {
  id: string;
  market: string;
  allocated_quantity?: string;
  allocated_cost?: string;
  allocated_proceeds?: string;
  realized_pnl?: string;
  closed_at?: string;
};
type AuditRow = { id: number; type: string; details?: { symbol?: string; entry_mode?: string; order_krw?: string }; created_at: string };
type TrendInfo = {
  trend: 'UP' | 'DOWN' | 'FLAT';
  label: string;
  advice: string;
  ma5: string | null;
  ma20: string | null;
  breakeven_price?: string | null;
  target1_price?: string | null;
  target2_price?: string | null;
  stop_price?: string | null;
  sell_label?: string;
  sell_advice?: string;
};

function entryModeMeta(mode?: string): { label: string; tone: 'buy' | 'ok' | 'warn' | 'neutral' } {
  if (mode === 'ma_golden_cross') return { label: '이평선 골든크로스', tone: 'buy' };
  if (mode === 'candle_bounce') return { label: '양봉 반전 매수', tone: 'ok' };
  if (mode === 'immediate' || mode === 'split_drop') return { label: '급락 즉시 매수', tone: 'warn' };
  if (mode === 'strategy') return { label: '일반 전략 매수', tone: 'neutral' };
  return { label: '수동/기존 보유', tone: 'neutral' };
}

function fallbackSellLabel(avg: number, pnlPct: number | null, trend?: string): string {
  if (!(avg > 0) || pnlPct == null) return '—';
  if (pnlPct <= -5) return '손절 필요 (-5% 이탈)';
  if (pnlPct >= 5) {
    return trend === 'UP'
      ? `상승 중 · 10% 매도 추천 (${formatUnitPrice(avg * 1.1)})`
      : '5% 익절 매도 추천';
  }
  if (pnlPct >= 2) {
    return trend === 'UP'
      ? `상승 중 · 5% 목표 (${formatUnitPrice(avg * 1.05)})`
      : '익절권 · 분할 매도 추천';
  }
  if (pnlPct >= 0) return `보유 · +5% 목표 (${formatUnitPrice(avg * 1.05)})`;
  return `관망 · 본전 ${formatUnitPrice(avg * 1.005)}`;
}

export default function AdminHomePage() {
  const { status, refreshStatus } = useAdminStatus();
  const [accounts, setAccounts] = useState<RealAccount[]>([]);
  const [prices, setPrices] = useState<Record<string, number>>({});
  const [names, setNames] = useState<Record<string, string>>({});
  const [watching, setWatching] = useState<WatchItem[]>([]);
  const [liveTrades, setLiveTrades] = useState<LiveTrade[]>([]);
  const [entryModeBySymbol, setEntryModeBySymbol] = useState<Record<string, string>>({});
  const [trendBySymbol, setTrendBySymbol] = useState<Record<string, TrendInfo>>({});
  const [todayLiveRealized, setTodayLiveRealized] = useState<number>(0);
  const [fetchError, setFetchError] = useState('');
  const [selectedRow, setSelectedRow] = useState<{ row: PositionRow; raw?: RealAccount } | null>(null);

  useEffect(() => {
    let active = true;
    const load = async () => {
      try {
        const [acc, ticks, strat, liveToday, liveAll, aud, trendRes] = await Promise.all([
          api<{ items?: RealAccount[] }>('private/accounts').catch(() => ({ items: [] })),
          api<{ items?: TickerItem[] }>('public/market/tickers?limit=500').catch(() => ({ items: [] })),
          api<{ watching_items?: WatchItem[] }>('public/strategies/overview').catch(() => ({ watching_items: [] })),
          api<{ summary?: { realized_pnl_krw?: string } }>('analytics/query?mode=LIVE&period=today').catch(() => ({
            summary: undefined,
          })),
          api<{ trades?: LiveTrade[] }>('analytics/query?mode=LIVE&period=all').catch(() => ({ trades: [] })),
          api<{ items?: AuditRow[] }>('admin/audit-logs?limit=50').catch(() => ({ items: [] })),
          api<{ items?: Record<string, TrendInfo> }>('admin/holdings/trend').catch(() => ({ items: {} })),
        ]);
        if (!active) return;
        setAccounts(acc.items ?? []);
        const pmap: Record<string, number> = {};
        const nmap: Record<string, string> = {};
        for (const t of ticks.items ?? []) {
          if (t.price) pmap[t.symbol] = Number(t.price);
          if (t.coin_name) nmap[t.symbol] = t.coin_name;
        }
        setPrices(pmap);
        setNames(nmap);
        setWatching(strat.watching_items ?? []);
        setTodayLiveRealized(Number(liveToday?.summary?.realized_pnl_krw ?? 0));
        setLiveTrades((liveAll.trades ?? []).slice(-5).reverse());
        const emap: Record<string, string> = {};
        for (const a of aud.items ?? []) {
          if (a.type === 'auto_buy_submitted' && a.details?.symbol && !emap[a.details.symbol]) {
            emap[a.details.symbol] = String(a.details.entry_mode || 'immediate');
          }
        }
        setEntryModeBySymbol(emap);
        setTrendBySymbol(trendRes.items ?? {});
        setFetchError('');
      } catch {
        if (active) setFetchError('운영 데이터를 불러올 수 없습니다.');
      }
    };
    load();
    const timer = setInterval(load, 4000);
    return () => {
      active = false;
      clearInterval(timer);
    };
  }, []);

  const krwAvail = Number(accounts.find((a) => a.currency === 'KRW')?.balance ?? '0');
  const realHeldRows: PositionRow[] = accounts
    .filter((a) => a.currency !== 'KRW' && Number(a.balance) + Number(a.locked) > 0)
    .map((a) => {
      const sym = `KRW-${a.currency}`;
      const qty = Number(a.balance) + Number(a.locked);
      const avg = Number(a.average_price || 0);
      const cur = prices[sym] ?? 0;
      const pnlKrw = avg > 0 && cur > 0 ? (cur - avg) * qty : null;
      const pnlPct = avg > 0 && cur > 0 ? (cur / avg - 1) * 100 : null;
      const meta = entryModeMeta(entryModeBySymbol[sym]);
      const tr = trendBySymbol[sym];
      const trendTone = tr?.trend === 'UP' ? 'profit' : tr?.trend === 'DOWN' ? 'loss' : 'neutral';
      return {
        id: `live-${a.currency}`,
        name: names[sym] || a.currency,
        symbol: sym,
        avgPrice: avg,
        currentPrice: cur,
        costKrw: avg > 0 && qty > 0 ? avg * qty : null,
        evalKrw: cur > 0 && qty > 0 ? cur * qty : null,
        pnlPct,
        pnlKrw,
        protection: meta.label,
        protectionTone: meta.tone,
        trendLabel: tr?.label ?? '추세 확인 중',
        trendTone,
        sellLabel: tr?.sell_label || fallbackSellLabel(avg, pnlPct, tr?.trend),
      };
    });

  const realUnrealized = realHeldRows.reduce((sum, r) => sum + (r.pnlKrw ?? 0), 0);
  const hasRealUnrealized = realHeldRows.some((r) => r.pnlKrw != null);

  return (
    <AdminShell>
      <div className="space-y-6">
        {fetchError && <RiskBanner tone="danger" title="데이터 연결 오류" message={fetchError} />}

        <BuyControlPanel
          controlState={status.controlState}
          marketConnected={status.marketConnected}
          privateConnected={status.privateConnected}
          onChanged={refreshStatus}
        />

        {/* 1행: 핵심 4칸 */}
        <section aria-label="핵심 계좌 요약" className="grid grid-cols-2 gap-4 lg:grid-cols-4">
          <MetricCard
            label="주문 가능 원화"
            value={formatKrw(krwAvail)}
            subtext={
              status.privateConnected || accounts.length > 0
                ? '빗썸 실전 계좌'
                : status.phase === 'loading'
                  ? '확인 중...'
                  : 'API 미연결'
            }
          />
          <MetricCard
            label="보유 종목 미실현손익"
            value={hasRealUnrealized ? `${krPnlPrefix(realUnrealized)}${formatKrw(realUnrealized, true)}` : '—'}
            tone={!hasRealUnrealized ? 'neutral' : realUnrealized > 0 ? 'profit' : realUnrealized < 0 ? 'loss' : 'neutral'}
            subtext={`실전 보유 ${realHeldRows.length}종목`}
          />
          <MetricCard
            label="오늘 실전 실현손익"
            value={`${krPnlPrefix(todayLiveRealized)}${formatKrw(todayLiveRealized, true)}`}
            tone={todayLiveRealized > 0 ? 'profit' : todayLiveRealized < 0 ? 'loss' : 'neutral'}
            subtext="당일 청산 기준"
          />
          <MetricCard
            label="급락 반등 1회 매수"
            value={formatKrw(status.policy?.max_entry_krw)}
            subtext={status.reversionBuyAllowed ? '포착 시 자동 진입 허용' : '매수 차단 중'}
          />
        </section>

        {/* 2행: 실제 매수한 보유 종목 */}
        <section aria-label="실전 보유 종목" className={`${TOKENS.card} space-y-4 p-5`}>
          <SectionHeader
            title={`내가 매수한 실전 보유 종목 (${realHeldRows.length}종목)`}
            subtitle="종목을 클릭하면 보유 수량과 빗썸 매도/추가매수 바로가기를 열 수 있습니다."
            actions={
              <Link
                href="/admin/settings"
                className="rounded-lg border border-[#1E2536] bg-[#0E1119] px-3 py-1.5 text-xs text-zinc-200 hover:border-zinc-500"
              >
                매수 금액 설정
              </Link>
            }
          />
          <PositionTable
            rows={realHeldRows}
            emptyMessage="현재 보유 중인 실전 코인이 없습니다."
            onSelect={(row) =>
              setSelectedRow({
                row,
                raw: accounts.find((a) => `KRW-${a.currency}` === row.symbol),
              })
            }
          />
        </section>

        {/* 3행: 급락 반등 관찰 종목 & 최근 실전 청산 5건 */}
        <section className="grid gap-4 lg:grid-cols-2">
          <div className={`${TOKENS.card} space-y-3 p-5`}>
            <SectionHeader
              title={`급락 반등 포착 · 관찰 (${watching.length}종목)`}
              subtitle="조건 도달 시 설정된 1회 금액으로 자동 매수됩니다."
              actions={
                <StatusBadge
                  tone={status.reversionBuyAllowed ? 'buy' : 'danger'}
                  label={status.reversionBuyAllowed ? '매수 허용' : '차단'}
                />
              }
            />
            {watching.length === 0 ? (
              <EmptyState message="현재 급락 반등 조건에 포착된 종목이 없습니다." />
            ) : (
              <div className="space-y-2 text-xs">
                {watching.slice(0, 8).map((w) => (
                  <div
                    key={w.symbol}
                    className={`${TOKENS.subCard} flex items-center justify-between gap-2 px-3.5 py-2.5`}
                  >
                    <div>
                      <span className="font-semibold text-zinc-100">{w.coin_name}</span>
                      <span className="ml-1.5 font-mono text-[11px] text-zinc-500">
                        ({w.symbol.replace('KRW-', '')})
                      </span>
                    </div>
                    <div className="font-mono text-[11px] text-sky-400">
                      {w.drops.map((d) => `${(Number(d) * 100).toFixed(1)}%`).join(' / ')} · 횡보 {w.base_bars}분
                    </div>
                  </div>
                ))}
              </div>
            )}
          </div>

          <div className={`${TOKENS.card} space-y-3 p-5`}>
            <SectionHeader
              title="최근 실전 체결 · 청산 5건"
              actions={
                <Link href="/admin/trading" className="text-xs text-zinc-400 hover:text-zinc-200">
                  체결·손익 전체 보기 →
                </Link>
              }
            />
            {liveTrades.length === 0 ? (
              <EmptyState message="최근 실전 청산 내역이 없습니다." />
            ) : (
              <div className="overflow-x-auto rounded-lg border border-[#1E2536] bg-[#0E1119]">
                <table className="w-full text-left font-mono text-xs">
                  <thead className="border-b border-[#1E2536] text-[11px] text-zinc-400">
                    <tr>
                      <th className="px-3 py-2">종목</th>
                      <th className="px-3 py-2 text-right">매수액</th>
                      <th className="px-3 py-2 text-right">실현손익</th>
                      <th className="px-3 py-2 text-right">시각</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-[#1E2536]/60">
                    {liveTrades.map((t) => {
                      const pnl = Number(t.realized_pnl ?? 0);
                      return (
                        <tr key={t.id}>
                          <td className="px-3 py-2 text-zinc-200">{t.market.replace('KRW-', '')}</td>
                          <td className="px-3 py-2 text-right tabular-nums text-zinc-300">
                            {t.allocated_cost ? formatKrw(t.allocated_cost) : '—'}
                          </td>
                          <td className={`px-3 py-2 text-right font-semibold tabular-nums ${krPnlColor(pnl)}`}>
                            {t.realized_pnl != null ? `${krPnlPrefix(pnl)}${formatKrw(pnl, true)}` : '—'}
                          </td>
                          <td className="px-3 py-2 text-right tabular-nums text-zinc-500">
                            {t.closed_at ? kst(t.closed_at) : '—'}
                          </td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>
            )}
          </div>
        </section>
      </div>

      {/* 실전 보유 종목 상세 드로어 */}
      <DetailDrawer
        open={Boolean(selectedRow)}
        title={selectedRow ? `${selectedRow.row.name} (${selectedRow.row.symbol})` : ''}
        subtitle="실전 보유 자산 상세"
        onClose={() => setSelectedRow(null)}
      >
        {selectedRow && (
          <div className="space-y-4">
            <div className={`${TOKENS.subCard} space-y-2 p-4 font-mono`}>
              <div className="flex justify-between">
                <span className="text-zinc-400">보유 수량</span>
                <span>
                  {selectedRow.raw
                    ? quantityText(Number(selectedRow.raw.balance) + Number(selectedRow.raw.locked))
                    : '—'}
                </span>
              </div>
              <div className="flex justify-between">
                <span className="text-zinc-400">평균 매수가</span>
                <span>{selectedRow.row.avgPrice > 0 ? formatKrw(selectedRow.row.avgPrice) : '—'}</span>
              </div>
              <div className="flex justify-between">
                <span className="text-zinc-400">현재가</span>
                <span>{selectedRow.row.currentPrice > 0 ? formatKrw(selectedRow.row.currentPrice) : '—'}</span>
              </div>
              <div className="flex justify-between">
                <span className="text-zinc-400">평가손익</span>
                <span className={krPnlColor(selectedRow.row.pnlKrw)}>
                  {selectedRow.row.pnlKrw != null ? formatKrw(selectedRow.row.pnlKrw, true) : '—'}
                </span>
              </div>
              {trendBySymbol[selectedRow.row.symbol] && (
                <div className="space-y-3 border-t border-[#1E2536] pt-3 font-sans">
                  <div>
                    <p className="text-[11px] text-zinc-400">추세 · 추가 매수 판단</p>
                    <p className="mt-1 font-semibold text-zinc-100">{trendBySymbol[selectedRow.row.symbol].label}</p>
                    <p className="mt-0.5 text-zinc-400">{trendBySymbol[selectedRow.row.symbol].advice}</p>
                  </div>
                  {trendBySymbol[selectedRow.row.symbol].breakeven_price && (
                    <div className="rounded-lg border border-[#1E2536] bg-[#121620] p-3">
                      <p className="text-[11px] font-semibold text-zinc-200">매도 목표가 가이드</p>
                      <div className="mt-2 space-y-1 font-mono text-[11px]">
                        <div className="flex justify-between">
                          <span className="text-zinc-400">본전가 (+0.5% 수수료)</span>
                          <span>{formatUnitPrice(Number(trendBySymbol[selectedRow.row.symbol].breakeven_price || 0))}</span>
                        </div>
                        <div className="flex justify-between">
                          <span className="text-zinc-400">1차 목표가 (+5.0%)</span>
                          <span className="text-rose-400">{formatUnitPrice(Number(trendBySymbol[selectedRow.row.symbol].target1_price || 0))}</span>
                        </div>
                        <div className="flex justify-between">
                          <span className="text-zinc-400">2차 목표가 (+10.0%)</span>
                          <span className="text-rose-400">{formatUnitPrice(Number(trendBySymbol[selectedRow.row.symbol].target2_price || 0))}</span>
                        </div>
                        <div className="flex justify-between">
                          <span className="text-zinc-400">손절 기준 (-5.0%)</span>
                          <span className="text-sky-400">{formatUnitPrice(Number(trendBySymbol[selectedRow.row.symbol].stop_price || 0))}</span>
                        </div>
                      </div>
                      <p className="mt-2 font-sans text-[11px] text-zinc-300">
                        {trendBySymbol[selectedRow.row.symbol].sell_advice}
                      </p>
                    </div>
                  )}
                </div>
              )}
            </div>
            <div className="flex justify-end">
              <button
                type="button"
                onClick={() => openBithumb(selectedRow.row.symbol)}
                className="rounded-lg border border-rose-500/40 bg-rose-500/15 px-3.5 py-2 font-semibold text-rose-300 hover:bg-rose-500/25"
              >
                빗썸에서 매도 / 추가매수
              </button>
            </div>
          </div>
        )}
      </DetailDrawer>
    </AdminShell>
  );
}
