/*
 * Entry Opportunity Planner (Read-Only Advisory Dashboard Module — Phase 4.1)
 *
 * Renders GET /api/analytics/entry_planner?limit=25 in:
 *   - Research -> #research-entry-planner-card (companion card above Waiting-Buy Price Checks)
 *   - Portfolio -> #portfolio-entry-planner-summary (conditional cross-link when >= 1 candidate)
 *
 * Strictly presentation-only:
 *   - Never places orders, arms alerts, stages proposals, or mixes with Decision Backtest hit rate.
 *   - Setup state and orthogonal gate overlay remain strictly distinct.
 *   - Collapses to a compact 1-line empty state when zero candidates exist.
 */
(function () {
    'use strict';

    const ENDPOINT = '/api/analytics/entry_planner?limit=25';
    const FETCH_THROTTLE_MS = 60000;

    const STATE_ORDER = [
        'TRIGGER_CONFIRMED',
        'TRIGGER_REACHED_UNCONFIRMED',
        'TRIGGER_NOT_REACHED',
        'POTENTIALLY_STALE',
        'INVALIDATED',
        'DATA_INSUFFICIENT_OR_STALE',
    ];

    const STATE_META = Object.freeze({
        TRIGGER_CONFIRMED: Object.freeze({
            label: 'Trigger confirmed',
            glyph: '◎',
            cls: 'eop-st-confirmed',
            detail: 'Stated price condition was confirmed without structural invalidation or staleness. Not an order, fill, or automatic buy — live re-verification is still required.',
        }),
        TRIGGER_REACHED_UNCONFIRMED: Object.freeze({
            label: 'Awaiting close',
            glyph: '◐',
            cls: 'eop-st-awaiting',
            detail: 'Price touched the stated condition, but confirmation is still open (intraday close pending, extended-hours session, or market closed).',
        }),
        TRIGGER_NOT_REACHED: Object.freeze({
            label: 'Not reached',
            glyph: '◷',
            cls: 'eop-st-not-reached',
            detail: 'The watch window is open and current price has not yet reached the stated condition.',
        }),
        POTENTIALLY_STALE: Object.freeze({
            label: 'Stale',
            glyph: '⧗',
            cls: 'eop-st-stale',
            detail: 'Setup context has drifted, passed the 20-session window, exceeded stated cap/target, failed friction hurdle, or shifted regime.',
        }),
        INVALIDATED: Object.freeze({
            label: 'Invalidated',
            glyph: '✕',
            cls: 'eop-st-invalidated',
            detail: 'Structurally invalidated by a stop breach or a newer defensive/avoid call. Not a realised trading loss.',
        }),
        DATA_INSUFFICIENT_OR_STALE: Object.freeze({
            label: 'Data unavailable',
            glyph: '◌',
            cls: 'eop-st-unavailable',
            detail: 'Live quote, price history, or split basis is unavailable or unresolvable — evaluation fails closed.',
        }),
    });

    const ADVISORY_LABEL = Object.freeze({
        STOP_LEVEL_CROSSED_BEFORE_REACH: '⚠ Below stop pre-reach',
        SLIPPED_BACK_BELOW_TRIGGER: '↓ Slipped below trigger',
        BELOW_VWAP_ENH_87: 'Below VWAP',
        ALREADY_ENTERED_IN_JOURNAL: 'Entered in journal',
        MARKET_CLOSED_REFERENCE: 'Market closed · ref',
    });

    const QUOTE_MODE_META = Object.freeze({
        LIVE_RTH: Object.freeze({ label: 'Live RTH', cls: 'eop-q-live' }),
        EXTENDED_HOURS: Object.freeze({ label: 'Extended hours', cls: 'eop-q-ext' }),
        MARKET_CLOSED_REFERENCE: Object.freeze({ label: 'Market closed · last close', cls: 'eop-q-closed' }),
        UNAVAILABLE: Object.freeze({ label: 'Quotes unavailable', cls: 'eop-q-unavail' }),
    });

    const FRIENDLY_RULE = Object.freeze({
        ENH_72: 'Volatility / VIX gate',
        MANDATE_48: 'SPY short-gamma gate',
        ENH_47: 'Macro event shield',
        ENH_259: 'Macro watch cap',
        ENH_117: 'SEC dilution check',
        ENH_119: 'Stop-distance check',
        GATE_LIQ_01: 'VWAP extension limit',
        'A-3': 'Rates & credit stress',
        SIZE_CAP: 'Buy size cap',
    });

    function _eopFriendlyRule(raw) {
        const key = String(raw || '').trim();
        if (!key) return 'Entry rule';
        if (FRIENDLY_RULE[key]) return FRIENDLY_RULE[key];
        if (/\b(?:ENH|MANDATE)_[A-Z0-9_]+/i.test(key)) return 'Risk rule gate';
        return key;
    }

    function _eopFriendlyReason(code) {
        const raw = String(code || '').trim();
        if (raw === 'STOP_DISTANCE_EXCEEDS_ENH_119') return 'STOP_DISTANCE_WIDE';
        if (raw === 'OFF_HOURS_PRINT_NORDEA_BLACKOUT') return 'OFF_HOURS_BLACKOUT';
        return raw.replace(/\b(?:ENH|MANDATE)_[A-Z0-9_]+/gi, 'RULE');
    }

    const _eopState = {
        data: null,
        loading: false,
        error: null,
        reqSeq: 0,
        lastFetchMs: 0,
        stateFilter: 'ALL',
        searchQuery: '',
    };

    function _eopEsc(value) {
        return String(value ?? '')
            .replace(/&/g, '&amp;')
            .replace(/</g, '&lt;')
            .replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;')
            .replace(/'/g, '&#39;');
    }

    function _eopSetClass(el, cls, active) {
        if (!el || !el.classList) return;
        if (active) el.classList.add(cls);
        else el.classList.remove(cls);
    }

    function _eopSetText(id, text) {
        const el = document.getElementById(id);
        if (el) el.textContent = text;
    }

    function _eopNum(value) {
        if (value === null || value === undefined || value === '' || typeof value === 'boolean') return null;
        const n = Number(value);
        return Number.isFinite(n) ? n : null;
    }

    function _eopMoney(value, ccy = 'USD') {
        const n = _eopNum(value);
        if (n === null) return '—';
        const sym = ccy === 'EUR' ? '€' : '$';
        return `${sym}${n.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: n < 10 ? 4 : 2 })}`;
    }

    function _eopSignedPct(value, digits = 2, withGlyph = true) {
        const n = _eopNum(value);
        if (n === null) return '—';
        const abs = Math.abs(n).toFixed(digits);
        if (n > 0) return `${withGlyph ? '▲ ' : ''}+${abs}%`;
        if (n < 0) return `${withGlyph ? '▼ ' : ''}−${abs}%`;
        return '0.00%';
    }

    function _eopPctClass(value) {
        const n = _eopNum(value);
        if (n === null || n === 0) return 'text-muted';
        return n > 0 ? 'text-green' : 'text-red';
    }

    function _eopFriendlyRegime(raw) {
        const r = String(raw || '').toUpperCase();
        const map = {
            BULL_QUIET: 'Bullish · Quiet',
            BULL_VOLATILE: 'Bullish · Volatile',
            BEAR_QUIET: 'Bearish · Quiet',
            BEAR_VOLATILE: 'Bearish · Volatile',
            NEUTRAL: 'Neutral',
        };
        return map[r] || (raw ? String(raw) : 'Unavailable');
    }

    const UNCHECKED_RULE = Object.freeze({
        ENH_72: 'Volatility veto',
        MANDATE_48: 'SPY gamma veto',
        'A-3': 'Rates & credit cap',
    });

    // Plain names of the buy rules the backend could not evaluate. No list means nothing was confirmed as checked.
    function _eopUncheckedNames(list) {
        if (!Array.isArray(list)) return ['Entry rules'];
        return list.map((g) => UNCHECKED_RULE[g && typeof g === 'object' ? g.rule_id : g] || 'Another entry rule');
    }

    function _eopUncheckedChips(list) {
        return _eopUncheckedNames(list).map((name, i) => {
            const g = Array.isArray(list) ? list[i] : null;
            const missing = g && Array.isArray(g.missing_inputs) ? g.missing_inputs.join(' and ') : '';
            return `<span class="eop-ctx-chip is-capped">? ${_eopEsc(name)} not checked (${_eopEsc(missing || 'data')} unavailable)</span>`;
        }).join('');
    }

    function _eopGateBadge(overlay) {
        const g = overlay && typeof overlay === 'object' ? overlay : {};
        const st = g.status || 'CLEAR';
        if (st === 'BLOCKED_BY_GATE') {
            return '<span class="eop-gate-badge eop-gate-blocked" title="Active execution/risk gate blocks immediate entry">⊘ Gate blocked</span>';
        }
        if (st === 'CAPPED') {
            const cap = _eopNum(g.size_cap);
            const pctTxt = cap !== null ? `${Math.round(cap * 100)}% cap` : 'Size cap';
            return `<span class="eop-gate-badge eop-gate-capped" title="Size cap active under current market/macro rules">⚠ ${_eopEsc(pctTxt)}</span>`;
        }
        const unchecked = _eopUncheckedNames(g.unchecked_gates);
        if (unchecked.length) {
            return `<span class="eop-gate-badge eop-gate-capped" title="No active gate found, but not checked because data is unavailable: ${_eopEsc(unchecked.join(', '))}">? Rules not fully checked</span>`;
        }
        return '<span class="eop-gate-badge eop-gate-clear" title="No active global or cached ticker entry gate">✓ Rules clear</span>';
    }

    function _eopStateBadge(state) {
        const meta = STATE_META[state] || {
            label: String(state || 'Unknown'),
            glyph: '?',
            cls: 'eop-st-unavailable',
        };
        return `<span class="eop-state-badge ${_eopEsc(meta.cls)}" title="${_eopEsc(state || '')}">${_eopEsc(meta.glyph)} ${_eopEsc(meta.label)}</span>`;
    }

    function _eopRenderCandidateCard(c) {
        const lv = (c.adjusted_levels && typeof c.adjusted_levels === 'object') ? c.adjusted_levels : {};
        const rawLv = (c.raw_levels && typeof c.raw_levels === 'object') ? c.raw_levels : {};
        const q = (c.live_quote && typeof c.live_quote === 'object') ? c.live_quote : {};
        const drift = (c.drift && typeof c.drift === 'object') ? c.drift : {};
        const rr = (c.risk_reward && typeof c.risk_reward === 'object') ? c.risk_reward : {};
        const gate = (c.gate_overlay && typeof c.gate_overlay === 'object') ? c.gate_overlay : {};
        const pf = (c.portfolio_context && typeof c.portfolio_context === 'object') ? c.portfolio_context : {};
        const rd = (c.regime_diff && typeof c.regime_diff === 'object') ? c.regime_diff : {};
        const adv = Array.isArray(c.advisory_warnings) ? c.advisory_warnings : [];
        const reasons = Array.isArray(c.reason_codes) ? c.reason_codes : [];

        const spotVal = _eopNum(q.price);
        const qTag = c.quote_mode === 'LIVE_RTH'
            ? '<span class="eop-inline-tag eop-q-live">live</span>'
            : (c.quote_mode === 'MARKET_CLOSED_REFERENCE'
                ? '<span class="eop-inline-tag eop-q-closed">close</span>'
                : (c.quote_mode === 'EXTENDED_HOURS'
                    ? '<span class="eop-inline-tag eop-q-ext">ext hrs</span>'
                    : '<span class="eop-inline-tag eop-q-unavail">unavailable</span>'));

        const driftParts = [];
        if (drift.vs_call && drift.vs_call.delta_pct != null) driftParts.push(`vs Call ${_eopSignedPct(drift.vs_call.delta_pct, 1, false)}`);
        if (drift.vs_trigger && drift.vs_trigger.delta_pct != null) driftParts.push(`vs Trigger ${_eopSignedPct(drift.vs_trigger.delta_pct, 1, false)}`);
        else if (drift.vs_limit && drift.vs_limit.delta_pct != null) driftParts.push(`vs Limit ${_eopSignedPct(drift.vs_limit.delta_pct, 1, false)}`);
        if (drift.vs_reached && drift.vs_reached.delta_pct != null) driftParts.push(`vs Reach ${_eopSignedPct(drift.vs_reached.delta_pct, 1, false)}`);
        const capWarn = drift.cap_applies === true && drift.cap_breached === true && drift.cap_price != null
            ? `<span class="eop-chip-warn">⚠ Above max ${_eopMoney(drift.cap_price)}</span>`
            : '';

        let stopMain = '<span class="text-muted">No stop stated</span>';
        let stopSub = 'Downside unavailable';
        if (lv.stop != null) {
            const riskPct = _eopNum(rr.risk_pct);
            if (rr.rr_status === 'STOP_BREACHED') {
                stopMain = `<span class="text-red">✕ Below stop</span>`;
                stopSub = `Stop ${_eopMoney(lv.stop)}`;
            } else if (riskPct !== null) {
                stopMain = `<span class="${riskPct > 0 ? 'text-red' : 'text-muted'}">▼ −${Math.abs(riskPct).toFixed(2)}%</span>`;
                const atrTxt = rr.stop_atr_mult != null ? ` · ${rr.stop_atr_mult}× ATR` : '';
                stopSub = `Stop ${_eopMoney(lv.stop)}${atrTxt}`;
            } else {
                stopMain = '<span class="text-muted">Stop stated</span>';
                stopSub = `Stop ${_eopMoney(lv.stop)}`;
            }
        } else if (rawLv.stop != null) {
            stopMain = '<span class="text-muted">Stop not compared</span>';
            stopSub = 'Price basis unavailable';
        }

        let upsideMain = '<span class="text-muted">No target stated</span>';
        let upsideSub = 'R:R unavailable';
        if (rr.rr_status === 'NO_TARGET_STATED') {
            upsideMain = '<span class="text-muted">No target stated</span>';
            upsideSub = 'R:R not calculated';
        } else if (rr.rr_status === 'TARGET_ALREADY_EXCEEDED') {
            upsideMain = '<span class="eop-amber">Target reached</span>';
            upsideSub = `T1 ${_eopMoney(lv.target)} exceeded`;
        } else if (lv.target != null && rr.reward_pct != null) {
            const rewPct = _eopNum(rr.reward_pct);
            upsideMain = `<span class="${_eopPctClass(rewPct)}">${_eopSignedPct(rewPct)}</span>`;
            if (rr.rr_curr != null) {
                const netTxt = rr.rr_net != null ? ` · net ${rr.rr_net}×` : '';
                const origTxt = rr.rr_orig != null ? ` (was ${rr.rr_orig}×)` : '';
                upsideSub = `T1 ${_eopMoney(lv.target)} · R:R ${rr.rr_curr}×${netTxt}${origTxt}`;
            } else {
                upsideSub = `T1 ${_eopMoney(lv.target)} · ${rr.rr_status === 'NO_STOP_STATED' ? 'no stop' : 'R:R unavailable'}`;
            }
        } else if (lv.target == null && rawLv.target != null) {
            upsideMain = '<span class="text-muted">Target not compared</span>';
            upsideSub = 'Price basis unavailable';
        } else if (spotVal === null) {
            upsideMain = '<span class="text-muted">—</span>';
            upsideSub = lv.target != null ? `T1 ${_eopMoney(lv.target)}` : 'No target stated';
        }

        const holdTxt = pf.held
            ? `Held ${pf.weight_pct != null ? `${pf.weight_pct}%` : 'position'}`
            : 'Not held';
        const secTxt = pf.sector
            ? ` · ${pf.sector}${pf.sector_weight_pct != null ? ` (${pf.sector_weight_pct}%)` : ''}`
            : '';
        const mertonTxt = pf.merton_display_limit_pct != null
            ? `Display limit ${pf.merton_display_limit_pct}%`
            : 'Display limit unavailable';
        const propChip = pf.pending_proposal ? '<span class="eop-chip-info">Pending proposal</span>' : '';

        const advChips = adv
            .filter((code) => Boolean(ADVISORY_LABEL[code]))
            .map((code) => `<span class="eop-adv-chip">${_eopEsc(ADVISORY_LABEL[code])}</span>`)
            .join('');

        const activeGatesHtml = Array.isArray(gate.active_gates) && gate.active_gates.length
            ? `<ul class="eop-audit-list">${gate.active_gates.map((g) => `<li><strong>${_eopEsc(_eopFriendlyRule(g.rule_id))} (${_eopEsc(g.severity)}):</strong> ${_eopEsc(_stripRuleIds(g.reason))}</li>`).join('')}</ul>`
            : '<p class="eop-audit-copy text-muted">No active blocking or capping gates reported.</p>';
        const unchecked = _eopUncheckedNames(gate.unchecked_gates);
        const uncheckedHtml = unchecked.length
            ? `<p class="wb-detail-warn">Not checked, because data is unavailable: ${_eopEsc(unchecked.join(', '))}.</p>`
            : '';

        const splitTxt = c.split_factor == null
            ? 'Not checked (price history or split basis unavailable)'
            : (Number(c.split_factor) !== 1
                ? `Split factor ÷${_eopEsc(String(c.split_factor))} applied (raw trigger ${_eopEsc(_eopMoney(rawLv.trigger))})`
                : 'No post-call split detected (1.0000×)');

        const ageChip = c.age_calendar_days != null
            ? `<span class="eop-age-chip">${_eopEsc(String(c.age_calendar_days))}d ago</span>`
            : '';

        const frictionTxt = rr.friction_round_trip_pct != null
            ? `${rr.friction_round_trip_pct}% round-trip floor${rr.breakeven_price_usd != null ? ` · breakeven ${_eopMoney(rr.breakeven_price_usd)}` : ''}`
            : '—';

        const stateMeta = STATE_META[c.planner_state] || {};

        return `<article class="eop-candidate" data-eop-ticker="${_eopEsc(c.ticker)}" data-eop-state="${_eopEsc(c.planner_state)}">
            <header class="eop-cand-header">
                <div class="eop-cand-id">
                    <strong class="eop-cand-ticker">${_eopEsc(c.ticker || '—')}</strong>
                    <span class="wb-action-tag">${_eopEsc(c.action || '')}</span>
                    <span class="eop-cand-date">Call ${_eopEsc(c.decided_date || '—')}</span>
                    ${ageChip}
                    ${c.needs_close ? '<span class="wb-inline-tag">Close req.</span>' : ''}
                </div>
                <div class="eop-cand-badges">
                    ${_eopStateBadge(c.planner_state)}
                    ${_eopGateBadge(gate)}
                </div>
            </header>
            <p class="eop-cand-summary">${_eopEsc(c.plain_summary || stateMeta.detail || '')}</p>
            ${advChips ? `<div class="eop-adv-row">${advChips}</div>` : ''}
            <div class="eop-metrics-grid">
                <div class="eop-metric">
                    <span class="eop-metric-label">Live spot &amp; drift</span>
                    <strong class="eop-metric-main">${spotVal !== null ? _eopEsc(_eopMoney(spotVal)) : '—'} ${qTag}</strong>
                    <span class="eop-metric-sub">${_eopEsc(driftParts.length ? driftParts.join(' · ') : 'No anchor delta')}</span>
                    ${capWarn}
                </div>
                <div class="eop-metric">
                    <span class="eop-metric-label">Downside to stop</span>
                    <strong class="eop-metric-main">${stopMain}</strong>
                    <span class="eop-metric-sub">${_eopEsc(stopSub)}</span>
                </div>
                <div class="eop-metric">
                    <span class="eop-metric-label">Upside &amp; R:R (stated T1)</span>
                    <strong class="eop-metric-main">${upsideMain}</strong>
                    <span class="eop-metric-sub">${_eopEsc(upsideSub)}</span>
                </div>
                <div class="eop-metric">
                    <span class="eop-metric-label">Portfolio &amp; rules</span>
                    <strong class="eop-metric-main">${_eopEsc(holdTxt)}</strong>
                    <span class="eop-metric-sub">${_eopEsc(`${mertonTxt}${secTxt}`)}</span>
                    ${propChip}
                </div>
            </div>
            <details class="eop-details">
                <summary>Audit trace, original levels &amp; gate details</summary>
                <div class="eop-audit-grid">
                    <div>
                        <div class="wb-detail-heading">Setup provenance</div>
                        <div class="wb-kv-list">
                            <div><span class="wb-kv-label">Plan key</span><span class="wb-kv-val wb-mono">${_eopEsc(c.plan_key || '—')}</span></div>
                            <div><span class="wb-kv-label">Condition</span><span class="wb-kv-val">${_eopEsc(c.price_condition || '—')} (${_eopEsc(c.trigger_op || 'no op')})</span></div>
                            <div><span class="wb-kv-label">Waiting-buy outcome</span><span class="wb-kv-val">${_eopEsc(c.waiting_buy_outcome || '—')}</span></div>
                            <div><span class="wb-kv-label">Reached (split-adj)</span><span class="wb-kv-val">${c.reached_price_adj != null ? _eopEsc(_eopMoney(c.reached_price_adj)) : '—'}${c.resolved_date ? ` (${_eopEsc(c.resolved_date)})` : ''}</span></div>
                            <div><span class="wb-kv-label">Split basis</span><span class="wb-kv-val">${splitTxt}</span></div>
                            <div><span class="wb-kv-label">Reason codes</span><span class="wb-kv-val wb-mono">${_eopEsc(reasons.length ? reasons.map(_eopFriendlyReason).join(', ') : '—')}</span></div>
                        </div>
                    </div>
                    <div>
                        <div class="wb-detail-heading">Market, friction &amp; regime diff</div>
                        <div class="wb-kv-list">
                            <div><span class="wb-kv-label">Quote source</span><span class="wb-kv-val">${_eopEsc(q.price_source || '—')} · ${_eopEsc(q.freshness || '—')}</span></div>
                            <div><span class="wb-kv-label">Quote timestamp</span><span class="wb-kv-val wb-mono">${_eopEsc(q.observation_time || '—')}</span></div>
                            <div><span class="wb-kv-label">Regime</span><span class="wb-kv-val">${_eopEsc(rd.decision_regime || '—')} → ${_eopEsc(rd.current_regime || '—')}</span></div>
                            <div><span class="wb-kv-label">VIX</span><span class="wb-kv-val">${rd.decision_vix != null ? _eopEsc(String(rd.decision_vix)) : '—'} → ${rd.current_vix != null ? _eopEsc(String(rd.current_vix)) : '—'}</span></div>
                            <div><span class="wb-kv-label">Nordea friction</span><span class="wb-kv-val">${_eopEsc(frictionTxt)}</span></div>
                            <div><span class="wb-kv-label">SEC dilution cache</span><span class="wb-kv-val">${_eopEsc(gate.sec_dilution_status || 'UNCHECKED_NOT_CACHED')}</span></div>
                        </div>
                        ${gate.exemption_check_required ? '<p class="wb-detail-warn">Exemption check required: price checks cannot verify biotech/8-K catalyst exemptions automatically.</p>' : ''}
                    </div>
                    <div>
                        <div class="wb-detail-heading">Active entry gates</div>
                        ${activeGatesHtml}
                        ${uncheckedHtml}
                        <p class="wb-detail-footnote">Hypothetical post-trigger analysis only — never places orders, arms alerts, or enters the Decision Backtest hit rate. Implied spread: ${_eopEsc(gate.implied_spread_status || 'UNAVAILABLE')}.</p>
                        <button type="button" class="glow-btn outline mini eop-jump-wb-btn" data-eop-scroll-wb="1">Inspect in Waiting-Buy history ↓</button>
                    </div>
                </div>
            </details>
        </article>`;
    }

    function renderPortfolioEntryPlannerSummary(data) {
        const host = document.getElementById('portfolio-entry-planner-summary');
        if (!host) return;
        const total = Number(data && data.summary ? data.summary.total_candidates : 0) || 0;
        if (!data || total <= 0) {
            host.innerHTML = '';
            return;
        }
        const by = (data.summary && data.summary.by_state) || {};
        const confirmed = Number(by.TRIGGER_CONFIRMED) || 0;
        const blocked = Number(data.summary.blocked_by_gate_count) || 0;
        const blkTxt = blocked > 0 ? ` · ${blocked} gate-blocked` : '';
        host.innerHTML = `<div class="quant-bt-summary-row wb-cross-link-row">
            <span><strong>Entry review (read-only):</strong> ${total} candidate${total === 1 ? '' : 's'} · ${confirmed} confirmed${_eopEsc(blkTxt)}</span>
            <button type="button" class="glow-btn outline mini" data-open-entry-planner-research="1">Open Entry Planner →</button>
        </div>`;
    }

    function renderEntryPlanner(data) {
        const card = document.getElementById('research-entry-planner-card');
        const body = document.getElementById('eop-body');
        const feedback = document.getElementById('eop-feedback');
        const metaEl = document.getElementById('eop-meta');
        const refreshBtn = document.getElementById('eop-refresh-btn');
        if (!card || !body) return;

        _eopSetClass(card, 'is-empty', false);
        card.setAttribute('aria-busy', _eopState.loading ? 'true' : 'false');
        if (refreshBtn) {
            refreshBtn.disabled = _eopState.loading;
            refreshBtn.textContent = _eopState.loading ? 'Loading…' : '↻ Refresh';
        }

        const hasData = Boolean(data && data.summary && Array.isArray(data.candidates));
        const err = _eopState.error;

        if (feedback) {
            if (err && hasData) {
                feedback.innerHTML = `<div class="quant-error-banner wb-error-banner" role="alert">
                    <span>Refresh failed (${_eopEsc(err)}) — showing last loaded snapshot.</span>
                    <button type="button" class="glow-btn outline mini" data-eop-retry="1">↻ Retry</button>
                </div>`;
            } else if (err && !hasData) {
                feedback.innerHTML = `<div class="quant-error-state wb-error-banner" role="alert">
                    <span>Entry Opportunity Planner temporarily unavailable (${_eopEsc(err)}). No values fabricated.</span>
                    <button type="button" class="glow-btn outline mini" data-eop-retry="1">↻ Retry</button>
                </div>`;
            } else {
                feedback.innerHTML = '';
            }
        }

        if (metaEl) {
            const qMode = hasData ? (QUOTE_MODE_META[data.quote_mode] || QUOTE_MODE_META.UNAVAILABLE) : null;
            const staleTxt = (err && hasData) ? ' · Stale' : '';
            metaEl.textContent = hasData
                ? `${qMode.label}${staleTxt}`
                : (_eopState.loading ? 'Loading…' : 'Unavailable');
            _eopSetClass(metaEl, 'is-stale', Boolean(err && hasData));
        }

        if (!hasData) {
            _eopSetClass(card, 'is-empty', true);
            renderPortfolioEntryPlannerSummary(null);
            if (_eopState.loading) {
                body.innerHTML = '<div class="eop-empty-line">Loading live entry opportunity review…</div>';
            } else if (err) {
                body.innerHTML = `<div class="eop-empty-line text-muted">Entry Opportunity Planner unavailable (${_eopEsc(err)}).</div>`;
            } else {
                body.innerHTML = '<div class="eop-empty-line text-muted">Entry Opportunity Planner has not loaded yet.</div>';
            }
            return;
        }

        const totalCandidates = Number(data.summary.total_candidates) || 0;
        renderPortfolioEntryPlannerSummary(data);

        // Compact 1-line collapsed empty state when zero active candidates exist
        if (totalCandidates === 0 || data.candidates.length === 0) {
            _eopSetClass(card, 'is-empty', true);
            const ctx = data.context || {};
            const regTxt = _eopFriendlyRegime(ctx.regime);
            const unchecked = _eopUncheckedNames(ctx.unchecked_gates);
            body.innerHTML = `<div class="eop-empty-line">No conditional buy setups awaiting entry review yet · Live regime: <strong>${_eopEsc(regTxt)}</strong> · ${unchecked.length ? `Not checked (data unavailable): ${_eopEsc(unchecked.join(', '))} · ` : ''}New waiting buys appear here once logged by the Council.</div>`;
            return;
        }

        const ctx = data.context || {};
        const by = data.summary.by_state || {};
        const countOf = (k) => Number(by[k] || 0) || 0;
        const confirmed = countOf('TRIGGER_CONFIRMED');
        const waitingGrp = countOf('TRIGGER_REACHED_UNCONFIRMED') + countOf('TRIGGER_NOT_REACHED');
        const cautionGrp = data.candidates.filter(
            (c) => c.planner_state === 'POTENTIALLY_STALE'
                || c.planner_state === 'INVALIDATED'
                || (c.gate_overlay && c.gate_overlay.status === 'BLOCKED_BY_GATE')
        ).length;
        const unavail = countOf('DATA_INSUFFICIENT_OR_STALE');

        const cashEur = _eopNum(ctx.unallocated_cash_eur);
        const cashUsd = _eopNum(ctx.unallocated_cash_usd);
        const cashTxt = cashEur !== null
            ? `${_eopMoney(cashEur, 'EUR')}${cashUsd !== null ? ` (${_eopMoney(cashUsd, 'USD')})` : ''}`
            : 'Cash unavailable';

        const nbl = ctx.new_buy_limits || {};
        const blkCnt = Number(ctx.blocking_veto_count) || 0;
        const capNum = _eopNum(nbl.size_cap);
        const uncheckedChips = _eopUncheckedChips(ctx.unchecked_gates);
        const ruleChip = blkCnt > 0
            ? `<span class="eop-ctx-chip is-blocked">⊘ ${blkCnt} hard buy veto${blkCnt === 1 ? '' : 'es'} active</span>`
            : (capNum !== null && capNum < 1
                ? `<span class="eop-ctx-chip is-capped">⚠ New buys capped at ${Math.round(capNum * 100)}% (${_eopEsc(_eopFriendlyRule(nbl.binding_rule || 'cap'))})</span>`
                : (uncheckedChips ? '' : '<span class="eop-ctx-chip is-clear">✓ No global buy veto</span>'));

        const closedNote = data.quote_mode === 'MARKET_CLOSED_REFERENCE'
            ? '<div class="quant-bt-caution eop-closed-banner" role="note">Market closed — drift and R:R use last close reference prices and never confirm a live intraday trigger.</div>'
            : '';

        const activeFilter = _eopState.stateFilter || 'ALL';
        const makePill = (key, label, cnt) => {
            const act = activeFilter === key;
            const zCls = (key !== 'ALL' && cnt === 0) ? ' is-zero' : '';
            return `<button type="button" class="table-view-btn wb-pill${act ? ' active' : ''}${zCls}" data-eop-filter="${_eopEsc(key)}" aria-pressed="${act ? 'true' : 'false'}">${_eopEsc(label)} <span class="wb-pill-count">(${cnt})</span></button>`;
        };
        const pillsHtml = makePill('ALL', 'All', data.candidates.length)
            + STATE_ORDER.map((k) => makePill(k, STATE_META[k].label, countOf(k))).join('');

        const q = (_eopState.searchQuery || '').trim().toLowerCase();
        const filtered = data.candidates.filter((c) => {
            if (activeFilter !== 'ALL' && c.planner_state !== activeFilter) return false;
            if (!q) return true;
            const stLbl = (STATE_META[c.planner_state] || {}).label || '';
            const hay = [c.ticker, c.action, c.planner_state, stLbl, (c.reason_codes || []).join(' '), c.plain_summary || ''].join(' ').toLowerCase();
            return hay.includes(q);
        });

        const hasFilter = activeFilter !== 'ALL' || q.length > 0;
        const cardsHtml = filtered.length
            ? filtered.map(_eopRenderCandidateCard).join('')
            : `<div class="empty-msg">No candidates match the active filter. <button type="button" class="glow-btn outline mini wb-inline-clear" data-eop-clear="1">Clear filters</button></div>`;

        body.innerHTML = `${closedNote}
            <div class="eop-context-bar">
                <span class="eop-ctx-chip">Regime: <strong>${_eopEsc(_eopFriendlyRegime(ctx.regime))}</strong>${ctx.vix != null ? ` (VIX ${_eopEsc(String(ctx.vix))})` : ' (VIX unavailable)'}</span>
                ${ruleChip}
                ${uncheckedChips}
                <span class="eop-ctx-chip">Unallocated cash: <strong>${_eopEsc(cashTxt)}</strong></span>
                <span class="eop-ctx-chip">Nordea L${_eopEsc(String(ctx.nordea_level || 1))} · ${_eopEsc(String(ctx.nordea_round_trip_pct ?? '—'))}% RT floor</span>
            </div>
            <div class="perf-kpi-strip eop-kpi-strip" aria-label="Entry opportunity summary">
                <div class="portfolio-kpi-item">
                    <span class="portfolio-kpi-label">Confirmed triggers</span>
                    <strong class="portfolio-kpi-main">${confirmed}</strong>
                    <span class="portfolio-kpi-sub">Ready for live re-check</span>
                </div>
                <div class="portfolio-kpi-item">
                    <span class="portfolio-kpi-label">Awaiting close / Watching</span>
                    <strong class="portfolio-kpi-main">${waitingGrp}</strong>
                    <span class="portfolio-kpi-sub">${countOf('TRIGGER_REACHED_UNCONFIRMED')} awaiting · ${countOf('TRIGGER_NOT_REACHED')} watching</span>
                </div>
                <div class="portfolio-kpi-item">
                    <span class="portfolio-kpi-label">Caution / Gate-blocked</span>
                    <strong class="portfolio-kpi-main${cautionGrp > 0 ? ' eop-amber' : ''}">${cautionGrp}</strong>
                    <span class="portfolio-kpi-sub">${countOf('POTENTIALLY_STALE')} stale · ${countOf('INVALIDATED')} invalidated · ${Number(data.summary.blocked_by_gate_count) || 0} blocked</span>
                </div>
                <div class="portfolio-kpi-item">
                    <span class="portfolio-kpi-label">Data unavailable</span>
                    <strong class="portfolio-kpi-main${unavail > 0 ? ' eop-amber' : ' text-muted'}">${unavail}</strong>
                    <span class="portfolio-kpi-sub">Fail-closed · never dropped</span>
                </div>
            </div>
            <div class="wb-filter-bar">
                <input type="search" id="eop-search-input" class="table-search-input wb-search-input" value="${_eopEsc(_eopState.searchQuery)}" placeholder="Filter ticker or reason…" aria-label="Filter entry candidates by ticker or reason">
                <span class="card-hint" aria-live="polite">Showing ${filtered.length} of ${data.candidates.length} candidates</span>
                ${hasFilter ? '<button type="button" id="eop-clear-filters-btn" class="glow-btn outline mini" data-eop-clear="1">Clear filters</button>' : ''}
            </div>
            <div id="eop-state-pills" class="table-view-toggle wb-outcome-pills" role="group" aria-label="Filter entry candidates by state">${pillsHtml}</div>
            <div class="eop-candidates-list">${cardsHtml}</div>`;
    }

    async function fetchEntryPlanner(opts = {}) {
        const force = Boolean(opts && opts.force);
        const now = Date.now();
        if (!force && _eopState.lastFetchMs > 0 && (now - _eopState.lastFetchMs) < FETCH_THROTTLE_MS && _eopState.data) {
            renderEntryPlanner(_eopState.data);
            return _eopState.data;
        }
        const seq = ++_eopState.reqSeq;
        _eopState.loading = true;
        _eopState.error = null;
        renderEntryPlanner(_eopState.data);

        try {
            const res = await fetch(ENDPOINT, { method: 'GET', headers: { Accept: 'application/json' } });
            if (seq !== _eopState.reqSeq) return _eopState.data;
            if (!res.ok) throw new Error(`HTTP ${res.status}`);
            const payload = await res.json();
            if (seq !== _eopState.reqSeq) return _eopState.data;
            if (!payload || typeof payload !== 'object' || !payload.summary) {
                throw new Error('Unexpected response format');
            }
            _eopState.data = payload;
            _eopState.error = null;
            _eopState.lastFetchMs = Date.now();
            return payload;
        } catch (err) {
            if (seq !== _eopState.reqSeq) return _eopState.data;
            _eopState.error = (err && err.message) ? String(err.message) : 'Request failed';
            return _eopState.data;
        } finally {
            if (seq === _eopState.reqSeq) {
                _eopState.loading = false;
                renderEntryPlanner(_eopState.data);
            }
        }
    }

    function refreshIfStale(opts = {}) {
        const force = Boolean(opts && opts.force);
        const now = Date.now();
        if (!force && (_eopState.loading || (_eopState.lastFetchMs > 0 && (now - _eopState.lastFetchMs) < FETCH_THROTTLE_MS))) {
            return Promise.resolve(_eopState.data);
        }
        return fetchEntryPlanner({ force });
    }

    function _eopGetState() {
        return {
            hasData: Boolean(_eopState.data),
            loading: _eopState.loading,
            error: _eopState.error,
            stateFilter: _eopState.stateFilter,
            searchQuery: _eopState.searchQuery,
        };
    }

    (function _bindEntryPlannerDom() {
        document.addEventListener('click', (ev) => {
            const t = ev.target;
            if (!t || !t.closest) return;
            if (t.closest('#eop-refresh-btn') || t.closest('[data-eop-retry]')) {
                fetchEntryPlanner({ force: true });
                return;
            }
            const pill = t.closest('#research-entry-planner-card [data-eop-filter]');
            if (pill) {
                _eopState.stateFilter = pill.dataset.eopFilter || 'ALL';
                renderEntryPlanner(_eopState.data);
                return;
            }
            if (t.closest('[data-eop-clear]')) {
                _eopState.stateFilter = 'ALL';
                _eopState.searchQuery = '';
                renderEntryPlanner(_eopState.data);
                return;
            }
            if (t.closest('[data-open-entry-planner-research]')) {
                if (typeof setWorkspaceView === 'function') setWorkspaceView('research');
                const card = document.getElementById('research-entry-planner-card');
                if (card && typeof card.scrollIntoView === 'function') card.scrollIntoView({ block: 'start' });
                return;
            }
            if (t.closest('[data-eop-scroll-wb]')) {
                const wb = document.getElementById('research-waiting-buys-card');
                if (wb && typeof wb.scrollIntoView === 'function') wb.scrollIntoView({ block: 'start' });
            }
        });

        document.addEventListener('input', (ev) => {
            const t = ev.target;
            if (t && t.id === 'eop-search-input') {
                _eopState.searchQuery = t.value || '';
                const selStart = t.selectionStart;
                renderEntryPlanner(_eopState.data);
                const restored = document.getElementById('eop-search-input');
                if (restored) {
                    restored.focus();
                    try { if (selStart != null) restored.setSelectionRange(selStart, selStart); } catch (_) {}
                }
            }
        });
    })();

    window.fetchEntryPlanner = fetchEntryPlanner;
    window.renderEntryPlanner = renderEntryPlanner;
    window.renderPortfolioEntryPlannerSummary = renderPortfolioEntryPlannerSummary;

    window.EntryPlanner = Object.freeze({
        fetchEntryPlanner,
        renderEntryPlanner,
        renderPortfolioEntryPlannerSummary,
        refreshIfStale,
        getState: _eopGetState,
    });
})();
