/*
 * Entry Opportunity Planner (Read-Only Advisory Dashboard Module — Phase 4.1)
 *
 * Renders GET /api/analytics/entry_planner?limit=25 in:
 *   - Research -> #research-entry-planner-card (companion card above Waiting-Buy Price Checks)
 *   - Portfolio -> #portfolio-entry-planner-summary (conditional cross-link when >= 1 candidate)
 *
 * Human Opportunity Assessment: the Owner's own view per candidate, held in page memory only.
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
        sort: 'PLANNER',
        shown: null,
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
        ENH_47: 'Macro event cap',
        ENH_117: 'SEC dilution check',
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

    // An old SPY reading is named even when its buy freeze is active: the freeze stays, but on old data.
    function _eopGammaAgeText(reading) {
        const r = _eopObj(reading);
        if (r.status !== 'OLD' && r.status !== 'UNKNOWN_AGE') return '';
        const when = _eopEt(r.as_of_utc);
        return `SPY gamma reading is ${r.status === 'OLD' ? 'old' : 'of unknown age'}${when ? ` (fetched ${when})` : ''}`;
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

    /* ── Human Opportunity Assessment (temporary, this page only) ──
     * Choices and notes live in this Map and nowhere else: never fetched, stored, logged, exported through
     * getState(), or used for sorting, filtering, planner state or gates. Notes reach the page only through
     * textarea.value, never as HTML. */
    const NOTE_MAX = 280;
    const NOT_ASSESSED = 'NOT_ASSESSED';
    const ASSESS_CHOICES = Object.freeze([
        Object.freeze({ id: NOT_ASSESSED, label: 'Not assessed', hint: 'No view yet' }),
        Object.freeze({ id: 'ATTRACTIVE', label: 'Attractive', hint: 'Worth further consideration' }),
        Object.freeze({ id: 'MONITOR', label: 'Monitor', hint: 'Await better conditions' }),
        Object.freeze({ id: 'UNATTRACTIVE', label: 'Unattractive', hint: 'Not worth further consideration' }),
        Object.freeze({ id: 'INSUFFICIENT', label: 'Insufficient information', hint: 'Evidence is incomplete or unreliable' }),
    ]);
    const _assessments = new Map();
    const _openPanels = new Set();
    let _noteComposing = false;
    let _renderWaiting = false;

    const SORTS = Object.freeze({
        PLANNER: Object.freeze({ label: 'Planner order' }),
        NEWEST: Object.freeze({ label: 'Newest call first', dir: -1, val: (c) => Date.parse(c.decided_at_utc || c.decided_date || '') }),
        OLDEST: Object.freeze({ label: 'Oldest call first', dir: 1, val: (c) => Date.parse(c.decided_at_utc || c.decided_date || '') }),
        TICKER: Object.freeze({ label: 'Ticker A–Z' }),
        DRIFT: Object.freeze({ label: 'Change since call, low to high', dir: 1, val: (c) => (_eopPriced(c) ? _eopNum(_eopObj(_eopObj(c.drift).vs_call).delta_pct) : null) }),
        RR_NET: Object.freeze({ label: 'Net reward/risk, high to low', dir: -1, val: _eopNetRr }),
    });

    const OUTCOME_TEXT = Object.freeze({
        PRICE_REACHED: 'Price condition met after the call. Not a purchase.',
        ALREADY_MET: 'Price condition was already met when the call was made. Not a purchase.',
        STILL_WATCHING: 'Price condition not met yet on completed daily prices.',
        NOT_REACHED: 'Price condition was not met within the 20-session window.',
        STOP_BEFORE_ENTRY: 'Price crossed the stated stop before the entry condition was met.',
        INVALIDATED_AT_CALL: 'Price was already past the stated stop when the call was made.',
        DECISION_DAY_UNCLEAR: 'Daily prices cannot show whether the condition was met before or after the call that day.',
        NOT_CHECKABLE: 'The stated condition cannot be checked from prices alone.',
        NO_PRICE_HISTORY: 'No price history is available to check the condition.',
    });

    const REASON_TEXT = Object.freeze({
        BEYOND_WATCH_WINDOW: 'past the 20-session window',
        PRICE_CAP_EXCEEDED: 'above the stated maximum',
        REGIME_CHANGED: 'market regime changed',
        COUNCIL_HALTED_AT_CALL: 'the Council was halted at the call',
        SUPERSEDED_BY_NEWER_CALL: 'a later buy call was logged',
        SUPERSEDED_BY_DEFENSIVE_CALL: 'a later call turned defensive',
        STOP_DISTANCE_EXCEEDS_ENH_119: 'stop is far away compared with normal daily moves',
        TARGET_ALREADY_EXCEEDED: 'price is already at or past the target',
        BELOW_FRICTION_HURDLE: 'remaining upside does not cover estimated costs',
        STOP_TOUCHED_AFTER_REACH: 'stop was touched after the entry condition was met',
        STOP_BREACHED_LIVE: 'price is at or below the stop',
        STOP_BEFORE_ENTRY: 'stop was crossed before entry',
        INVALIDATED_AT_CALL: 'already past the stop at the call',
        SAME_DAY_STOP_ORDER_UNCLEAR: 'entry and stop were hit on the same day, order unclear',
        OFF_HOURS_PRINT_NORDEA_BLACKOUT: 'touched outside regular trading hours',
        MARKET_CLOSED_REFERENCE: 'market is closed',
        NEEDS_CLOSE_OPEN_SESSION: 'needs a daily close to confirm',
        AWAITING_PRICE_CONDITION: 'waiting for the stated price',
        LIVE_RTH_TRIGGER_TOUCH: 'touched in regular trading hours',
        PRICE_REACHED: 'price condition met',
        ALREADY_MET: 'condition already met at the call',
        NO_PRICE_HISTORY: 'no price history',
        NOT_CHECKABLE: 'condition cannot be checked from prices alone',
        DECISION_DAY_UNCLEAR: 'order of events on the call day is unclear',
        NO_QUOTE_AT_CALL: 'no current quote when the call was made',
        NEEDS_MORE_THAN_PRICE: 'the condition needs more than a price',
        UNTRACKED_IN_LIVE_FEED: 'ticker is not in the live feed',
        LIVE_QUOTE_UNAVAILABLE: 'no usable current quote',
        PRICE_BASIS_UNCLEAR: 'price history does not match the price at the call',
        BARS_INCOMPLETE: 'some daily prices are missing',
        TERMS_UNCLEAR: 'the stated price terms are unclear',
        TERMS_UNREADABLE: 'the stated price terms could not be read',
        TEXT_INCOMPLETE: 'the saved wording is incomplete',
    });

    function _eopObj(v) {
        return v && typeof v === 'object' ? v : {};
    }

    // A row can carry a price that the planner marked unusable; such a price must never look current.
    function _eopPriced(c) {
        return c.quote_mode !== 'UNAVAILABLE' && _eopNum(_eopObj(c.live_quote).price) !== null;
    }

    function _eopNetRr(c) {
        const rr = _eopObj(c.risk_reward);
        return _eopPriced(c) && rr.rr_status === 'OK' ? _eopNum(rr.rr_net) : null;
    }

    function _eopSorted(rows) {
        const spec = SORTS[_eopState.sort];
        if (!spec || _eopState.sort === 'PLANNER') return rows;
        const tie = (a, b) => String(a.plan_key || '').localeCompare(String(b.plan_key || ''));
        if (!spec.val) return [...rows].sort((a, b) => String(a.ticker || '').localeCompare(String(b.ticker || '')) || tie(a, b));
        const valued = new Map(rows.map((c) => [c, spec.val(c)]));
        return [...rows].sort((a, b) => {
            const [x, y] = [valued.get(a), valued.get(b)];
            const [xBad, yBad] = [x === null || Number.isNaN(x), y === null || Number.isNaN(y)];
            if (xBad || yBad) return (xBad - yBad) || tie(a, b); // missing values last, either direction
            return (x - y) * spec.dir || tie(a, b);
        });
    }

    function _eopEt(iso) {
        const ms = Date.parse(iso || '');
        if (Number.isNaN(ms)) return '';
        return `${new Date(ms).toLocaleString('en-GB', { timeZone: 'America/New_York', day: 'numeric', month: 'short', year: 'numeric', hour: '2-digit', minute: '2-digit' })} ET`;
    }

    // Assessment needs one certain identity: a genuine Council reply whose key appears once.
    function _eopAssessKey(c) {
        const key = String(c.plan_key || '');
        const rows = (_eopState.shown && _eopState.shown.candidates) || [];
        if (!key || _eopObj(c.recorded_call).from_council_reply !== true) return '';
        return rows.filter((r) => String(r.plan_key || '') === key).length === 1 ? key : '';
    }

    function _eopIdent(c) {
        return [c.ticker, c.action, c.decided_at_utc].join('|');
    }

    function _eopAssessment(c) {
        const key = _eopAssessKey(c);
        const held = key ? _assessments.get(key) : null;
        return held && held.ident === _eopIdent(c) ? held : { choice: NOT_ASSESSED, note: '' };
    }

    function _eopSetAssessment(c, patch) {
        const key = _eopAssessKey(c);
        if (!key) return;
        const next = { ..._eopAssessment(c), ...patch, ident: _eopIdent(c) };
        if (next.choice === NOT_ASSESSED && !next.note) _assessments.delete(key);
        else _assessments.set(key, next);
    }

    function _eopChoiceLabel(id) {
        return (ASSESS_CHOICES.find((x) => x.id === id) || ASSESS_CHOICES[0]).label;
    }

    function _eopAway(pct, down) {
        const n = _eopNum(pct);
        if (n === null) return null;
        return `${Math.abs(n).toFixed(2)}% ${down ? 'below' : 'above'} current price`;
    }

    // "At call" against "Now", from payload fields only. Every gap says why instead of showing a blank.
    function _eopThenNowRows(c) {
        const raw = _eopObj(c.raw_levels);
        const comparable = c.split_factor != null;
        const lv = comparable ? _eopObj(c.adjusted_levels) : raw;
        const d = _eopObj(c.drift);
        const rr = _eopObj(c.risk_reward);
        const rd = _eopObj(c.regime_diff);
        const priced = _eopPriced(c);
        const gap = !priced ? 'No usable quote' : (!comparable ? 'Not compared (split basis unknown)' : null);
        const asStated = comparable ? '' : ' (as stated)';
        const level = (v, pre = '') => (v != null ? `${pre}${_eopMoney(v)}${asStated}` : 'Not stated');
        const delta = (x, name) => {
            const o = _eopObj(x);
            if (gap) return gap;
            if (o.delta_pct == null) return 'Not available';
            const atr = o.delta_atr != null ? ` (${Math.abs(o.delta_atr)}× ATR)` : '';
            return `${_eopSignedPct(o.delta_pct, 2, false)}${atr} vs ${name}`;
        };
        const rows = [];
        const add = (item, then, now) => rows.push([item, then, now]);

        const mode = { LIVE_RTH: 'live', EXTENDED_HOURS: 'extended hours', MARKET_CLOSED_REFERENCE: 'last close, not live' }[c.quote_mode] || '';
        const callPrice = _eopObj(d.vs_call);
        add('Price', lv.price_at_call != null ? `${_eopMoney(lv.price_at_call)}${asStated}` : 'Not recorded',
            priced
                ? `${_eopMoney(c.live_quote.price)} (${mode})${callPrice.delta_pct != null && comparable ? ` · ${delta(callPrice, 'call')}` : ''}`
                : 'No usable quote');
        if (lv.trigger != null) {
            const side = { '>=': 'At or above ', '<=': 'At or below ' }[c.trigger_op] || '';
            add('Entry trigger', `${level(lv.trigger, side)}${c.needs_close ? ', on a daily close' : ''}`, delta(d.vs_trigger, 'trigger'));
        }
        if (lv.limit != null) add('Limit price', level(lv.limit), delta(d.vs_limit, 'limit'));
        if (lv.max_price != null) add('Stated maximum', level(lv.max_price), delta(d.vs_max_price, 'maximum'));
        if (lv.trigger == null && lv.limit == null && lv.max_price == null) add('Entry price', 'Not stated', '—');

        let stopNow = 'Cannot be measured: no stop stated';
        if (lv.stop != null) {
            const risk = _eopNum(rr.risk_pct);
            stopNow = gap || (rr.rr_status === 'STOP_BREACHED' ? 'Price is at or below the stop'
                : (risk !== null ? `${_eopAway(risk, true)}${rr.stop_atr_mult != null ? ` · ${rr.stop_atr_mult}× ATR` : ''}` : 'Not available'));
        }
        add('Stop', level(lv.stop), stopNow);
        let targetNow = 'Cannot be measured: no target stated';
        if (lv.target != null) {
            const reward = _eopNum(rr.reward_pct);
            targetNow = gap || (reward === null ? 'Not available' : (reward <= 0 ? 'Price is at or past the target' : _eopAway(reward, false)));
        }
        add('Target', level(lv.target), targetNow);

        const basis = { trigger: 'trigger', limit: 'limit', max_price: 'maximum' }[rr.orig_basis];
        const why = { NO_STOP_STATED: 'Needs a stated stop', NO_TARGET_STATED: 'Needs a stated target', STOP_BREACHED: 'Not measured: at or below the stop', TARGET_ALREADY_EXCEEDED: 'Not measured: at or past the target' }[rr.rr_status] || 'Not available';
        const thenWhy = priced && ['STOP_BREACHED', 'TARGET_ALREADY_EXCEEDED'].includes(rr.rr_status) ? 'Not calculated once price passes the stop or target' : (priced ? why : 'Not available');
        add('Reward/risk', !comparable ? gap || 'Not available' : (rr.rr_orig != null ? `${rr.rr_orig}× before costs${basis ? `, from the ${basis}` : ''}` : thenWhy),
            gap || (rr.rr_status === 'OK' && rr.rr_curr != null ? `${rr.rr_curr}× before costs · ${rr.rr_net != null ? `${rr.rr_net}× after costs` : 'no reward left after costs'}` : why));
        const known = (r) => r && !['UNAVAILABLE', 'UNKNOWN'].includes(String(r).toUpperCase());
        add('Market regime', known(rd.decision_regime) ? _eopFriendlyRegime(rd.decision_regime) : 'Not recorded',
            known(rd.current_regime) ? _eopFriendlyRegime(rd.current_regime) : 'Not available');
        add('VIX', rd.decision_vix != null ? String(rd.decision_vix) : 'Not recorded', rd.current_vix != null ? String(rd.current_vix) : 'Not available');
        return rows;
    }

    // The six review questions, each with at most three facts the table does not already show.
    function _eopReviewGuide(c) {
        const gate = _eopObj(c.gate_overlay);
        const pf = _eopObj(c.portfolio_context);
        const rr = _eopObj(c.risk_reward);
        const rd = _eopObj(c.regime_diff);
        const d = _eopObj(c.drift);
        const q = _eopObj(c.live_quote);
        const adv = Array.isArray(c.advisory_warnings) ? c.advisory_warnings : [];
        const priced = _eopPriced(c);
        const reasons = (Array.isArray(c.reason_codes) ? c.reason_codes : [])
            .map((r) => REASON_TEXT[r] || _friendlyEnum(_eopFriendlyReason(r)).toLowerCase()).filter(Boolean);

        const later = {
            DEFENSIVE_CALL: 'Superseded: a later Council call on this ticker turned defensive.',
            NEWER_BUY: 'Superseded: a later buy call on this ticker was logged.',
        }[c.superseded_by] || (c.superseded_by === null
            ? 'No clear later buy, sell, trim or avoid call was found (unclear or conflicting calls are not counted). That alone does not mean the thesis still holds.'
            : 'Later calls were not checked.');
        const validity = [`Planner: ${(STATE_META[c.planner_state] || {}).label || 'Unknown'}${reasons.length ? ` (${reasons.join('; ')})` : ''}.`, later];
        if (c.council_halted_at_call) validity.push('The Council was halted by a safety check when it made this call.');

        const entry = [`${OUTCOME_TEXT[c.waiting_buy_outcome] || 'Price check result not available.'}${c.resolved_date ? ` Date: ${c.resolved_date}.` : ''}`];
        if (!priced || c.split_factor == null) entry.push('Current price cannot be compared with the original entry.');
        else if (d.cap_price == null) entry.push(c.trigger_op === '<=' ? 'The call buys at or below the trigger; no separate maximum was stated.' : 'No limit or maximum entry price was stated.');
        else if (d.cap_applies === true) entry.push(d.cap_breached === true ? `Price is above the stated ceiling of ${_eopMoney(d.cap_price)}.` : (d.cap_breached === false ? `Price is within the stated ceiling of ${_eopMoney(d.cap_price)}.` : 'Cannot tell whether price is above the stated ceiling.'));
        else if (d.cap_applies === false) entry.push('The limit is not in play yet: the price has not fallen to it.');
        else entry.push('Cannot tell whether the stated limit acts as a ceiling.');
        if (adv.includes('SLIPPED_BACK_BELOW_TRIGGER')) entry.push('Met earlier; price is now back below the trigger.');
        else if (adv.includes('STOP_LEVEL_CROSSED_BEFORE_REACH')) entry.push('Price went below the stated stop before the entry condition was met.');

        const reward = [];
        if (rr.rr_status === 'OK' && priced && c.split_factor != null) {
            reward.push(`After-cost figure uses estimated Nordea costs of ${rr.friction_round_trip_pct ?? '—'}% round trip, without the minimum fee.`);
            reward.push('Reward/risk rises sharply as price nears the stop, so a high figure is not automatically better.');
        } else {
            reward.push(!priced || c.split_factor == null ? 'Cannot be measured from the data available now.'
                : (rr.rr_status === 'STOP_BREACHED' ? 'Price is at or below the stated stop.'
                    : (rr.rr_status === 'TARGET_ALREADY_EXCEEDED' ? 'Price is at or past the stated target.'
                        : 'The call did not state both a stop and a target, so reward/risk cannot be measured.')));
        }

        const gates = (Array.isArray(gate.active_gates) ? gate.active_gates : []).map((g) => `${_eopFriendlyRule(g.rule_id)} (${g.severity === 'BLOCK' ? 'blocks buys' : 'caps size'})`);
        const unchecked = _eopUncheckedNames(gate.unchecked_gates);
        const gammaAge = _eopGammaAgeText(_eopObj(_eopObj(_eopState.shown).context).spy_gamma_reading);
        const market = [`Active buy rules: ${gates.length ? gates.join(', ') : 'no block or cap found in the checks run'}.`];
        if (!Array.isArray(rd.decision_active_vetoes)) market.push('Vetoes at the time of the call were not recorded.');
        else {
            const fresh = Array.isArray(rd.new_blocking_vetoes) ? rd.new_blocking_vetoes : [];
            market.push(fresh.length ? `Active now, not recorded at the call: ${fresh.map(_eopFriendlyRule).join(', ')}.` : 'No new market-wide veto since the call among the rules checked.');
        }
        if (priced && adv.includes('BELOW_VWAP_ENH_87')) market.push('Price is below today’s volume-weighted average.');
        else if (gate.sec_dilution_status === 'DILUTION_VETO') market.push('A recent SEC filing flags possible share dilution.');

        const weight = (v) => (v != null ? `${v}% of the portfolio` : 'weight not available');
        const cap = _eopNum(gate.size_cap);
        const portfolio = [
            pf.held ? `Already held: ${weight(pf.weight_pct)}.` : 'Not in the current holdings data.',
            pf.sector ? `${pf.sector} sector: ${pf.sector_weight_pct != null ? weight(pf.sector_weight_pct) : 'no holdings found'}.` : 'Sector not available.',
        ];
        if (pf.already_entered_in_journal) portfolio.push('The trade journal shows a buy after this call.');
        else if (pf.pending_proposal) portfolio.push('A proposal for this ticker is waiting for review.');
        else if ((cap === null || cap >= 1) && Array.isArray(gate.active_gates) && gate.active_gates.some((g) => g.severity !== 'BLOCK')) portfolio.push('A size cap rule is active; see the rules in question 4.');
        else portfolio.push(cap !== null && cap < 1 ? `New buys are limited to ${Math.round(cap * 100)}% of normal size.` : 'No size cap found in the checks run.');

        const sec = { CLEAR: 'SEC filings: no recent dilution warning', DILUTION_VETO: 'SEC filings: dilution warning', UNCHECKED_CACHE_STALE: 'SEC filings: saved copy is out of date' }[gate.sec_dilution_status] || 'SEC filings: not checked';
        const evidence = [
            priced ? `${(QUOTE_MODE_META[c.quote_mode] || QUOTE_MODE_META.UNAVAILABLE).label} quote${_eopEt(q.observation_time) ? ` from ${_eopEt(q.observation_time)}` : ', time not available'}${q.freshness ? ` (${String(q.freshness).toLowerCase()})` : ''}.` : 'No usable quote right now.',
            `${c.split_factor == null ? 'Share splits since the call: not checked' : (Number(c.split_factor) !== 1 ? 'Prices are adjusted for a share split since the call' : 'No share split found since the call')}. ${sec}.`,
            unchecked.length ? `Not checked, data unavailable: ${unchecked.join(', ')}.` : (gammaAge ? `${gammaAge}. Volatility, rates/credit, economic calendar and SEC filing checks had data.` : 'Volatility, SPY gamma, rates/credit, economic calendar and SEC filing checks had data.'),
        ];

        return [
            ['Recommendation validity', 'Is the original Council thesis still intact?', validity],
            ['Entry attractiveness', 'Is the current price still consistent with the original entry conditions?', entry],
            ['Risk/reward', 'Is the remaining reward reasonable for the downside and costs?', reward],
            ['Market conditions', 'Have the regime, vetoes or sector conditions got worse?', market, 'rotation', 'Open sector rotation'],
            ['Portfolio suitability', 'Do your portfolio limits allow further consideration?', portfolio, 'portfolio', 'Open portfolio'],
            ['Evidence quality', 'Is the information fresh and complete enough?', evidence],
        ];
    }

    function _eopAssessPanel(c, idx) {
        const key = _eopAssessKey(c);
        const pid = _eopEsc(String(c.plan_key || ''));
        const call = _eopObj(c.recorded_call);
        const when = _eopEt(c.decided_at_utc) || c.decided_date || 'time not recorded';
        const quote = call.text
            ? `<blockquote class="eop-call-text">${_eopEsc(_stripRuleIds(call.text).replace(/\*\*/g, '').replace(/\s+([.,;:])(?=\s|$)/g, '$1'))}${call.text_truncated ? ' … (shortened)' : ''}</blockquote>`
            : '<p class="eop-audit-copy">The Council’s original wording is not available for this call.</p>';
        const hidden = /\[balance redacted\]/.test(call.text || '')
            ? '<p class="eop-audit-copy">Amounts that could be account balances are hidden, which can include a stated price. The table shows the recorded levels.</p>' : '';
        const splitNote = c.split_factor != null && Number(c.split_factor) !== 1 ? ' (levels adjusted for a later share split; the wording above is not)' : '';
        const rows = _eopThenNowRows(c)
            .map(([item, then, now]) => `<tr><th scope="row">${_eopEsc(item)}</th><td>${_eopEsc(then)}</td><td>${_eopEsc(now)}</td></tr>`).join('');
        const guide = _eopReviewGuide(c).map(([title, ask, facts, jump, jumpLabel]) => `<li>
                <strong>${_eopEsc(title)}</strong> <span>${_eopEsc(ask)}</span>
                <ul>${facts.map((f) => `<li>${_eopEsc(f)}</li>`).join('')}</ul>
                ${jump ? `<button type="button" class="glow-btn outline mini" data-eop-jump="${jump}">${_eopEsc(jumpLabel)} →</button>` : ''}
            </li>`).join('');
        const controls = key
            ? `<fieldset class="eop-view-box" data-eop-assess-key="${pid}">
                <legend>Your view of ${_eopEsc(c.ticker)} (not a system rating)</legend>
                <p class="eop-temp-note">Temporary only — not saved.</p>
                <div class="eop-choices">${ASSESS_CHOICES.map((o) => `<label class="eop-choice"><input type="radio" name="eop-view-${idx}" value="${o.id}" autocomplete="off" data-eop-fid="${pid}|${o.id}"><span>${o.label}<small>${o.hint}</small></span></label>`).join('')}</div>
                <label class="eop-note-label">Note for yourself (optional)
                    <textarea rows="2" maxlength="${NOTE_MAX}" autocomplete="off" autocapitalize="off" autocorrect="off" spellcheck="false" writingsuggestions="false" data-eop-note="1" data-eop-fid="${pid}|note"></textarea>
                </label>
                <button type="button" class="glow-btn outline mini" data-eop-reset-one="1" data-eop-fid="${pid}|reset">Reset this view</button>
            </fieldset>`
            : '<p class="wb-detail-warn">A view cannot be added here: this row is not confirmed as a single, genuine Council reply.</p>';
        return `<details class="eop-details eop-assess" data-eop-panel="${pid}|assess">
            <summary data-eop-fid="${pid}|assess">Assess this opportunity</summary>
            <div class="eop-assess-body">
                <div>
                    <div class="wb-detail-heading">What the Council said</div>
                    <p class="eop-audit-copy">${_eopEsc(c.action || 'Call')} · ${_eopEsc(when)}</p>
                    ${quote}${hidden}
                    <table class="eop-then-now">
                        <caption>Original call compared with now${splitNote}</caption>
                        <thead><tr><th scope="col">Item</th><th scope="col">At call</th><th scope="col">Now</th></tr></thead>
                        <tbody>${rows}</tbody>
                    </table>
                </div>
                <div>
                    <div class="wb-detail-heading">Questions to ask yourself</div>
                    <ol class="eop-guide">${guide}</ol>
                </div>
                ${controls}
            </div>
        </details>`;
    }

    function _eopAssessHeader(rows) {
        const many = rows.length > 1;
        const sortSel = many
            ? `<label class="eop-sort">Sort <select id="eop-sort" autocomplete="off" data-eop-fid="sort">${Object.entries(SORTS).map(([k, s]) => `<option value="${k}"${_eopState.sort === k ? ' selected' : ''}>${_eopEsc(s.label)}</option>`).join('')}</select></label>
               <button type="button" class="glow-btn outline mini" id="eop-reset-all" data-eop-fid="reset-all">Reset all views</button>`
            : '';
        return `<section class="eop-assess-head" aria-labelledby="eop-assess-title">
            <div class="eop-assess-title-row">
                <h4 id="eop-assess-title">Human Opportunity Assessment</h4>
                <span class="eop-temp-note">Temporary only — not saved.</span>
            </div>
            <p class="eop-basis-note">Review the original Council recommendation against the current market, entry conditions, risk/reward and portfolio context. Your assessment is temporary and is not recorded. Reloading or leaving the browser page clears it.</p>
            ${many ? `<div class="eop-assess-tools">${sortSel}</div>` : ''}
        </section>`;
    }

    function _eopCompareTable(rows) {
        if (rows.length < 2) return '';
        const body = rows.map((c) => {
            const d = _eopObj(_eopObj(c.drift).vs_call);
            const net = _eopNetRr(c);
            const spent = _eopPriced(c) && _eopObj(c.risk_reward).rr_status === 'OK';
            const tag = { EXTENDED_HOURS: ' (ext hrs)', MARKET_CLOSED_REFERENCE: ' (last close)' }[c.quote_mode] || '';
            return `<tr>
                <th scope="row">${_eopEsc(c.ticker || '—')} <small>${_eopEsc(c.action || '')}</small></th>
                <td data-eop-view-cell="${_eopEsc(_eopAssessKey(c))}"></td>
                <td>${_eopEsc(c.decided_date || '—')}</td>
                <td>${_eopStateBadge(c.planner_state)}</td>
                <td>${_eopGateBadge(c.gate_overlay)}</td>
                <td>${_eopPriced(c) && d.delta_pct != null ? _eopEsc(_eopSignedPct(d.delta_pct, 1, false) + tag) : 'Not available'}</td>
                <td>${net !== null ? `${_eopEsc(String(net))}×` : (spent ? 'None left' : 'Not available')}</td>
            </tr>`;
        }).join('');
        return `<details class="eop-details" data-eop-panel="compare">
            <summary data-eop-fid="compare">Compare ${rows.length} candidates side by side</summary>
            <div class="eop-compare-wrap" role="region" aria-label="Candidate comparison" tabindex="0">
                <table class="eop-compare">
                    <thead><tr><th scope="col">Ticker</th><th scope="col">Your view</th><th scope="col">Call</th><th scope="col">Planner state</th><th scope="col">Rules</th><th scope="col">Since call</th><th scope="col">Reward/risk after costs</th></tr></thead>
                    <tbody>${body}</tbody>
                </table>
            </div>
        </details>`;
    }

    function _eopCandidateFor(el) {
        const box = el && el.closest ? el.closest('#research-entry-planner-card [data-eop-assess-key]') : null;
        const rows = (_eopState.shown && _eopState.shown.candidates) || [];
        return box ? rows.find((c) => _eopAssessKey(c) === box.dataset.eopAssessKey) || null : null;
    }

    // Paints choices and notes from memory onto the current page, through DOM properties only.
    function _eopPaintAssessments() {
        const card = document.getElementById('research-entry-planner-card');
        if (!card) return;
        const views = new Map();
        for (const c of (_eopState.shown && _eopState.shown.candidates) || []) {
            const key = _eopAssessKey(c);
            if (key) views.set(key, _eopAssessment(c));
        }
        card.querySelectorAll('[data-eop-assess-key]').forEach((box) => {
            const a = views.get(box.dataset.eopAssessKey) || { choice: NOT_ASSESSED, note: '' };
            box.querySelectorAll('input[type="radio"]').forEach((r) => { r.checked = r.value === a.choice; });
            const note = box.querySelector('textarea');
            if (note && note.value !== a.note) note.value = a.note;
            box.querySelector('[data-eop-reset-one]').disabled = a.choice === NOT_ASSESSED && !a.note;
        });
        card.querySelectorAll('[data-eop-view-chip]').forEach((chip) => {
            const a = views.get(chip.dataset.eopViewChip);
            chip.hidden = !a || a.choice === NOT_ASSESSED;
            chip.textContent = chip.hidden ? '' : `Your view: ${_eopChoiceLabel(a.choice)}`;
        });
        card.querySelectorAll('[data-eop-view-cell]').forEach((cell) => {
            const a = views.get(cell.dataset.eopViewCell);
            cell.textContent = a ? _eopChoiceLabel(a.choice) : '—';
        });
        const all = document.getElementById('eop-reset-all');
        if (all) all.disabled = _assessments.size === 0;
    }

    // The body is rebuilt on every refresh and filter, so open panels, focus and caret are carried across.
    function _eopCaptureUi(body) {
        body.querySelectorAll('details[data-eop-panel]').forEach((el) => {
            if (el.open) _openPanels.add(el.dataset.eopPanel);
            else _openPanels.delete(el.dataset.eopPanel);
        });
        const el = document.activeElement;
        if (!el || !body.contains(el) || !el.dataset.eopFid) return null;
        const caret = el.tagName === 'TEXTAREA' ? [el.selectionStart, el.selectionEnd, el.scrollTop] : null;
        return { fid: el.dataset.eopFid, caret };
    }

    function _eopRestoreUi(body, focus) {
        body.querySelectorAll('details[data-eop-panel]').forEach((el) => { el.open = _openPanels.has(el.dataset.eopPanel); });
        _eopPaintAssessments();
        if (!focus) return;
        const el = [...body.querySelectorAll('[data-eop-fid]')].find((x) => x.dataset.eopFid === focus.fid);
        if (!el || el.disabled) return;
        el.focus({ preventScroll: true });
        if (focus.caret) {
            el.setSelectionRange(focus.caret[0], focus.caret[1]);
            el.scrollTop = focus.caret[2];
        }
    }

    function _eopRenderCandidateCard(c, idx) {
        const lv = (c.adjusted_levels && typeof c.adjusted_levels === 'object') ? c.adjusted_levels : {};
        const rawLv = (c.raw_levels && typeof c.raw_levels === 'object') ? c.raw_levels : {};
        const q = (c.live_quote && typeof c.live_quote === 'object') ? c.live_quote : {};
        const drift = _eopPriced(c) ? _eopObj(c.drift) : {};
        const rr = (c.risk_reward && typeof c.risk_reward === 'object') ? c.risk_reward : {};
        const gate = (c.gate_overlay && typeof c.gate_overlay === 'object') ? c.gate_overlay : {};
        const pf = (c.portfolio_context && typeof c.portfolio_context === 'object') ? c.portfolio_context : {};
        const rd = (c.regime_diff && typeof c.regime_diff === 'object') ? c.regime_diff : {};
        const adv = Array.isArray(c.advisory_warnings) ? c.advisory_warnings : [];
        const reasons = Array.isArray(c.reason_codes) ? c.reason_codes : [];

        const priced = _eopPriced(c);
        const spotVal = priced ? _eopNum(q.price) : null;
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
            if (!priced) {
                stopMain = '<span class="text-muted">No usable quote</span>';
                stopSub = `Stop ${_eopMoney(lv.stop)}`;
            } else if (rr.rr_status === 'STOP_BREACHED') {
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
        } else if (!priced && lv.target != null) {
            upsideMain = '<span class="text-muted">No usable quote</span>';
            upsideSub = `T1 ${_eopMoney(lv.target)}`;
        } else if (rr.rr_status === 'TARGET_ALREADY_EXCEEDED') {
            upsideMain = '<span class="eop-amber">Target reached</span>';
            upsideSub = `T1 ${_eopMoney(lv.target)} exceeded`;
        } else if (lv.target != null && rr.reward_pct != null) {
            const rewPct = _eopNum(rr.reward_pct);
            upsideMain = `<span class="${_eopPctClass(rewPct)}">${_eopSignedPct(rewPct)}</span>`;
            if (rr.rr_curr != null) {
                const netTxt = rr.rr_net != null ? ` · net ${rr.rr_net}×` : '';
                const origTxt = rr.rr_orig != null ? ` (was ${rr.rr_orig}×)` : '';
                upsideSub = `T1 ${_eopMoney(lv.target)} · R:R ${rr.rr_curr}×${origTxt}${netTxt}`;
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
            ? `${rr.friction_round_trip_pct}% round-trip floor${priced && rr.breakeven_price_usd != null ? ` · breakeven ${_eopMoney(rr.breakeven_price_usd)}` : ''}`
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
                    ${c.superseded_by ? '<span class="wb-inline-tag">Superseded</span>' : ''}
                    <span class="eop-your-view" data-eop-view-chip="${_eopEsc(_eopAssessKey(c))}" hidden></span>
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
            ${_eopAssessPanel(c, idx)}
            <details class="eop-details" data-eop-panel="${_eopEsc(c.plan_key || '')}|audit">
                <summary data-eop-fid="${_eopEsc(c.plan_key || '')}|audit">Audit trace, original levels &amp; gate details</summary>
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
        const body = document.getElementById('eop-body');
        // Rebuilding the page mid-composition would break accented or Asian-language typing in a note.
        if (_noteComposing && body && body.contains(document.activeElement)) {
            _renderWaiting = true;
            return;
        }
        _renderWaiting = false;
        const focus = body ? _eopCaptureUi(body) : null;
        _eopState.shown = data && Array.isArray(data.candidates) ? data : null;
        _eopRenderPlanner(data);
        if (body) _eopRestoreUi(body, focus);
    }

    function _eopRenderPlanner(data) {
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
            const vetoes = Number(ctx.blocking_veto_count) || 0;
            const gammaAge = _eopGammaAgeText(ctx.spy_gamma_reading);
            const notes = `${vetoes > 0 ? `${vetoes} hard buy veto${vetoes === 1 ? '' : 'es'} active · ` : ''}${gammaAge ? `${_eopEsc(gammaAge)} · ` : ''}`;
            body.innerHTML = `<div class="eop-empty-line">No conditional buy setups awaiting entry review yet · Live regime: <strong>${_eopEsc(regTxt)}</strong> · ${unchecked.length ? `Not checked (data unavailable): ${_eopEsc(unchecked.join(', '))} · ` : ''}${notes}New waiting buys appear here once logged by the Council, and you can assess each one.</div>`;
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
        const gammaAge = _eopGammaAgeText(ctx.spy_gamma_reading);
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
            return `<button type="button" class="table-view-btn wb-pill${act ? ' active' : ''}${zCls}" data-eop-filter="${_eopEsc(key)}" data-eop-fid="pill|${_eopEsc(key)}" aria-pressed="${act ? 'true' : 'false'}">${_eopEsc(label)} <span class="wb-pill-count">(${cnt})</span></button>`;
        };
        const pillsHtml = makePill('ALL', 'All', data.candidates.length)
            + STATE_ORDER.map((k) => makePill(k, STATE_META[k].label, countOf(k))).join('');

        const q = (_eopState.searchQuery || '').trim().toLowerCase();
        const filtered = _eopSorted(data.candidates.filter((c) => {
            if (activeFilter !== 'ALL' && c.planner_state !== activeFilter) return false;
            if (!q) return true;
            const stLbl = (STATE_META[c.planner_state] || {}).label || '';
            const hay = [c.ticker, c.action, c.planner_state, stLbl, (c.reason_codes || []).join(' '), c.plain_summary || ''].join(' ').toLowerCase();
            return hay.includes(q);
        }));

        const hasFilter = activeFilter !== 'ALL' || q.length > 0;
        const cardsHtml = filtered.length
            ? filtered.map(_eopRenderCandidateCard).join('')
            : `<div class="empty-msg">No candidates match the active filter. <button type="button" class="glow-btn outline mini wb-inline-clear" data-eop-clear="1">Clear filters</button></div>`;

        body.innerHTML = `${closedNote}
            <div class="eop-context-bar">
                <span class="eop-ctx-chip">Regime: <strong>${_eopEsc(_eopFriendlyRegime(ctx.regime))}</strong>${ctx.vix != null ? ` (VIX ${_eopEsc(String(ctx.vix))})` : ' (VIX unavailable)'}</span>
                ${ruleChip}
                ${uncheckedChips}${gammaAge ? `<span class="eop-ctx-chip is-capped">${_eopEsc(gammaAge)}</span>` : ''}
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
            ${_eopAssessHeader(data.candidates)}
            <div class="wb-filter-bar">
                <input type="search" id="eop-search-input" class="table-search-input wb-search-input" value="${_eopEsc(_eopState.searchQuery)}" placeholder="Filter ticker or reason…" aria-label="Filter entry candidates by ticker or reason">
                <span class="card-hint" aria-live="polite">Showing ${filtered.length} of ${data.candidates.length} candidates</span>
                ${hasFilter ? '<button type="button" id="eop-clear-filters-btn" class="glow-btn outline mini" data-eop-clear="1">Clear filters</button>' : ''}
            </div>
            <div id="eop-state-pills" class="table-view-toggle wb-outcome-pills" role="group" aria-label="Filter entry candidates by state">${pillsHtml}</div>
            ${_eopCompareTable(filtered)}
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
            if (t.closest('[data-eop-reset-one]')) {
                const c = _eopCandidateFor(t);
                if (!c) return;
                _eopSetAssessment(c, { choice: NOT_ASSESSED, note: '' });
                _eopPaintAssessments();
                const first = t.closest('[data-eop-assess-key]').querySelector('input[type="radio"]');
                if (first) first.focus({ preventScroll: true }); // the button is disabled now
                return;
            }
            if (t.closest('#eop-reset-all')) {
                _assessments.clear();
                _eopPaintAssessments();
                const sort = document.getElementById('eop-sort');
                if (sort) sort.focus({ preventScroll: true });
                return;
            }
            const jump = t.closest('#research-entry-planner-card [data-eop-jump]');
            if (jump) {
                const toSectors = jump.dataset.eopJump === 'rotation';
                if (typeof setWorkspaceView === 'function') setWorkspaceView(toSectors ? 'opportunities' : 'portfolio');
                const dest = document.getElementById(toSectors ? 'sector-rotation-card' : 'portfolio-health-card');
                if (dest && typeof dest.scrollIntoView === 'function') dest.scrollIntoView({ block: 'start' });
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

        document.addEventListener('change', (ev) => {
            const t = ev.target;
            if (t && t.id === 'eop-sort') {
                _eopState.sort = SORTS[t.value] ? t.value : 'PLANNER';
                renderEntryPlanner(_eopState.shown);
                return;
            }
            const c = t && t.type === 'radio' ? _eopCandidateFor(t) : null;
            if (!c || !ASSESS_CHOICES.some((o) => o.id === t.value)) return;
            _eopSetAssessment(c, { choice: t.value });
            _eopPaintAssessments();
        });

        const isNote = (ev) => Boolean(ev.target && ev.target.dataset && ev.target.dataset.eopNote);
        document.addEventListener('compositionstart', (ev) => { if (isNote(ev)) _noteComposing = true; });
        const endComposing = (ev) => {
            if (!_noteComposing || !isNote(ev)) return;
            _noteComposing = false;
            const c = _eopCandidateFor(ev.target);
            if (c) _eopSetAssessment(c, { note: ev.target.value.slice(0, NOTE_MAX) });
            if (_renderWaiting) renderEntryPlanner(_eopState.data);
        };
        document.addEventListener('compositionend', endComposing);
        document.addEventListener('focusout', endComposing);

        // Leaving or refreshing discards every view, including from a page the browser keeps for Back.
        window.addEventListener('pagehide', () => {
            _assessments.clear();
            _eopPaintAssessments();
        });

        document.addEventListener('input', (ev) => {
            const t = ev.target;
            if (isNote(ev)) {
                const c = _eopCandidateFor(t);
                if (!c) return;
                _eopSetAssessment(c, { note: t.value.slice(0, NOTE_MAX) });
                _eopPaintAssessments();
                return;
            }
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
