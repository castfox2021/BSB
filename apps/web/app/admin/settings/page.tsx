'use client';
import { FormEvent, useEffect, useState } from 'react';
import AdminShell from '../admin-shell';
import {
  BuyControlPanel,
  ConfirmActionDialog,
  RiskBanner,
  SectionHeader,
  StatusBadge,
} from '../components/admin-ui';
import { formatKrw, TOKENS } from '../design-tokens';
import { useAdminStatus } from '../runtime-status';
import QuietSettings from '../../quiet-settings';
import { api } from '../../trading-types';
import { Board } from '../../quiet-types';

export default function AdminSettingsPage() {
  const { status, refreshStatus } = useAdminStatus();
  const [board, setBoard] = useState<Board | null>(null);
  const [rev, setRev] = useState(0);
  const [actionMsg, setActionMsg] = useState('');
  const [actionErr, setActionErr] = useState('');
  const [busy, setBusy] = useState(false);

  // Simple 1-click entry budget & entry mode state
  const [entryBudgetInput, setEntryBudgetInput] = useState('6000');
  const [buyEntryMode, setBuyEntryMode] = useState<'immediate' | 'candle_bounce' | 'ma_golden_cross'>('immediate');
  const [excludedSymbols, setExcludedSymbols] = useState<string[]>([]);
  const [excludeInput, setExcludeInput] = useState('');
  const [coinNames, setCoinNames] = useState<Record<string, string>>({});

  // Collapsible detailed panels (collapsed by default for simplicity)
  const [showDetailedPolicy, setShowDetailedPolicy] = useState(false);
  const [showSecurityAndSystem, setShowSecurityAndSystem] = useState(false);

  // Dialog states
  const [confirmAutoBuyOpen, setConfirmAutoBuyOpen] = useState(false);
  const [confirmSafetyResetOpen, setConfirmSafetyResetOpen] = useState(false);

  // Security & MFA states
  const [mfaEnabled, setMfaEnabled] = useState(false);
  const [mfaSecret, setMfaSecret] = useState('');
  const [mfaCode, setMfaCode] = useState('');
  const [disableCode, setDisableCode] = useState('');
  const [mfaMsg, setMfaMsg] = useState('');
  const [isHttps, setIsHttps] = useState(true);
  const [adminSessions, setAdminSessions] = useState<{ username: string; ip: string; created_at: string; is_current: boolean }[]>([]);

  // System states
  const [pgStatus, setPgStatus] = useState<{
    configured: boolean;
    connected: boolean;
    parity_ok: boolean;
  } | null>(null);
  const [pgMsg, setPgMsg] = useState('');
  const [pgBusy, setPgBusy] = useState(false);

  useEffect(() => {
    if (status.policy?.max_entry_krw) {
      setEntryBudgetInput(String(status.policy.max_entry_krw));
    }
  }, [status.policy?.max_entry_krw]);

  useEffect(() => {
    setIsHttps(typeof window !== 'undefined' ? window.location.protocol === 'https:' : true);
    api<{ buy_entry_mode?: string; excluded_symbols?: string[] }>('reversion/config')
      .then((c) => {
        if (c?.buy_entry_mode === 'candle_bounce' || c?.buy_entry_mode === 'ma_golden_cross' || c?.buy_entry_mode === 'immediate') {
          setBuyEntryMode(c.buy_entry_mode);
        }
        if (Array.isArray(c?.excluded_symbols)) {
          setExcludedSymbols(c.excluded_symbols);
        }
      })
      .catch(() => {});
    api<{ items?: { symbol: string; coin_name?: string }[] }>('public/market/tickers?limit=500')
      .then((t) => {
        const map: Record<string, string> = {};
        for (const item of t.items ?? []) {
          if (item.coin_name) map[item.symbol] = item.coin_name;
        }
        setCoinNames(map);
      })
      .catch(() => {});
    if (showDetailedPolicy) {
      api<Board>('board?buy_page=1&sell_page=1').then(setBoard).catch(() => {});
    }
  }, [rev, showDetailedPolicy]);

  useEffect(() => {
    if (!showSecurityAndSystem) return;
    fetch('/api/manual/auth/session')
      .then((r) => r.json())
      .then((s) => setMfaEnabled(Boolean(s.mfa_enabled)))
      .catch(() => {});
    api<{ items?: typeof adminSessions }>('admin/sessions')
      .then((d) => setAdminSessions(d.items ?? []))
      .catch(() => {});
    api<NonNullable<typeof pgStatus>>('admin/pg-migration/status').then(setPgStatus).catch(() => {});
  }, [showSecurityAndSystem, rev]);

  async function saveExcludedSymbols(nextList: string[], successMsg: string) {
    setBusy(true);
    setActionMsg('');
    setActionErr('');
    try {
      const res = await fetch('/api/manual/reversion/config', {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify({ excluded_symbols: nextList }),
      });
      const d = await res.json().catch(() => ({}));
      if (!res.ok) {
        setActionErr(d.detail || d.error || '매수 금지 종목 저장 실패');
        return;
      }
      setExcludedSymbols(Array.isArray(d.excluded_symbols) ? d.excluded_symbols : nextList);
      setActionMsg(successMsg);
      setRev((v) => v + 1);
    } finally {
      setBusy(false);
    }
  }

  function resolveSymbolInput(raw: string): string[] {
    const koreanToSym: Record<string, string> = {};
    for (const [sym, cname] of Object.entries(coinNames)) {
      if (cname) koreanToSym[cname.trim().toLowerCase()] = sym;
    }
    const out: string[] = [];
    for (const part of raw.split(',')) {
      const token = part.trim();
      if (!token) continue;
      const byKorean = koreanToSym[token.toLowerCase()];
      const sym = byKorean ?? (token.toUpperCase().startsWith('KRW-') ? token.toUpperCase() : `KRW-${token.toUpperCase()}`);
      if (!out.includes(sym)) out.push(sym);
    }
    return out;
  }

  async function addExcludedFromInput(e: FormEvent) {
    e.preventDefault();
    const toAdd = resolveSymbolInput(excludeInput);
    if (toAdd.length === 0) return;
    const merged = [...excludedSymbols];
    for (const s of toAdd) {
      if (!merged.includes(s)) merged.push(s);
    }
    setExcludeInput('');
    await saveExcludedSymbols(merged, `매수 금지 종목에 ${toAdd.map((s) => coinNames[s] ? `${coinNames[s]}(${s.replace('KRW-', '')})` : s.replace('KRW-', '')).join(', ')}을(를) 추가했습니다.`);
  }

  async function removeExcludedSymbol(sym: string) {
    const nextList = excludedSymbols.filter((s) => s !== sym);
    await saveExcludedSymbols(nextList, `${coinNames[sym] ? `${coinNames[sym]}(${sym.replace('KRW-', '')})` : sym.replace('KRW-', '')} 매수 금지를 해제했습니다.`);
  }

  async function saveBuyEntryMode(mode: 'immediate' | 'candle_bounce' | 'ma_golden_cross') {
    setBusy(true);
    setActionMsg('');
    setActionErr('');
    try {
      const res = await fetch('/api/manual/reversion/config', {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify({ buy_entry_mode: mode }),
      });
      if (!res.ok) {
        const d = await res.json().catch(() => ({}));
        setActionErr(d.detail || d.error || '매수 방식 저장 실패');
        return;
      }
      setBuyEntryMode(mode);
      const label =
        mode === 'ma_golden_cross'
          ? '이평선 골든크로스 확인 후 자동매수'
          : mode === 'candle_bounce'
            ? '1분봉 양봉 반전 확인 후 자동매수'
            : '포착 즉시 자동매수';
      setActionMsg(`급락 반등 매수 방식을 "${label}"(으)로 저장했습니다.`);
      setRev((v) => v + 1);
    } finally {
      setBusy(false);
    }
  }

  async function saveEntryBudget(e: FormEvent) {
    e.preventDefault();
    setBusy(true);
    setActionMsg('');
    setActionErr('');
    try {
      const clean = String(Math.max(5000, Math.round(Number(entryBudgetInput || '6000'))));
      const res = await fetch('/api/manual/settings', {
        method: 'PATCH',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify({ max_entry_krw: clean }),
      });
      const d = await res.json().catch(() => ({}));
      if (!res.ok) {
        setActionErr(d.detail || d.error || '매수 금액 저장 실패');
        return;
      }
      setActionMsg(`1회 매수 금액을 ${Number(clean).toLocaleString('ko-KR')}원으로 저장했습니다.`);
      setRev((v) => v + 1);
      await refreshStatus();
    } finally {
      setBusy(false);
    }
  }

  async function toggleAutoBuy(enable: boolean) {
    setBusy(true);
    setActionMsg('');
    setActionErr('');
    try {
      const res = await fetch('/api/manual/settings', {
        method: 'PATCH',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify({ auto_buy_only: enable }),
      });
      if (res.ok) {
        setActionMsg(enable ? '일반 전략 자동매수를 켰습니다.' : '일반 전략 자동매수를 껐습니다.');
        setRev((v) => v + 1);
        await refreshStatus();
      }
    } finally {
      setBusy(false);
      setConfirmAutoBuyOpen(false);
    }
  }

  async function runSafetyReset() {
    setBusy(true);
    setActionMsg('');
    try {
      const res = await fetch('/api/manual/admin/safety-reset', {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: '{}',
      });
      if (res.ok) {
        setEntryBudgetInput('6000');
        setActionMsg('안전 초기화 완료: 1회 매수 6,000원 · 운용 150,000원 · 일손실 3,000원 복원');
        setRev((v) => v + 1);
        await refreshStatus();
      }
    } finally {
      setBusy(false);
      setConfirmSafetyResetOpen(false);
    }
  }

  async function setupMfa() {
    const res = await fetch('/api/manual/auth/mfa/setup', { method: 'POST', headers: { 'content-type': 'application/json' }, body: '{}' });
    const d = await res.json().catch(() => ({}));
    if (d.secret) setMfaSecret(d.secret);
  }

  async function enableMfa() {
    const res = await fetch('/api/manual/auth/mfa/enable', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ code: mfaCode }),
    });
    if (res.ok) {
      setMfaSecret('');
      setMfaCode('');
      setMfaEnabled(true);
      setMfaMsg('TOTP 2단계 인증이 활성화되었습니다.');
    } else {
      setMfaMsg('인증 코드가 올바르지 않습니다.');
    }
  }

  async function disableMfa() {
    const res = await fetch('/api/manual/auth/mfa/disable', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ code: disableCode }),
    });
    if (res.ok) {
      setDisableCode('');
      setMfaEnabled(false);
      setMfaMsg('TOTP 2단계 인증이 비활성화되었습니다.');
    } else {
      setMfaMsg('유효하지 않은 TOTP 코드입니다.');
    }
  }

  async function applyPgMigration() {
    if (!window.confirm('현재 SQLite 데이터를 PostgreSQL에 이관할까요?')) return;
    setPgBusy(true);
    setPgMsg('');
    try {
      const res = await fetch('/api/manual/admin/pg-migration/apply', { method: 'POST', headers: { 'content-type': 'application/json' }, body: '{}' });
      const d = await res.json().catch(() => ({}));
      if (!res.ok) {
        setPgMsg(`이관 실패: ${d.detail || d.error || res.status}`);
        return;
      }
      if (d.status) setPgStatus(d.status);
      setPgMsg(`이관 완료 (정합성: ${d.status?.parity_ok ? '일치' : '확인 필요'})`);
    } finally {
      setPgBusy(false);
    }
  }

  return (
    <AdminShell>
      <div className="space-y-6">
        {actionMsg && <RiskBanner tone="ok" title="설정 반영" message={actionMsg} />}
        {actionErr && <RiskBanner tone="danger" title="설정 오류" message={actionErr} />}

        {/* 1. 핵심: 급락 반등 매수 금액 & 안전 제어 */}
        <section aria-label="매수 금액 및 안전 제어" className={`${TOKENS.card} space-y-5 p-6 text-xs`}>
          <SectionHeader
            title="급락 반등 매수 금액 · 안전 제어"
            subtitle="급락 반등 포착 시 1회 매수할 금액과 긴급 정지/초기화를 바로 제어합니다."
            actions={
              <StatusBadge
                tone={status.reversionBuyAllowed ? 'buy' : 'danger'}
                label={status.reversionBuyAllowed ? '급락 반등 매수 허용' : '급락 반등 매수 차단'}
              />
            }
          />

          <form onSubmit={saveEntryBudget} className={`${TOKENS.subCard} flex flex-wrap items-end gap-3 p-4`}>
            <label className="block">
              <span className="text-[11px] text-zinc-400">1회 매수 금액 (최소 5,000원)</span>
              <input
                type="number"
                min={5000}
                step={1000}
                value={entryBudgetInput}
                onChange={(e) => setEntryBudgetInput(e.target.value)}
                className="mt-1.5 block w-40 rounded-lg border border-[#1E2536] bg-[#121620] px-3 py-2 font-mono text-sm font-semibold text-zinc-100"
              />
            </label>
            <div className="flex flex-wrap gap-1.5">
              {['6000', '10000', '30000', '50000'].map((amt) => (
                <button
                  key={amt}
                  type="button"
                  onClick={() => setEntryBudgetInput(amt)}
                  className={`rounded-lg border px-2.5 py-2 font-mono ${
                    entryBudgetInput === amt
                      ? 'border-zinc-300 bg-zinc-100 font-semibold text-zinc-950'
                      : 'border-[#1E2536] bg-[#121620] text-zinc-300 hover:border-zinc-500'
                  }`}
                >
                  {Number(amt).toLocaleString('ko-KR')}원
                </button>
              ))}
            </div>
            <button
              type="submit"
              disabled={busy}
              className="rounded-lg border border-emerald-500/40 bg-emerald-500/15 px-4 py-2 font-semibold text-emerald-300 hover:bg-emerald-500/25 disabled:opacity-40 sm:ml-auto"
            >
              매수 금액 저장
            </button>
          </form>

          <div className={`${TOKENS.subCard} space-y-2 p-4`}>
            <p className="text-[11px] font-medium text-zinc-300">급락 반등 자동매수 진입 방식</p>
            <div className="flex flex-wrap gap-2">
              {([
                ['immediate', '포착 즉시 매수'],
                ['candle_bounce', '1분봉 양봉 확인 후 매수'],
                ['ma_golden_cross', '이평선 골든크로스(5>20 + 양봉) 확인 후 매수'],
              ] as const).map(([m, label]) => (
                <button
                  key={m}
                  type="button"
                  disabled={busy}
                  onClick={() => saveBuyEntryMode(m)}
                  className={`rounded-lg border px-3 py-2 text-xs font-medium ${
                    buyEntryMode === m
                      ? 'border-emerald-500/50 bg-emerald-500/15 text-emerald-300'
                      : 'border-[#1E2536] bg-[#121620] text-zinc-300 hover:border-zinc-500'
                  }`}
                >
                  {label}
                </button>
              ))}
            </div>
          </div>

          <BuyControlPanel
            controlState={status.controlState}
            marketConnected={status.marketConnected}
            privateConnected={status.privateConnected}
            onChanged={refreshStatus}
          />

          <div className={`${TOKENS.subCard} space-y-3 p-4`}>
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div>
                <p className="text-xs font-semibold text-zinc-200">매수 금지 종목 (자동매수 제외)</p>
                <p className="text-[11px] text-zinc-400">입력한 종목은 급락 반등·골든크로스·일반 자동매수에서 모두 제외됩니다.</p>
              </div>
              <span className="font-mono text-[11px] text-zinc-400">현재 {excludedSymbols.length}종목</span>
            </div>
            <form onSubmit={addExcludedFromInput} className="flex flex-wrap gap-2">
              <input
                type="text"
                value={excludeInput}
                onChange={(e) => setExcludeInput(e.target.value)}
                placeholder="종목명 또는 심볼 입력 (예: 시바이누, SHIB)"
                className="min-w-[220px] flex-1 rounded-lg border border-[#1E2536] bg-[#0B0E14] px-3 py-2 text-xs text-zinc-100 placeholder:text-zinc-500"
              />
              <button
                type="submit"
                disabled={busy || !excludeInput.trim()}
                className="rounded-lg border border-rose-500/40 bg-rose-500/15 px-3.5 py-2 text-xs font-semibold text-rose-300 hover:bg-rose-500/25 disabled:opacity-40"
              >
                매수 금지 추가
              </button>
            </form>
            {excludedSymbols.length > 0 && (
              <div className="flex flex-wrap gap-1.5">
                {excludedSymbols.map((sym) => {
                  const cname = coinNames[sym];
                  const shortSym = sym.replace('KRW-', '');
                  return (
                    <span
                      key={sym}
                      className="inline-flex items-center gap-1.5 rounded-md border border-rose-500/30 bg-rose-500/10 px-2.5 py-1 text-xs text-rose-200"
                    >
                      <span>{cname ? `${cname} (${shortSym})` : shortSym}</span>
                      <button
                        type="button"
                        disabled={busy}
                        aria-label={`${shortSym} 매수 금지 해제`}
                        onClick={() => removeExcludedSymbol(sym)}
                        className="rounded px-1 text-rose-300 hover:bg-rose-500/25 disabled:opacity-40"
                      >
                        ×
                      </button>
                    </span>
                  );
                })}
              </div>
            )}
          </div>

          <div className="flex flex-wrap items-center justify-between gap-3">
            <div className="flex flex-wrap gap-2">
              <button
                type="button"
                disabled={busy}
                onClick={() => setConfirmSafetyResetOpen(true)}
                className="rounded-lg border border-amber-500/40 bg-amber-500/15 px-3.5 py-2 font-semibold text-amber-300 hover:bg-amber-500/25 disabled:opacity-40"
              >
                안전 초기화 (15만/6천/3천원)
              </button>
            </div>
            <span className="font-mono text-[11px] text-zinc-400">
              현재: 1회 {formatKrw(status.policy?.max_entry_krw)} · 기준자본 {formatKrw(status.policy?.initial_capital_krw)}
            </span>
          </div>
        </section>

        {/* 2. 상세 자본 · 급락 반등 조건 (접힘) */}
        <section className={`${TOKENS.card} p-5 text-xs`}>
          <SectionHeader
            title="급락 반등 세부 조건 · 자본 상세 설정"
            subtitle="급락률(1/3/5분), 매수 방식(포착 즉시/양봉 확인), 자본 한도를 세부 조정할 때 펼치세요."
            actions={
              <button
                type="button"
                onClick={() => setShowDetailedPolicy((v) => !v)}
                className="rounded-lg border border-[#1E2536] bg-[#0E1119] px-3 py-1.5 text-zinc-200 hover:border-zinc-500"
              >
                {showDetailedPolicy ? '접기' : '세부 조건 펼치기'}
              </button>
            }
          />
          {showDetailedPolicy && (
            <div className="mt-4">
              <QuietSettings
                key={rev}
                board={board}
                onSaved={() => {
                  setRev((v) => v + 1);
                  refreshStatus();
                }}
              />
            </div>
          )}
        </section>

        {/* 3. 보안 · 세션 · 고급 시스템 (접힘) */}
        <section className={`${TOKENS.card} p-5 text-xs`}>
          <SectionHeader
            title="보안 · 세션 · 고급 시스템"
            subtitle="TOTP 2단계 인증, 활성 세션 관리, 일반 자동매수, PostgreSQL 전환 상태를 관리합니다."
            actions={
              <button
                type="button"
                onClick={() => setShowSecurityAndSystem((v) => !v)}
                className="rounded-lg border border-[#1E2536] bg-[#0E1119] px-3 py-1.5 text-zinc-200 hover:border-zinc-500"
              >
                {showSecurityAndSystem ? '접기' : '보안 · 고급 설정 펼치기'}
              </button>
            }
          />
          {showSecurityAndSystem && (
            <div className="mt-4 space-y-5">
              {!isHttps && (
                <RiskBanner
                  tone="warn"
                  title="HTTP 접속 감지"
                  message="추후 서버 이전 시 HTTPS 적용을 권장합니다."
                />
              )}

              <div className="flex flex-wrap items-center gap-3">
                <StatusBadge tone={mfaEnabled ? 'ok' : 'warn'} label={mfaEnabled ? 'TOTP 활성' : 'TOTP 미설정'} />
                {!mfaEnabled && !mfaSecret && (
                  <button type="button" onClick={setupMfa} className="rounded-lg bg-zinc-100 px-3 py-1.5 font-semibold text-zinc-950">
                    TOTP 설정하기
                  </button>
                )}
                {mfaSecret && (
                  <div className="flex flex-wrap items-center gap-2">
                    <input
                      value={mfaCode}
                      onChange={(e) => setMfaCode(e.target.value)}
                      placeholder="6자리 코드"
                      className="w-28 rounded-lg border border-[#1E2536] bg-[#0E1119] px-3 py-1.5 font-mono text-zinc-100"
                    />
                    <button type="button" onClick={enableMfa} className="rounded-lg border border-emerald-500/40 bg-emerald-500/15 px-3 py-1.5 font-semibold text-emerald-300">
                      활성화
                    </button>
                  </div>
                )}
                {mfaEnabled && (
                  <div className="flex flex-wrap items-center gap-2">
                    <input
                      value={disableCode}
                      onChange={(e) => setDisableCode(e.target.value)}
                      placeholder="해제 TOTP"
                      className="w-28 rounded-lg border border-[#1E2536] bg-[#0E1119] px-3 py-1.5 font-mono text-zinc-100"
                    />
                    <button type="button" onClick={disableMfa} className="rounded-lg border border-amber-500/40 bg-amber-500/15 px-3 py-1.5 font-semibold text-amber-300">
                      TOTP 해제
                    </button>
                  </div>
                )}
                {mfaMsg && <span className="text-emerald-400">{mfaMsg}</span>}
              </div>

              <div className={`${TOKENS.subCard} space-y-2 p-4`}>
                <div className="flex items-center justify-between">
                  <span className="font-semibold text-zinc-200">운영자 활성 세션 ({adminSessions.length}개)</span>
                  {adminSessions.length > 1 && (
                    <button
                      type="button"
                      onClick={async () => {
                        const res = await fetch('/api/manual/admin/sessions/revoke-others', {
                          method: 'POST',
                          headers: { 'content-type': 'application/json' },
                          body: '{}',
                        });
                        if (res.ok) setRev((v) => v + 1);
                      }}
                      className="rounded border border-amber-500/40 bg-amber-500/15 px-2.5 py-1 text-[11px] text-amber-300"
                    >
                      다른 기기 모두 만료
                    </button>
                  )}
                </div>
                {adminSessions.slice(0, 6).map((s, idx) => (
                  <div key={`${s.created_at}-${idx}`} className="flex justify-between font-mono text-[11px] text-zinc-400">
                    <span>{s.username} · {s.ip} {s.is_current ? '(현재)' : ''}</span>
                    <span>{s.created_at.slice(0, 16).replace('T', ' ')}</span>
                  </div>
                ))}
              </div>

              <div className={`${TOKENS.subCard} flex flex-wrap items-center justify-between gap-2 p-4`}>
                <span>일반 전략 자동매수 (현재: {status.autoBuyOnly ? 'ON' : 'OFF'})</span>
                {status.autoBuyOnly ? (
                  <button type="button" onClick={() => toggleAutoBuy(false)} className="rounded border border-amber-500/40 bg-amber-500/15 px-3 py-1.5 text-amber-300">
                    일반 자동매수 끄기
                  </button>
                ) : (
                  <button type="button" onClick={() => setConfirmAutoBuyOpen(true)} className="rounded border border-[#1E2536] bg-[#121620] px-3 py-1.5 text-zinc-300">
                    일반 자동매수 활성화
                  </button>
                )}
              </div>

              {pgStatus && (
                <div className={`${TOKENS.subCard} flex flex-wrap items-center justify-between gap-2 p-4 font-mono`}>
                  <span>PostgreSQL: {pgStatus.connected ? (pgStatus.parity_ok ? '일치' : '이관 필요') : '미연결'}</span>
                  <button
                    type="button"
                    disabled={pgBusy || !pgStatus.connected}
                    onClick={applyPgMigration}
                    className="rounded border border-emerald-500/40 bg-emerald-500/15 px-3 py-1.5 font-sans text-emerald-300 disabled:opacity-40"
                  >
                    {pgBusy ? '이관 중...' : 'PostgreSQL 이관'}
                  </button>
                  {pgMsg && <span className="font-sans text-emerald-400">{pgMsg}</span>}
                </div>
              )}
            </div>
          )}
        </section>
      </div>

      <ConfirmActionDialog
        open={confirmAutoBuyOpen}
        title="일반 전략 자동매수 활성화 확인"
        description="급락 반등 외 일반 전략 자동매수를 활성화하려면 확인 문구를 입력하세요."
        confirmPhrase="실전매수활성화"
        confirmLabel="활성화"
        tone="warn"
        busy={busy}
        onCancel={() => setConfirmAutoBuyOpen(false)}
        onConfirm={() => toggleAutoBuy(true)}
      />

      <ConfirmActionDialog
        open={confirmSafetyResetOpen}
        title="안전 초기화 확인 (15만 / 6천 / 3천원)"
        description="1회 매수 6,000원, 운용 기준 150,000원, 일일 손실 3,000원으로 복원합니다."
        confirmLabel="안전 초기화 실행"
        tone="warn"
        busy={busy}
        onCancel={() => setConfirmSafetyResetOpen(false)}
        onConfirm={runSafetyReset}
      >
        <div className="overflow-hidden rounded-lg border border-[#1E2536] bg-[#0E1119] font-mono text-[11px]">
          <table className="w-full text-left">
            <thead className="border-b border-[#1E2536] text-zinc-400">
              <tr>
                <th className="px-3 py-2">항목</th>
                <th className="px-3 py-2 text-right">현재</th>
                <th className="px-3 py-2 text-right">초기화 후</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-[#1E2536]/60">
              <tr>
                <td className="px-3 py-2 text-zinc-300">운용 자본</td>
                <td className="px-3 py-2 text-right text-zinc-400">{formatKrw(status.policy?.initial_capital_krw)}</td>
                <td className="px-3 py-2 text-right font-semibold text-emerald-300">150,000원</td>
              </tr>
              <tr>
                <td className="px-3 py-2 text-zinc-300">1회 매수</td>
                <td className="px-3 py-2 text-right text-zinc-400">{formatKrw(status.policy?.max_entry_krw)}</td>
                <td className="px-3 py-2 text-right font-semibold text-emerald-300">6,000원</td>
              </tr>
              <tr>
                <td className="px-3 py-2 text-zinc-300">일일 손실</td>
                <td className="px-3 py-2 text-right text-zinc-400">{formatKrw(status.policy?.daily_loss_alert_krw)}</td>
                <td className="px-3 py-2 text-right font-semibold text-emerald-300">3,000원</td>
              </tr>
            </tbody>
          </table>
        </div>
      </ConfirmActionDialog>
    </AdminShell>
  );
}
