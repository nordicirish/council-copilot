// Daily Portfolio Performance (Gains & Losses) + Sell Signals vs Holding Evaluator.
// Loaded right after positions_analytics.js and before execution_ticket.js / app.js.
// Pure vanilla JS + responsive inline SVG charts; zero external charting libraries.

const _perfState = {
    range: '3M',
    currency: 'USD', // 'USD' | 'EUR'
    showSpy: true,
    perfData: null,
    expandedDates: new Set(),
    sellSource: 'ALL',
    sellHorizon: 'current',
    sellTickerFilter: '',
    sellData: null,
    lastFetchMs: 0,
    fetchInFlight: false,
};

const _perfCollator = (typeof Intl !== 'undefined' && Intl.Collator)
    ? new Intl.Collator(undefined, { numeric: true, sensitivity: 'base' })
    : { compare: (a, b) => String(a).localeCompare(String(b)) };

function _perfEsc(v) {
    return String(v === null || v === undefined ? '' : v)
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#39;');
}

function _perfNum(v) {
    if (v === null || v === undefined || v === '') return null;
    const n = Number(v);
    return Number.isFinite(n) ? n : null;
}

function _perfMoney(v, ccy = 'USD', digits = 2) {
    const n = _perfNum(v);
    if (n === null) return '—';
    const sym = ccy === 'EUR' ? '€' : '$';
    return `${sym}${n.toLocaleString('en-US', { minimumFractionDigits: digits, maximumFractionDigits: digits })}`;
}

function _perfSignedMoney(v, ccy = 'USD', digits = 2) {
    const n = _perfNum(v);
    if (n === null) return '—';
    const sign = n > 0 ? '+' : (n < 0 ? '−' : '');
    return `${sign}${_perfMoney(Math.abs(n), ccy, digits)}`;
}

function _perfSignedPct(v, digits = 2) {
    const n = _perfNum(v);
    if (n === null) return '—';
    const sign = n > 0 ? '+' : (n < 0 ? '−' : '');
    return `${sign}${Math.abs(n).toFixed(digits)}%`;
}

function _perfCls(v) {
    const n = _perfNum(v);
    if (n === null || n === 0) return 'text-muted';
    return n > 0 ? 'text-green' : 'text-red';
}

function _perfSetClass(el, cls, on) {
    if (!el || !el.classList) return;
    if (on) el.classList.add(cls);
    else el.classList.remove(cls);
}

function _perfSetText(id, text, cls) {
    const el = document.getElementById(id);
    if (!el) return;
    el.textContent = text;
    if (cls !== undefined) el.className = cls;
}

function _perfSetFeedback(id, msg, cls = '') {
    const el = document.getElementById(id);
    if (!el) return;
    el.textContent = msg || '';
    el.className = msg ? `status-message inline-feedback active ${cls}`.trim() : 'status-message inline-feedback';
}

// ── Daily Portfolio Performance ──────────────────────────────────────────────

async function fetchPortfolioPerformance(rangeOverride) {
    if (rangeOverride) _perfState.range = String(rangeOverride).toUpperCase();
    try {
        const url = `/api/portfolio/performance?range=${encodeURIComponent(_perfState.range)}&include_live=true`;
        const res = await fetch(url);
        if (!res.ok) {
            renderPortfolioPerformance(null, `Performance unavailable (HTTP ${res.status})`);
            return null;
        }
        const data = await res.json();
        _perfState.perfData = data;
        renderPortfolioPerformance(data);
        return data;
    } catch (err) {
        renderPortfolioPerformance(null, (err && err.message) || 'Failed to load portfolio performance');
        return null;
    }
}

async function refreshPortfolioPerformance() {
    const btn = document.getElementById('perf-refresh-btn');
    if (btn) { btn.disabled = true; btn.textContent = 'Refreshing…'; }
    _perfSetFeedback('perf-feedback', 'Backfilling & capturing latest EOD close…', 'text-muted');
    try {
        const url = `/api/portfolio/performance/refresh?range=${encodeURIComponent(_perfState.range)}`;
        const res = await fetch(url, { method: 'POST' });
        const data = await res.json().catch(() => null);
        if (!res.ok || !data || data.status === 'error') {
            _perfSetFeedback('perf-feedback', (data && data.detail) || `Refresh failed (HTTP ${res.status})`, 'text-red');
            return null;
        }
        _perfState.perfData = data;
        renderPortfolioPerformance(data);
        const cov = data.coverage || {};
        _perfSetFeedback(
            'perf-feedback',
            `Updated ${cov.total_days || 0} sessions (${cov.eod_count || 0} EOD, ${cov.backfilled_count || 0} backfilled).`,
            'text-green'
        );
        return data;
    } catch (err) {
        _perfSetFeedback('perf-feedback', (err && err.message) || 'Refresh failed', 'text-red');
        return null;
    } finally {
        if (btn) { btn.disabled = false; btn.textContent = '↻ Refresh'; }
    }
}

function _renderPerfDualSvg(days, ccy, showSpy) {
    if (!Array.isArray(days) || days.length < 2) {
        return '<div class="empty-msg">Need at least 2 trading sessions to render performance curves. Click Refresh to backfill history.</div>';
    }

    const W = 880;
    const H_TOP = 190;
    const H_GAP = 16;
    const H_BOT = 104;
    const H = H_TOP + H_GAP + H_BOT;
    const PAD_L = 56;
    const PAD_R = 16;
    const PAD_T = 16;
    const PAD_B = 24;
    const plotW = W - PAD_L - PAD_R;
    const n = days.length;
    const xAt = (i) => PAD_L + (n === 1 ? plotW / 2 : (i / (n - 1)) * plotW);

    // Top chart: Cumulative TWR % vs SPY %
    const twrVals = days.map((d) => _perfNum(d.period_twr_pct) ?? 0);
    const spyVals = days.map((d) => _perfNum(d.spy_period_return_pct));
    const topAll = twrVals.concat(showSpy ? spyVals.filter((v) => v !== null) : [], [0]);
    let minT = Math.min(...topAll);
    let maxT = Math.max(...topAll);
    const spanT = Math.max(2, maxT - minT);
    minT -= spanT * 0.12;
    maxT += spanT * 0.12;
    const yTop = (v) => PAD_T + ((maxT - v) / (maxT - minT)) * (H_TOP - PAD_T - 12);

    const zeroYTop = yTop(0);
    const twrPoints = days.map((d, i) => `${xAt(i).toFixed(1)},${yTop(twrVals[i]).toFixed(1)}`).join(' ');
    const areaPath = `M ${xAt(0).toFixed(1)},${zeroYTop.toFixed(1)} `
        + days.map((d, i) => `L ${xAt(i).toFixed(1)},${yTop(twrVals[i]).toFixed(1)}`).join(' ')
        + ` L ${xAt(n - 1).toFixed(1)},${zeroYTop.toFixed(1)} Z`;

    const lastTwr = twrVals[n - 1];
    const strokeCol = lastTwr >= 0 ? 'var(--green, #00ff94)' : 'var(--red, #ff5b6e)';
    const areaFill = lastTwr >= 0 ? 'rgba(0, 255, 148, 0.12)' : 'rgba(255, 91, 110, 0.12)';

    let spyPolyline = '';
    if (showSpy) {
        const spyPts = [];
        days.forEach((d, i) => {
            if (spyVals[i] !== null) spyPts.push(`${xAt(i).toFixed(1)},${yTop(spyVals[i]).toFixed(1)}`);
        });
        if (spyPts.length >= 2) {
            spyPolyline = `<polyline class="perf-spy-line" fill="none" stroke="rgba(148, 163, 184, 0.85)" stroke-width="1.6" stroke-dasharray="4 3" points="${spyPts.join(' ')}" />`;
        }
    }

    // Horizontal gridlines for top chart
    const gridTicks = [maxT, (maxT + minT) / 2, 0, minT].filter((v, idx, arr) => arr.every((o, j) => j >= idx || Math.abs(o - v) > (maxT - minT) * 0.12));
    const topGrid = gridTicks.map((v) => {
        const y = yTop(v);
        const isZero = Math.abs(v) < 0.001;
        return `<line x1="${PAD_L}" y1="${y.toFixed(1)}" x2="${W - PAD_R}" y2="${y.toFixed(1)}" stroke="${isZero ? 'rgba(255,255,255,0.22)' : 'rgba(255,255,255,0.07)'}" stroke-dasharray="${isZero ? '' : '2 3'}" />`
            + `<text x="${PAD_L - 6}" y="${(y + 3.5).toFixed(1)}" text-anchor="end" class="perf-axis-label">${_perfSignedPct(v, 1)}</text>`;
    }).join('');

    // Bottom chart: Daily Gain/Loss bars
    const botTop = H_TOP + H_GAP;
    const botHeight = H_BOT - PAD_B;
    const pnlKey = ccy === 'EUR' ? 'daily_pnl_eur' : 'daily_pnl_usd';
    const pnls = days.map((d) => _perfNum(d[pnlKey]) ?? 0);
    const maxAbsPnl = Math.max(1, ...pnls.map((v) => Math.abs(v)));
    const yBotZero = botTop + botHeight / 2;
    const barW = Math.max(2, Math.min(14, (plotW / n) * 0.68));

    const barsSvg = days.map((d, i) => {
        const val = pnls[i];
        const barH = (Math.abs(val) / maxAbsPnl) * (botHeight / 2 - 4);
        const y = val >= 0 ? yBotZero - barH : yBotZero;
        const x = xAt(i) - barW / 2;
        const isLive = Boolean(d.is_live_today);
        const isBackfill = d.source === 'BACKFILLED';
        const fill = val >= 0 ? 'var(--green, #00ff94)' : 'var(--red, #ff5b6e)';
        const opacity = isBackfill ? '0.62' : '0.92';
        const stroke = isLive ? ' stroke="#ffffff" stroke-width="1"' : '';
        return `<rect x="${x.toFixed(1)}" y="${y.toFixed(1)}" width="${barW.toFixed(1)}" height="${Math.max(1, barH).toFixed(1)}" fill="${fill}" fill-opacity="${opacity}"${stroke} rx="1.2" />`;
    }).join('');

    // Interactive invisible hit columns for crisp hover tooltip
    const colW = plotW / Math.max(1, n - 1);
    const hitZones = days.map((d, i) => {
        const cx = xAt(i);
        const x = Math.max(PAD_L, cx - colW / 2);
        const w = Math.min(W - PAD_R - x, colW);
        return `<rect class="perf-hit-col" data-perf-idx="${i}" x="${x.toFixed(1)}" y="${PAD_T}" width="${Math.max(4, w).toFixed(1)}" height="${H - PAD_T - PAD_B}" fill="transparent" />`;
    }).join('');

    // X-axis date ticks (up to 5 evenly spaced)
    const tickCount = Math.min(5, n);
    const xTicks = [];
    for (let k = 0; k < tickCount; k++) {
        const idx = tickCount === 1 ? 0 : Math.round((k / (tickCount - 1)) * (n - 1));
        xTicks.push(`<text x="${xAt(idx).toFixed(1)}" y="${H - 6}" text-anchor="${k === 0 ? 'start' : (k === tickCount - 1 ? 'end' : 'middle')}" class="perf-axis-label">${_perfEsc(days[idx].session_date)}</text>`);
    }

    const ccySym = ccy === 'EUR' ? '€' : '$';
    const maxPnlLabel = `${ccySym}${Math.round(maxAbsPnl).toLocaleString('en-US')}`;

    return `
        <svg class="perf-svg" viewBox="0 0 ${W} ${H}" role="img" aria-label="Daily portfolio cumulative return versus SPY and daily gain loss bars">
            ${topGrid}
            <path d="${areaPath}" fill="${areaFill}" />
            ${spyPolyline}
            <polyline fill="none" stroke="${strokeCol}" stroke-width="2.1" stroke-linejoin="round" stroke-linecap="round" points="${twrPoints}" />
            <line x1="${PAD_L}" y1="${yBotZero.toFixed(1)}" x2="${W - PAD_R}" y2="${yBotZero.toFixed(1)}" stroke="rgba(255,255,255,0.2)" />
            <text x="${PAD_L - 6}" y="${(botTop + 8).toFixed(1)}" text-anchor="end" class="perf-axis-label">+${maxPnlLabel}</text>
            <text x="${PAD_L - 6}" y="${(botTop + botHeight).toFixed(1)}" text-anchor="end" class="perf-axis-label">−${maxPnlLabel}</text>
            ${barsSvg}
            <line id="perf-crosshair" x1="0" y1="${PAD_T}" x2="0" y2="${H - PAD_B}" stroke="rgba(255,255,255,0.35)" stroke-dasharray="3 3" visibility="hidden" />
            ${xTicks.join('')}
            ${hitZones}
        </svg>
        <div class="perf-chart-legend">
            <span><i class="perf-dot" style="background:${strokeCol}"></i>Portfolio TWR %</span>
            ${showSpy ? '<span><i class="perf-dot perf-dot-dashed"></i>SPY Benchmark %</span>' : ''}
            <span><i class="perf-dot" style="background:var(--green)"></i>Daily Gain / <i class="perf-dot" style="background:var(--red)"></i>Loss (${ccySym})</span>
            <span class="text-muted">Faded bars = backfilled · solid = EOD close</span>
        </div>
    `;
}

function _renderCashFlowsList(flows) {
    const body = document.getElementById('perf-cash-flows-body');
    if (!body) return;
    if (!Array.isArray(flows) || !flows.length) {
        body.innerHTML = '<tr><td colspan="6" class="empty-msg">No external deposits, withdrawals, or adjustments recorded yet.</td></tr>';
        return;
    }
    body.innerHTML = flows.map((f) => {
        const amtCls = _perfCls(f.amount_eur);
        const srcTag = f.source === 'BASKET_EDIT' ? 'Auto (cash edit)' : 'Manual';
        return `<tr>
            <td>${_perfEsc(f.session_date)}</td>
            <td><span class="sell-source-badge">${_perfEsc(f.flow_type)}</span></td>
            <td class="num ${amtCls}">${_perfSignedMoney(f.amount_eur, 'EUR')}</td>
            <td class="num ${amtCls}">${f.amount_usd !== null && f.amount_usd !== undefined ? _perfSignedMoney(f.amount_usd, 'USD') : '—'}</td>
            <td>${_perfEsc(srcTag)}${f.note ? ` · <span class="text-muted">${_perfEsc(f.note)}</span>` : ''}</td>
            <td><button type="button" class="delete-btn perf-cf-del-btn" data-flow-id="${_perfEsc(f.flow_id)}" aria-label="Delete cash flow">&times;</button></td>
        </tr>`;
    }).join('');
}

function _renderDailyLedger(days, ccy) {
    const body = document.getElementById('perf-ledger-body');
    if (!body) return;
    if (!Array.isArray(days) || !days.length) {
        body.innerHTML = '<tr><td colspan="8" class="empty-msg">No daily snapshots recorded yet. Click Refresh to backfill history.</td></tr>';
        return;
    }

    const eqKey = ccy === 'EUR' ? 'total_equity_eur' : 'total_equity_usd';
    const pnlKey = ccy === 'EUR' ? 'daily_pnl_eur' : 'daily_pnl_usd';
    const cfKey = ccy === 'EUR' ? 'external_cash_flow_eur' : 'external_cash_flow_usd';

    // Newest first in the daily ledger
    const reversed = [...days].reverse();
    body.innerHTML = reversed.map((d) => {
        const dateEsc = _perfEsc(d.session_date);
        const expanded = _perfState.expandedDates.has(d.session_date);
        const srcLabel = d.is_live_today ? 'Live' : (d.source === 'EOD_SNAPSHOT' ? 'EOD' : 'Est');
        const srcCls = d.is_live_today ? 'live' : (d.source === 'EOD_SNAPSHOT' ? 'eod' : 'est');
        const cfVal = _perfNum(d[cfKey]);
        const cfTxt = cfVal && Math.abs(cfVal) >= 0.01 ? _perfSignedMoney(cfVal, ccy) : '—';
        const pos = Array.isArray(d.positions) ? d.positions : [];
        const movers = pos
            .filter((p) => _perfNum(p.daily_pnl_usd) !== null)
            .slice(0, 3)
            .map((p) => {
                const v = ccy === 'EUR' ? _perfNum(p.daily_pnl_eur) : _perfNum(p.daily_pnl_usd);
                return `<span class="${_perfCls(v)}">${_perfEsc(p.ticker)} ${_perfSignedMoney(v, ccy, 0)}</span>`;
            })
            .join(' · ') || '<span class="text-muted">—</span>';

        const mainRow = `<tr class="perf-ledger-row${expanded ? ' is-expanded' : ''}" data-perf-date="${dateEsc}">
            <td>
                <button type="button" class="perf-expand-btn" data-perf-toggle="${dateEsc}" aria-expanded="${expanded ? 'true' : 'false'}" title="Toggle per-ticker breakdown">
                    <span class="perf-chevron" aria-hidden="true">${expanded ? '▾' : '▸'}</span>${dateEsc}
                </button>
                <span class="perf-src-tag ${srcCls}">${srcLabel}</span>
            </td>
            <td class="num">${_perfMoney(d[eqKey], ccy)}</td>
            <td class="num text-muted">${cfTxt}</td>
            <td class="num ${_perfCls(d[pnlKey])}">${_perfSignedMoney(d[pnlKey], ccy)}</td>
            <td class="num ${_perfCls(d.daily_return_pct)}">${_perfSignedPct(d.daily_return_pct)}</td>
            <td class="num ${_perfCls(d.period_twr_pct)}">${_perfSignedPct(d.period_twr_pct)}</td>
            <td class="num ${_perfCls(d.alpha_vs_spy_pct)}">${_perfSignedPct(d.alpha_vs_spy_pct)}</td>
            <td class="perf-movers-cell">${movers}</td>
        </tr>`;

        if (!expanded) return mainRow;

        const subRows = pos.length
            ? pos.map((p) => {
                const pMv = ccy === 'EUR' ? p.market_value_eur : p.market_value_usd;
                const pPnl = ccy === 'EUR' ? p.daily_pnl_eur : p.daily_pnl_usd;
                return `<tr>
                    <td><strong>${_perfEsc(p.ticker)}</strong></td>
                    <td class="num">${_perfEsc(p.shares)}</td>
                    <td class="num">${_perfMoney(p.close_usd, 'USD')}</td>
                    <td class="num">${_perfMoney(pMv, ccy)}</td>
                    <td class="num">${p.weight_pct != null ? `${Number(p.weight_pct).toFixed(1)}%` : '—'}</td>
                    <td class="num ${_perfCls(pPnl)}">${_perfSignedMoney(pPnl, ccy)}</td>
                    <td class="num ${_perfCls(p.daily_return_pct)}">${_perfSignedPct(p.daily_return_pct)}</td>
                </tr>`;
            }).join('')
            : '<tr><td colspan="7" class="empty-msg">No position breakdown stored for this date.</td></tr>';

        return `${mainRow}<tr class="perf-attribution-row"><td colspan="8">
            <table class="perf-attribution-subtable" aria-label="Per-ticker attribution for ${dateEsc}">
                <thead><tr><th>Ticker</th><th class="num">Shares</th><th class="num">Close ($)</th><th class="num">Value</th><th class="num">Weight</th><th class="num">Daily P&amp;L</th><th class="num">Daily %</th></tr></thead>
                <tbody>${subRows}</tbody>
            </table>
        </td></tr>`;
    }).join('');
}

function renderPortfolioPerformance(data, errorMsg) {
    const chartHost = document.getElementById('perf-chart-host');
    if (!chartHost) return;

    // Sync active range & currency toggle buttons
    document.querySelectorAll('#portfolio-performance-card [data-perf-range]').forEach((btn) => {
        const on = btn.dataset.perfRange === _perfState.range;
        _perfSetClass(btn, 'active', on);
        btn.setAttribute('aria-pressed', on ? 'true' : 'false');
    });
    document.querySelectorAll('#portfolio-performance-card [data-perf-ccy]').forEach((btn) => {
        const on = btn.dataset.perfCcy === _perfState.currency;
        _perfSetClass(btn, 'active', on);
        btn.setAttribute('aria-pressed', on ? 'true' : 'false');
    });

    if (errorMsg || !data) {
        chartHost.innerHTML = `<div class="empty-msg">${_perfEsc(errorMsg || 'Daily performance not loaded yet.')}</div>`;
        return;
    }

    const ccy = _perfState.currency;
    const altCcy = ccy === 'EUR' ? 'USD' : 'EUR';
    const days = Array.isArray(data.days) ? data.days : [];
    const s = data.summary || null;

    if (!s) {
        chartHost.innerHTML = '<div class="empty-msg">No daily portfolio history yet — click <strong>↻ Refresh</strong> to backfill past sessions from your holdings and trades.</div>';
        _renderDailyLedger([], ccy);
        _renderCashFlowsList(data.cash_flows || []);
        return;
    }

    const pnlMain = ccy === 'EUR' ? s.period_pnl_eur : s.period_pnl_usd;
    const pnlAlt = ccy === 'EUR' ? s.period_pnl_usd : s.period_pnl_eur;
    _perfSetText('perf-kpi-pnl-main', _perfSignedMoney(pnlMain, ccy), `portfolio-kpi-main ${_perfCls(pnlMain)}`);
    _perfSetText('perf-kpi-pnl-sub', `${_perfSignedMoney(pnlAlt, altCcy)} · ${s.start_date} → ${s.end_date}`);

    _perfSetText('perf-kpi-twr-main', _perfSignedPct(s.period_twr_pct), `portfolio-kpi-main ${_perfCls(s.period_twr_pct)}`);
    const spySub = s.spy_return_pct !== null && s.spy_return_pct !== undefined
        ? `SPY ${_perfSignedPct(s.spy_return_pct)} · Alpha ${_perfSignedPct(s.alpha_vs_spy_pct)}`
        : 'SPY benchmark unavailable';
    _perfSetText('perf-kpi-twr-sub', spySub);

    const winTxt = `${s.win_days}W / ${s.loss_days}L`;
    _perfSetText('perf-kpi-win-main', winTxt, 'portfolio-kpi-main');
    _perfSetText('perf-kpi-win-sub', s.win_rate_pct !== null && s.win_rate_pct !== undefined ? `${Number(s.win_rate_pct).toFixed(0)}% positive sessions` : '—');

    const bestVal = s.best_day ? (ccy === 'EUR' ? s.best_day.daily_pnl_eur : s.best_day.daily_pnl_usd) : null;
    const worstVal = s.worst_day ? (ccy === 'EUR' ? s.worst_day.daily_pnl_eur : s.worst_day.daily_pnl_usd) : null;
    _perfSetText('perf-kpi-best-main', bestVal !== null ? _perfSignedMoney(bestVal, ccy, 0) : '—', `portfolio-kpi-main ${_perfCls(bestVal)}`);
    _perfSetText('perf-kpi-best-sub', worstVal !== null ? `Worst: ${_perfSignedMoney(worstVal, ccy, 0)} (${s.worst_day.session_date})` : '—');

    _perfSetText('perf-kpi-dd-main', _perfSignedPct(s.max_drawdown_pct), `portfolio-kpi-main ${Number(s.max_drawdown_pct) < 0 ? 'text-red' : 'text-muted'}`);
    const cfNet = ccy === 'EUR' ? s.net_external_cash_flow_eur : s.net_external_cash_flow_usd;
    _perfSetText('perf-kpi-dd-sub', `Net flows: ${_perfSignedMoney(cfNet, ccy, 0)} (excluded from TWR)`);

    chartHost.innerHTML = _renderPerfDualSvg(days, ccy, _perfState.showSpy);
    _renderDailyLedger(days, ccy);
    _renderCashFlowsList(data.cash_flows || []);
}

async function submitCashFlow(e) {
    if (e && typeof e.preventDefault === 'function') e.preventDefault();
    const typeEl = document.getElementById('perf-cf-type');
    const amtEl = document.getElementById('perf-cf-amount');
    const dateEl = document.getElementById('perf-cf-date');
    const fxEl = document.getElementById('perf-cf-fx');
    const noteEl = document.getElementById('perf-cf-note');
    const btn = document.getElementById('perf-cf-submit');

    const rawAmt = String((amtEl && amtEl.value) || '').trim().replace(',', '.');
    if (!rawAmt || !/^[+-]?(?:0|[1-9][0-9]*)(?:\.[0-9]{1,2})?$/.test(rawAmt)) {
        _perfSetFeedback('perf-cf-feedback', 'Enter a valid EUR amount (up to 2 decimal places).', 'text-red');
        return;
    }
    const payload = {
        flow_type: (typeEl && typeEl.value) || 'DEPOSIT',
        amount_eur: rawAmt,
        session_date: (dateEl && dateEl.value) ? dateEl.value.trim() : null,
        eurusd_rate: (fxEl && fxEl.value.trim()) ? fxEl.value.trim().replace(',', '.') : null,
        note: (noteEl && noteEl.value.trim()) ? noteEl.value.trim() : null,
    };
    if (btn) btn.disabled = true;
    _perfSetFeedback('perf-cf-feedback', 'Recording cash flow…', 'text-muted');
    try {
        const res = await fetch('/api/portfolio/cash_flows', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payload),
        });
        const data = await res.json().catch(() => null);
        if (!res.ok || !data || data.status !== 'success') {
            _perfSetFeedback('perf-cf-feedback', (data && data.detail) || `Failed (HTTP ${res.status})`, 'text-red');
            return;
        }
        if (amtEl) amtEl.value = '';
        if (noteEl) noteEl.value = '';
        if (fxEl) fxEl.value = '';
        _perfSetFeedback('perf-cf-feedback', 'Cash flow recorded & TWR recalculated.', 'text-green');
        await fetchPortfolioPerformance();
    } catch (err) {
        _perfSetFeedback('perf-cf-feedback', (err && err.message) || 'Failed to record cash flow', 'text-red');
    } finally {
        if (btn) btn.disabled = false;
    }
}

async function deleteCashFlow(flowId) {
    if (!flowId) return;
    try {
        const res = await fetch(`/api/portfolio/cash_flows/${encodeURIComponent(flowId)}`, { method: 'DELETE' });
        const data = await res.json().catch(() => null);
        if (!res.ok || !data || data.status !== 'success') {
            _perfSetFeedback('perf-cf-feedback', (data && data.detail) || `Delete failed (HTTP ${res.status})`, 'text-red');
            return;
        }
        _perfSetFeedback('perf-cf-feedback', 'Cash flow removed & TWR recalculated.', 'text-green');
        await fetchPortfolioPerformance();
    } catch (err) {
        _perfSetFeedback('perf-cf-feedback', (err && err.message) || 'Delete failed', 'text-red');
    }
}

// ── Sell Signals vs Actual Holding Performance ───────────────────────────────

async function fetchSellSignalEvaluation(opts = {}) {
    if (opts.source) _perfState.sellSource = String(opts.source).toUpperCase();
    if (opts.horizon) _perfState.sellHorizon = String(opts.horizon).toLowerCase();
    try {
        const url = `/api/analytics/sell_signals?source=${encodeURIComponent(_perfState.sellSource)}&horizon=${encodeURIComponent(_perfState.sellHorizon)}&limit=150`;
        const res = await fetch(url);
        if (!res.ok) {
            renderSellSignalEvaluation(null, `Sell signal evaluation unavailable (HTTP ${res.status})`);
            return null;
        }
        const data = await res.json();
        _perfState.sellData = data;
        renderSellSignalEvaluation(data);
        renderResearchSellSignalsSummary(data);
        return data;
    } catch (err) {
        renderSellSignalEvaluation(null, (err && err.message) || 'Failed to load sell signal evaluation');
        return null;
    }
}

function _sellSourceBadge(src) {
    if (src === 'EXECUTED_SELL') return '<span class="sell-source-badge exec">Executed</span>';
    if (src === 'COUNCIL_SELL') return '<span class="sell-source-badge council">Council</span>';
    return '<span class="sell-source-badge alert">Alert</span>';
}

function _sellVerdictPill(hData) {
    if (!hData || hData.status !== 'EVALUATED') {
        return '<span class="sell-verdict-pill pending">Pending</span>';
    }
    const v = hData.verdict;
    const pct = _perfSignedPct(hData.saved_or_missed_pct);
    if (v === 'GOOD_SELL') return `<span class="sell-verdict-pill good" title="Stock fell after sell — selling avoided a loss">Saved ${pct}</span>`;
    if (v === 'MISSED_UPSIDE') return `<span class="sell-verdict-pill missed" title="Stock rose after sell — holding would have beaten selling">Missed ${pct}</span>`;
    return `<span class="sell-verdict-pill neutral">Flat ${pct}</span>`;
}

function renderSellSignalEvaluation(data, errorMsg) {
    const tbody = document.getElementById('sell-signals-body');
    if (!tbody) return;

    document.querySelectorAll('#sell-signals-card [data-sell-source]').forEach((btn) => {
        const on = btn.dataset.sellSource === _perfState.sellSource;
        _perfSetClass(btn, 'active', on);
        btn.setAttribute('aria-pressed', on ? 'true' : 'false');
    });
    document.querySelectorAll('#sell-signals-card [data-sell-horizon]').forEach((btn) => {
        const on = btn.dataset.sellHorizon === _perfState.sellHorizon;
        _perfSetClass(btn, 'active', on);
        btn.setAttribute('aria-pressed', on ? 'true' : 'false');
    });

    if (errorMsg || !data) {
        tbody.innerHTML = `<tr><td colspan="11" class="empty-msg">${_perfEsc(errorMsg || 'Sell signal evaluation not loaded yet.')}</td></tr>`;
        return;
    }

    const hKey = _perfState.sellHorizon;
    const sum = (data.by_horizon && data.by_horizon[hKey]) || data.summary || {};
    const fvi = (data.followed_vs_ignored_by_horizon && data.followed_vs_ignored_by_horizon[hKey])
        || data.followed_vs_ignored
        || {};

    _perfSetText(
        'sell-kpi-rate-main',
        sum.good_sell_rate_pct != null ? `${Number(sum.good_sell_rate_pct).toFixed(1)}%` : '—',
        `portfolio-kpi-main ${sum.good_sell_rate_pct != null ? (Number(sum.good_sell_rate_pct) >= 50 ? 'text-green' : 'text-red') : 'text-muted'}`
    );
    _perfSetText('sell-kpi-rate-sub', `${sum.good_sell_count || 0} good · ${sum.missed_upside_count || 0} missed · ${sum.pending_count || 0} pending`);

    _perfSetText('sell-kpi-avg-main', _perfSignedPct(sum.avg_saved_or_missed_pct), `portfolio-kpi-main ${_perfCls(sum.avg_saved_or_missed_pct)}`);
    _perfSetText('sell-kpi-avg-sub', `Net of fees: ${_perfSignedPct(sum.avg_net_saved_or_missed_pct)}`);

    const impUsd = sum.executed_net_impact_usd;
    const impEur = sum.executed_net_impact_eur;
    _perfSetText('sell-kpi-impact-main', impUsd != null ? _perfSignedMoney(impUsd, 'USD', 0) : '—', `portfolio-kpi-main ${_perfCls(impUsd)}`);
    _perfSetText('sell-kpi-impact-sub', impEur != null ? `${_perfSignedMoney(impEur, 'EUR', 0)} on executed sells` : 'Record sells in Trade Journal');

    _perfSetText('sell-kpi-spy-main', _perfSignedPct(sum.avg_vs_spy_pct), `portfolio-kpi-main ${_perfCls(sum.avg_vs_spy_pct)}`);
    _perfSetText('sell-kpi-spy-sub', `Max drop ${_perfSignedPct(sum.avg_max_drop_avoided_pct, 1)} · Max rally ${_perfSignedPct(sum.avg_max_upside_missed_pct, 1)}`);

    const fol = fvi.followed || {};
    const ign = fvi.ignored || {};
    _perfSetText(
        'sell-kpi-follow-main',
        `${fol.total_signals || 0} / ${ign.total_signals || 0}`,
        'portfolio-kpi-main'
    );
    const folRate = fol.good_sell_rate_pct != null ? `${Number(fol.good_sell_rate_pct).toFixed(0)}%` : '—';
    const ignRate = ign.good_sell_rate_pct != null ? `${Number(ign.good_sell_rate_pct).toFixed(0)}%` : '—';
    _perfSetText('sell-kpi-follow-sub', `Followed ${folRate} good · Ignored ${ignRate} good`);

    const filterText = (_perfState.sellTickerFilter || '').trim().toUpperCase();
    const rawSignals = Array.isArray(data.signals) ? data.signals : [];
    const signals = filterText
        ? rawSignals.filter((s) => String(s.ticker || '').toUpperCase().includes(filterText) || String(s.rule_or_label || '').toUpperCase().includes(filterText))
        : rawSignals;

    if (!signals.length) {
        tbody.innerHTML = '<tr><td colspan="11" class="empty-msg">No matching sell signals or executed sells yet.</td></tr>';
        return;
    }

    tbody.innerHTML = signals.map((sig) => {
        const h = (sig.horizons && sig.horizons[hKey]) || {};
        const stockRet = _perfNum(h.stock_return_pct);
        const savedPct = _perfNum(h.saved_or_missed_pct);
        const vsSpy = _perfNum(h.vs_spy_pct);
        const impactUsd = _perfNum(h.net_impact_usd);
        const impactEur = _perfNum(h.net_impact_eur);
        const statusLabel = sig.execution_status === 'EXECUTED'
            ? '<span class="sell-status-tag exec">Executed</span>'
            : (sig.execution_status === 'FOLLOWED'
                ? '<span class="sell-status-tag followed">Followed</span>'
                : '<span class="sell-status-tag ignored">Ignored</span>');
        const reentryHtml = sig.reentry
            ? `<span class="sell-reentry-pill ${sig.reentry.bought_cheaper ? 'cheaper' : 'higher'}" title="Bought back on ${_perfEsc(sig.reentry.date)} at ${_perfMoney(sig.reentry.price_usd, 'USD')}">Re-entered ${_perfSignedPct(sig.reentry.diff_vs_sell_pct, 1)}</span>`
            : '';
        const impactCell = sig.source === 'EXECUTED_SELL' && impactUsd !== null
            ? `<span class="pos-main">${_perfSignedMoney(impactUsd, 'USD', 0)}</span><span class="pos-sub">${impactEur !== null ? _perfSignedMoney(impactEur, 'EUR', 0) : ''}</span>`
            : '<span class="text-muted">—</span>';
        const priceAtH = h.price_usd != null
            ? `${_perfMoney(h.price_usd, 'USD')}${h.is_live ? ' <span class="positions-basis-tag">live</span>' : ''}`
            : '—';
        const excursionTxt = (sig.max_drop_avoided_pct != null || sig.max_upside_missed_pct != null)
            ? `<span class="text-green">↓${sig.max_drop_avoided_pct != null ? Number(sig.max_drop_avoided_pct).toFixed(1) : '—'}%</span> / <span class="text-red">↑${sig.max_upside_missed_pct != null ? Number(sig.max_upside_missed_pct).toFixed(1) : '—'}%</span>`
            : '—';

        return `<tr>
            <td data-value="${_perfEsc(sig.date)}">${_perfEsc(sig.date)}</td>
            <td data-value="${_perfEsc(sig.source)}">${_sellSourceBadge(sig.source)}</td>
            <td data-value="${_perfEsc(sig.ticker)}"><strong>${_perfEsc(sig.ticker)}</strong></td>
            <td data-value="${_perfEsc(sig.rule_or_label || sig.action)}" title="${_perfEsc(sig.note || sig.rule_or_label || '')}">${_perfEsc(sig.rule_or_label || sig.action)}</td>
            <td data-value="${_perfEsc(sig.execution_status)}">${statusLabel}${reentryHtml}</td>
            <td class="num" data-value="${sig.sell_price_usd != null ? Number(sig.sell_price_usd) : -999999}">${_perfMoney(sig.sell_price_usd, 'USD')}</td>
            <td class="num" data-value="${h.price_usd != null ? Number(h.price_usd) : -999999}">${priceAtH}</td>
            <td class="num ${_perfCls(stockRet)}" data-value="${stockRet !== null ? stockRet : -999999}">${_perfSignedPct(stockRet)}</td>
            <td class="num" data-value="${savedPct !== null ? savedPct : -999999}">${_sellVerdictPill(h)}</td>
            <td class="num ${_perfCls(impactUsd)}" data-value="${impactUsd !== null ? impactUsd : -999999}">${impactCell}</td>
            <td class="num ${_perfCls(vsSpy)}" data-value="${vsSpy !== null ? vsSpy : -999999}"><span class="pos-main">${_perfSignedPct(vsSpy)}</span><span class="pos-sub">${excursionTxt}</span></td>
        </tr>`;
    }).join('');
}

function _sortSellSignalsTable(button) {
    const table = document.getElementById('sell-signals-table');
    if (!table || !table.tHead || !table.tBodies[0]) return;
    const th = button.closest('th');
    if (!th) return;
    const current = th.getAttribute('aria-sort');
    const dir = current === 'descending' ? 'ascending' : 'descending';
    Array.from(table.tHead.rows[0].cells).forEach((hdr) => hdr.removeAttribute('aria-sort'));
    th.setAttribute('aria-sort', dir);

    const tbody = table.tBodies[0];
    const rows = Array.from(tbody.rows).filter((r) => r.cells.length > 1);
    const colIdx = th.cellIndex;
    const colType = th.dataset.type || 'string';
    const factor = dir === 'ascending' ? 1 : -1;

    rows.sort((a, b) => {
        const va = a.cells[colIdx].dataset.value ?? a.cells[colIdx].textContent.trim();
        const vb = b.cells[colIdx].dataset.value ?? b.cells[colIdx].textContent.trim();
        if (colType === 'number') {
            return factor * (Number(va) - Number(vb));
        }
        return factor * _perfCollator.compare(va, vb);
    });
    rows.forEach((row) => {
        if (typeof tbody.moveBefore === 'function') tbody.moveBefore(row, null);
        else tbody.appendChild(row);
    });
    const statusEl = document.getElementById('sell-signals-sort-status');
    if (statusEl) {
        statusEl.textContent = `Sorted by ${button.textContent.trim()}, ${dir}, ${rows.length} rows`;
    }
}

function renderResearchSellSignalsSummary(data) {
    const host = document.getElementById('research-sell-signals-summary');
    if (!host) return;
    if (!data || !data.by_horizon) {
        host.innerHTML = '';
        return;
    }
    const cur = data.by_horizon.current || data.summary || {};
    const rateTxt = cur.good_sell_rate_pct != null ? `${Number(cur.good_sell_rate_pct).toFixed(1)}% good sells` : 'No evaluated sells yet';
    const avgTxt = cur.avg_saved_or_missed_pct != null ? ` · Avg ${_perfSignedPct(cur.avg_saved_or_missed_pct)} vs holding` : '';
    const impTxt = cur.executed_net_impact_usd != null ? ` · Executed impact ${_perfSignedMoney(cur.executed_net_impact_usd, 'USD', 0)}` : '';
    host.innerHTML = `<div class="quant-bt-summary-row research-sell-link-row">
        <span><strong>Sell Signals vs Holding:</strong> ${_perfEsc(rateTxt)}${_perfEsc(avgTxt)}${_perfEsc(impTxt)}</span>
        <button type="button" class="glow-btn outline mini" data-open-sell-signals-portfolio="1">Open Sell vs Holding in Portfolio →</button>
    </div>`;
}

async function refreshAll(opts = {}) {
    const force = Boolean(opts.force);
    const now = Date.now();
    if (!force && (_perfState.fetchInFlight || (_perfState.lastFetchMs > 0 && (now - _perfState.lastFetchMs) < 15000))) {
        return;
    }
    _perfState.fetchInFlight = true;
    try {
        await Promise.all([fetchPortfolioPerformance(), fetchSellSignalEvaluation()]);
        _perfState.lastFetchMs = Date.now();
    } finally {
        _perfState.fetchInFlight = false;
    }
}

// ── DOM Event Wiring ─────────────────────────────────────────────────────────

function _showPerfTooltip(ev, colEl) {
    const tip = document.getElementById('perf-chart-tooltip');
    const data = _perfState.perfData;
    if (!tip || !data || !Array.isArray(data.days)) return;
    const idx = Number(colEl.dataset.perfIdx);
    const d = data.days[idx];
    if (!d) return;
    const ccy = _perfState.currency;
    const eqKey = ccy === 'EUR' ? 'total_equity_eur' : 'total_equity_usd';
    const pnlKey = ccy === 'EUR' ? 'daily_pnl_eur' : 'daily_pnl_usd';
    const cfKey = ccy === 'EUR' ? 'external_cash_flow_eur' : 'external_cash_flow_usd';
    const cfVal = _perfNum(d[cfKey]);

    const crosshair = document.getElementById('perf-crosshair');
    if (crosshair) {
        const x = Number(colEl.getAttribute('x')) + Number(colEl.getAttribute('width')) / 2;
        crosshair.setAttribute('x1', String(x));
        crosshair.setAttribute('x2', String(x));
        crosshair.setAttribute('visibility', 'visible');
    }

    tip.hidden = false;
    tip.innerHTML = `
        <div class="perf-tip-date">${_perfEsc(d.session_date)} <span class="text-muted">(${_perfEsc(d.is_live_today ? 'Live' : d.source)})</span></div>
        <div>Equity: <strong>${_perfMoney(d[eqKey], ccy)}</strong></div>
        <div>Daily P&amp;L: <strong class="${_perfCls(d[pnlKey])}">${_perfSignedMoney(d[pnlKey], ccy)} (${_perfSignedPct(d.daily_return_pct)})</strong></div>
        <div>Period TWR: <strong class="${_perfCls(d.period_twr_pct)}">${_perfSignedPct(d.period_twr_pct)}</strong>${d.spy_period_return_pct != null ? ` · SPY ${_perfSignedPct(d.spy_period_return_pct)}` : ''}</div>
        ${cfVal && Math.abs(cfVal) >= 0.01 ? `<div class="text-muted">External flow: ${_perfSignedMoney(cfVal, ccy)}</div>` : ''}
    `;
}

(function _bindPortfolioPerformanceDom() {
    document.addEventListener('click', (ev) => {
        const t = ev.target;
        if (!t || !t.closest) return;

        const rangeBtn = t.closest('#portfolio-performance-card [data-perf-range]');
        if (rangeBtn) {
            fetchPortfolioPerformance(rangeBtn.dataset.perfRange);
            return;
        }
        const ccyBtn = t.closest('#portfolio-performance-card [data-perf-ccy]');
        if (ccyBtn) {
            _perfState.currency = ccyBtn.dataset.perfCcy === 'EUR' ? 'EUR' : 'USD';
            renderPortfolioPerformance(_perfState.perfData);
            return;
        }
        if (t.closest('#perf-refresh-btn')) {
            refreshPortfolioPerformance();
            return;
        }
        const toggleBtn = t.closest('[data-perf-toggle]');
        if (toggleBtn) {
            const dt = toggleBtn.dataset.perfToggle;
            if (_perfState.expandedDates.has(dt)) _perfState.expandedDates.delete(dt);
            else _perfState.expandedDates.add(dt);
            renderPortfolioPerformance(_perfState.perfData);
            return;
        }
        const cfDel = t.closest('.perf-cf-del-btn');
        if (cfDel) {
            deleteCashFlow(cfDel.dataset.flowId);
            return;
        }
        const srcBtn = t.closest('#sell-signals-card [data-sell-source]');
        if (srcBtn) {
            fetchSellSignalEvaluation({ source: srcBtn.dataset.sellSource });
            return;
        }
        const horBtn = t.closest('#sell-signals-card [data-sell-horizon]');
        if (horBtn) {
            _perfState.sellHorizon = horBtn.dataset.sellHorizon;
            if (_perfState.sellData && _perfState.sellData.by_horizon && _perfState.sellData.by_horizon[_perfState.sellHorizon]) {
                renderSellSignalEvaluation(_perfState.sellData);
            } else {
                fetchSellSignalEvaluation({ horizon: _perfState.sellHorizon });
            }
            return;
        }
        const sortBtn = t.closest('#sell-signals-table thead button[data-sell-sort]');
        if (sortBtn) {
            _sortSellSignalsTable(sortBtn);
            return;
        }
        const jumpBtn = t.closest('[data-open-sell-signals-portfolio]');
        if (jumpBtn) {
            if (typeof setWorkspaceView === 'function') setWorkspaceView('portfolio');
            const target = document.getElementById('sell-signals-card');
            if (target && typeof target.scrollIntoView === 'function') target.scrollIntoView({ block: 'start' });
        }
    });

    document.addEventListener('change', (ev) => {
        const t = ev.target;
        if (!t) return;
        if (t.id === 'perf-spy-toggle') {
            _perfState.showSpy = Boolean(t.checked);
            renderPortfolioPerformance(_perfState.perfData);
        }
    });

    document.addEventListener('input', (ev) => {
        const t = ev.target;
        if (t && t.id === 'sell-signals-filter') {
            _perfState.sellTickerFilter = t.value || '';
            renderSellSignalEvaluation(_perfState.sellData);
        }
    });

    document.addEventListener('submit', (ev) => {
        if (ev.target && ev.target.id === 'perf-cash-flow-form') {
            submitCashFlow(ev);
        }
    });

    document.addEventListener('mousemove', (ev) => {
        const col = ev.target && ev.target.closest ? ev.target.closest('.perf-hit-col') : null;
        if (col) {
            _showPerfTooltip(ev, col);
        } else {
            const tip = document.getElementById('perf-chart-tooltip');
            const host = document.getElementById('perf-chart-host');
            if (tip && host && !host.contains(ev.target)) {
                tip.hidden = true;
                const crosshair = document.getElementById('perf-crosshair');
                if (crosshair) crosshair.setAttribute('visibility', 'hidden');
            }
        }
    });
})();

window.fetchPortfolioPerformance = fetchPortfolioPerformance;
window.renderPortfolioPerformance = renderPortfolioPerformance;
window.refreshPortfolioPerformance = refreshPortfolioPerformance;
window.submitCashFlow = submitCashFlow;
window.deleteCashFlow = deleteCashFlow;
window.fetchSellSignalEvaluation = fetchSellSignalEvaluation;
window.renderSellSignalEvaluation = renderSellSignalEvaluation;
window.renderResearchSellSignalsSummary = renderResearchSellSignalsSummary;

window.PortfolioPerformance = Object.freeze({
    fetchPortfolioPerformance,
    renderPortfolioPerformance,
    refreshPortfolioPerformance,
    submitCashFlow,
    deleteCashFlow,
    fetchSellSignalEvaluation,
    renderSellSignalEvaluation,
    renderResearchSellSignalsSummary,
    refreshAll,
});
