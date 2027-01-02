/*
 * Waiting-Buy Price Checks (Read-Only Dashboard Module)
 *
 * Renders GET /api/analytics/waiting_buys?limit=50 in:
 *   - Research -> #research-waiting-buys-card (primary card, separate from Decision Backtest hit rate)
 *   - Portfolio -> #portfolio-waiting-buys-summary (lightweight cross-link only)
 *
 * Strictly presentation-only: never computes reach rates or medians client-side, never merges
 * distinct outcomes, never implies an order/fill/realised P&L, and never mutates state.
 */
(function () {
    'use strict';

    const MIN_SAMPLE = 20;
    const FETCH_THROTTLE_MS = 60000;
    const ENDPOINT = '/api/analytics/waiting_buys?limit=50';

    const OUTCOME_ORDER = [
        'PRICE_REACHED',
        'STILL_WATCHING',
        'NOT_REACHED',
        'STOP_BEFORE_ENTRY',
        'ALREADY_MET',
        'INVALIDATED_AT_CALL',
        'DECISION_DAY_UNCLEAR',
        'NOT_CHECKABLE',
        'NO_PRICE_HISTORY',
    ];

    const OUTCOME_META = Object.freeze({
        PRICE_REACHED: Object.freeze({
            label: 'Price reached',
            glyph: '◎',
            cls: 'wb-outcome-reached',
            group: 'watch',
            detail: 'Daily bar reached the stated price condition within the 20-session watch window. Not proof that an order was placed, filled, or held.',
        }),
        STILL_WATCHING: Object.freeze({
            label: 'Still watching',
            glyph: '◷',
            cls: 'wb-outcome-watching',
            group: 'watch',
            detail: 'The 20-session watch window is still open and the stated price condition has not been reached yet.',
        }),
        NOT_REACHED: Object.freeze({
            label: 'Not reached',
            glyph: '○',
            cls: 'wb-outcome-not-reached',
            group: 'watch',
            detail: 'The 20-session watch window ended without the stated price condition being reached.',
        }),
        STOP_BEFORE_ENTRY: Object.freeze({
            label: 'Stop before price',
            glyph: '⊘',
            cls: 'wb-outcome-stop-before',
            group: 'watch',
            detail: 'The stated stop level was crossed before the entry condition was confirmed. Not a realised trading loss.',
        }),
        ALREADY_MET: Object.freeze({
            label: 'Already met',
            glyph: '✓',
            cls: 'wb-outcome-already-met',
            group: 'at_call',
            detail: 'The stated price condition was already satisfied at call time.',
        }),
        INVALIDATED_AT_CALL: Object.freeze({
            label: 'Invalidated',
            glyph: '✕',
            cls: 'wb-outcome-invalidated',
            group: 'at_call',
            detail: 'The call-time price was already at or below the stated stop level.',
        }),
        DECISION_DAY_UNCLEAR: Object.freeze({
            label: 'Day unclear',
            glyph: '△',
            cls: 'wb-outcome-unclear',
            group: 'limit',
            detail: 'The decision-day daily OHLC bar touched the level, but daily bars cannot prove whether that move happened before or after the intraday call.',
        }),
        NOT_CHECKABLE: Object.freeze({
            label: 'Not checkable',
            glyph: '◇',
            cls: 'wb-outcome-not-checkable',
            group: 'limit',
            detail: 'Daily price bars alone cannot evaluate this call reliably. See reason details below.',
        }),
        NO_PRICE_HISTORY: Object.freeze({
            label: 'No price history',
            glyph: '◌',
            cls: 'wb-outcome-no-history',
            group: 'limit',
            detail: 'No saved daily prices cover the call date. Prices are saved only for stocks the app is tracking.',
        }),
    });

    const REASON_META = Object.freeze({
        TERMS_UNCLEAR: Object.freeze({
            short: 'Terms unclear',
            detail: 'Price condition was not stored as a clear conditional or limit setup.',
        }),
        NO_QUOTE_AT_CALL: Object.freeze({
            short: 'No quote at call',
            detail: 'Live market quote was unavailable at call time (DATA_NOT_LIVE).',
        }),
        NEEDS_MORE_THAN_PRICE: Object.freeze({
            short: 'Needs > price',
            detail: 'Setup required non-price or multi-step conditions (such as volume, news, or another symbol close) that daily bars cannot prove.',
        }),
        TERMS_UNREADABLE: Object.freeze({
            short: 'Levels unreadable',
            detail: 'Trigger, limit, comparator, or call price could not be parsed into a testable directional threshold.',
        }),
        TEXT_INCOMPLETE: Object.freeze({
            short: 'Text incomplete',
            detail: 'Call text was missing or truncated, so extra conditions could not be checked.',
        }),
        PRICE_BASIS_UNCLEAR: Object.freeze({
            short: 'Split/basis unclear',
            detail: 'Post-call split or adjusted-bar basis did not align cleanly with the recorded call price.',
        }),
        BARS_INCOMPLETE: Object.freeze({
            short: 'Bars incomplete',
            detail: 'Daily OHLC bars had missing values inside the watch window.',
        }),
    });

    const STOP_AFTER_META = Object.freeze({
        NO: Object.freeze({ label: '✓ Above stop', cls: 'wb-stop-no', detail: 'Stated stop was not touched in subsequent bars checked so far.' }),
        YES: Object.freeze({ label: '▼ Stop touched', cls: 'wb-stop-yes', detail: 'Stated stop was touched on the reach bar (in chronological order) or a later bar.' }),
        UNCLEAR: Object.freeze({ label: '△ Same-day unclear', cls: 'wb-stop-unclear', detail: 'Daily OHLC on the reach bar cannot prove whether the intraday trigger or stop occurred first.' }),
        NOT_YET: Object.freeze({ label: '◷ Not yet (<20d)', cls: 'wb-stop-not-yet', detail: 'Stop has not been touched, and fewer than 20 follow-up sessions are available.' }),
        NO_STOP_STATED: Object.freeze({ label: '— No stop stated', cls: 'wb-stop-none', detail: 'No stop level was recorded for this call.' }),
    });

    const REACHED_AT_LABEL = Object.freeze({
        LEVEL: 'at level',
        OPEN: 'gap open',
        CLOSE: 'at close',
    });

    const REACHED_AT_DETAIL = Object.freeze({
        LEVEL: 'Intraday range touched the stated level (not proof of a fill)',
        OPEN: 'Session opened at or past the stated level (not proof of a fill)',
        CLOSE: 'Daily close satisfied the stated closing condition (not proof of a fill)',
    });

    const METHODOLOGY_LABELS = Object.freeze({
        watch_sessions: 'Watch window (sessions)',
        price_reached_basis: 'Price-reached basis',
        after_reach_basis: 'After-reach return basis',
        reach_rate_basis: 'Reach-rate denominator',
        repeat_policy: 'Repeat-call handling',
        limitation: 'Known limitation',
    });

    const METHODOLOGY_TEXT = Object.freeze({
        daily_range_or_open_reaches_the_stated_price_not_proof_of_a_fill: 'Daily range or open reaches the stated price — not proof of a fill.',
        close_to_close_from_the_session_the_price_was_reached_stock_and_spy_alike: 'Close-to-close from the session the price was reached (stock and SPY alike).',
        only_calls_whose_full_watch_window_has_passed: 'Only calls whose full 20-session watch window has elapsed.',
        same_ticker_and_price_terms_count_once_until_the_first_is_resolved: 'Same ticker and price terms count once until the first setup resolves.',
        only_the_stated_price_is_checked_and_calls_that_never_reached_it_differ_from_those_that_did: 'Only the stated price is checked; calls that never reached it may differ systematically from those that did.',
    });

    const _wbCollator = (typeof Intl !== 'undefined' && Intl.Collator)
        ? new Intl.Collator(undefined, { numeric: true, sensitivity: 'base' })
        : { compare: (a, b) => String(a).localeCompare(String(b)) };

    const _wbState = {
        data: null,
        loading: false,
        error: null,
        reqSeq: 0,
        lastFetchMs: 0,
        outcomeFilter: 'ALL',
        searchQuery: '',
        sortKey: 'decided_date',
        sortDir: 'descending',
        expandedRows: new Set(),
    };

    function _wbEsc(value) {
        return String(value ?? '')
            .replace(/&/g, '&amp;')
            .replace(/</g, '&lt;')
            .replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;')
            .replace(/'/g, '&#39;');
    }

    function _wbSetClass(el, className, active) {
        if (!el || !el.classList) return;
        if (active) el.classList.add(className);
        else el.classList.remove(className);
    }

    function _wbSetText(id, text) {
        const el = document.getElementById(id);
        if (el) el.textContent = text;
    }

    function _wbNum(value) {
        if (value === null || value === undefined || value === '' || typeof value === 'boolean') return null;
        const n = Number(value);
        return Number.isFinite(n) ? n : null;
    }

    function _wbMoney(value) {
        const n = _wbNum(value);
        if (n === null) return '—';
        return `$${n.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: n < 10 ? 4 : 2 })}`;
    }

    function _wbSignedPct(value, digits = 2, withGlyph = true) {
        const n = _wbNum(value);
        if (n === null) return '—';
        const abs = Math.abs(n).toFixed(digits);
        if (n > 0) return `${withGlyph ? '▲ ' : ''}+${abs}%`;
        if (n < 0) return `${withGlyph ? '▼ ' : ''}−${abs}%`;
        return '0.00%';
    }

    function _wbPctClass(value) {
        const n = _wbNum(value);
        if (n === null || n === 0) return 'text-muted';
        return n > 0 ? 'text-green' : 'text-red';
    }

    function _wbRowKey(row, fallbackIdx) {
        if (row && row.id !== null && row.id !== undefined && row.id !== '') {
            return `id:${String(row.id)}:${String(row.decided_date || '')}`;
        }
        return `row:${String((row && row.ticker) || '')}:${String((row && row.decided_date) || '')}:${String(fallbackIdx)}`;
    }

    function _wbOutcomeMeta(outcome) {
        return OUTCOME_META[outcome] || Object.freeze({
            label: String(outcome || 'Unknown'),
            glyph: '?',
            cls: 'wb-outcome-not-checkable',
            group: 'limit',
            detail: 'Unrecognised outcome code returned by the evaluator.',
        });
    }

    function _wbReasonMeta(reason) {
        if (!reason) return null;
        return REASON_META[reason] || Object.freeze({
            short: String(reason),
            detail: `Evaluation limitation code: ${String(reason)}.`,
        });
    }

    function _wbOutcomeBadge(outcome) {
        const meta = _wbOutcomeMeta(outcome);
        return `<span class="wb-badge ${_wbEsc(meta.cls)}" title="${_wbEsc(outcome || '')}">${_wbEsc(meta.glyph)} ${_wbEsc(meta.label)}</span>`;
    }

    function _wbStopCell(row) {
        if (row.outcome === 'PRICE_REACHED') {
            const state = row.stop_after_reach || 'NO_STOP_STATED';
            const meta = STOP_AFTER_META[state] || { label: String(state), cls: 'wb-stop-none', detail: '' };
            const preChip = row.stop_level_crossed_before_reach === true
                ? '<span class="wb-pre-stop-chip">⚠ Below stop pre-reach</span>'
                : '';
            return `<span class="wb-stop-badge ${_wbEsc(meta.cls)}" title="${_wbEsc(meta.detail)}">${_wbEsc(meta.label)}</span>${preChip}`;
        }
        if (row.outcome === 'STOP_BEFORE_ENTRY') {
            return '<span class="wb-stop-badge wb-stop-before" title="Stated stop crossed before entry condition was confirmed">Before price</span>';
        }
        return '<span class="text-muted">—</span>';
    }

    function _wbFormatLevels(row) {
        const lv = (row && row.levels && typeof row.levels === 'object') ? row.levels : {};
        const op = row && row.trigger_op === '<=' ? '≤' : (row && row.trigger_op === '>=' ? '≥' : '');
        const primary = [];
        if (lv.trigger != null) primary.push(`${op ? `${op} ` : ''}${_wbMoney(lv.trigger)}`);
        if (lv.limit != null) primary.push(`Lmt ${_wbMoney(lv.limit)}`);
        if (lv.max_price != null) primary.push(`Max ${_wbMoney(lv.max_price)}`);
        const main = primary.length ? primary.join(' · ') : '—';
        const subParts = [];
        if (row && row.price_at_call != null) subParts.push(`Call ${_wbMoney(row.price_at_call)}`);
        if (lv.stop != null) subParts.push(`Stop ${_wbMoney(lv.stop)}`);
        return `<span class="pos-main">${_wbEsc(main)}</span><span class="pos-sub">${_wbEsc(subParts.length ? subParts.join(' · ') : 'No call/stop px')}</span>`;
    }

    function _wbConditionLabel(cond) {
        if (cond === 'CONDITIONAL') return 'Conditional';
        if (cond === 'LIMIT') return 'Limit';
        if (cond === 'UNCLEAR') return 'Unclear';
        return cond ? String(cond) : '—';
    }

    function _wbAfterReachCell(row, horizonKey) {
        if (row.outcome !== 'PRICE_REACHED') {
            return '<span class="text-muted">—</span>';
        }
        const h = row.after_reach && typeof row.after_reach === 'object' ? row.after_reach[horizonKey] : null;
        if (!h || typeof h !== 'object') {
            return '<span class="pos-main text-muted">Pending</span><span class="pos-sub">Awaiting bars</span>';
        }
        const vsSpy = _wbNum(h.vs_spy_pct);
        const stock = _wbNum(h.stock_pct);
        return `<span class="pos-main ${_wbPctClass(vsSpy)}">${vsSpy !== null ? _wbEsc(_wbSignedPct(vsSpy)) : '—'}</span><span class="pos-sub">Stock ${_wbEsc(stock !== null ? _wbSignedPct(stock, 2, false) : '—')}</span>`;
    }

    function _wbSinceCallCell(row) {
        const sc = row.since_call_pct && typeof row.since_call_pct === 'object' ? row.since_call_pct : null;
        if (!sc) return '<span class="text-muted">—</span>';
        const d20 = _wbNum(sc['20d']);
        const d5 = _wbNum(sc['5d']);
        const mainHtml = d20 !== null
            ? `<span class="pos-main ${_wbPctClass(d20)}">${_wbEsc(_wbSignedPct(d20))}</span>`
            : '<span class="pos-main text-muted">Pending</span>';
        const subTxt = d5 !== null ? `5d ${_wbSignedPct(d5, 2, false)}` : '5d pending';
        return `${mainHtml}<span class="pos-sub">${_wbEsc(subTxt)}</span>`;
    }

    function _wbOutcomeSubLine(row) {
        if (row.outcome === 'PRICE_REACHED') {
            const parts = [];
            if (row.sessions_to_reach != null) parts.push(`${row.sessions_to_reach}d`);
            if (row.reached_price != null) parts.push(_wbMoney(row.reached_price));
            if (row.reached_at) parts.push(REACHED_AT_LABEL[row.reached_at] || String(row.reached_at));
            return parts.length ? parts.join(' · ') : 'Price condition met';
        }
        if (row.outcome === 'NOT_CHECKABLE') {
            const rm = _wbReasonMeta(row.reason);
            return rm ? rm.short : 'Uncheckable';
        }
        if (row.outcome === 'DECISION_DAY_UNCLEAR') return 'Intraday order unknown';
        if (row.outcome === 'STOP_BEFORE_ENTRY') return 'Stop hit first';
        if (row.outcome === 'STILL_WATCHING') return 'Window still open';
        if (row.outcome === 'NOT_REACHED') return '20d window elapsed';
        if (row.outcome === 'NO_PRICE_HISTORY') return 'Missing OHLC bars';
        if (row.outcome === 'ALREADY_MET') return 'Met at call time';
        if (row.outcome === 'INVALIDATED_AT_CALL') return 'Below stop at call';
        return '';
    }

    function _wbSortValue(row, key) {
        if (key === 'decided_date') return String(row.decided_date || '');
        if (key === 'ticker') return String(row.ticker || '');
        if (key === 'outcome') return String(row.outcome || '');
        if (key === 'after_5d') {
            const h = row.after_reach && row.after_reach['5d'];
            const v = h ? _wbNum(h.vs_spy_pct) : null;
            return v === null ? null : v;
        }
        if (key === 'after_20d') {
            const h = row.after_reach && row.after_reach['20d'];
            const v = h ? _wbNum(h.vs_spy_pct) : null;
            return v === null ? null : v;
        }
        if (key === 'since_20d') {
            const v = row.since_call_pct ? _wbNum(row.since_call_pct['20d']) : null;
            return v === null ? null : v;
        }
        return String(row.decided_date || '');
    }

    function _wbGetFilteredSortedRows(data) {
        const rawRows = (data && Array.isArray(data.rows)) ? data.rows : [];
        const outcome = _wbState.outcomeFilter || 'ALL';
        const query = (_wbState.searchQuery || '').trim().toLowerCase();

        const filtered = rawRows.filter((row) => {
            if (!row || typeof row !== 'object') return false;
            if (outcome !== 'ALL' && row.outcome !== outcome) return false;
            if (!query) return true;
            const om = _wbOutcomeMeta(row.outcome);
            const rm = _wbReasonMeta(row.reason);
            const hay = [
                row.ticker,
                row.action,
                row.price_condition,
                row.outcome,
                om.label,
                row.reason || '',
                rm ? rm.short : '',
            ].join(' ').toLowerCase();
            return hay.includes(query);
        });

        const key = _wbState.sortKey || 'decided_date';
        const numeric = key === 'after_5d' || key === 'after_20d' || key === 'since_20d';
        const factor = _wbState.sortDir === 'ascending' ? 1 : -1;

        filtered.sort((a, b) => {
            const va = _wbSortValue(a, key);
            const vb = _wbSortValue(b, key);
            if (numeric) {
                if (va === null && vb === null) return 0;
                if (va === null) return 1;
                if (vb === null) return -1;
                return factor * (va - vb);
            }
            return factor * _wbCollator.compare(String(va || ''), String(vb || ''));
        });

        return filtered;
    }

    function _wbRenderDetailContent(row) {
        const lv = (row && row.levels && typeof row.levels === 'object') ? row.levels : {};
        const opTxt = row.trigger_op === '<=' ? '≤ ' : (row.trigger_op === '>=' ? '≥ ' : '');
        const levelItems = [];
        if (lv.trigger != null) levelItems.push(`<div><span class="wb-kv-label">Trigger</span><span class="wb-kv-val">${_wbEsc(opTxt)}${_wbEsc(_wbMoney(lv.trigger))}</span></div>`);
        if (lv.limit != null) levelItems.push(`<div><span class="wb-kv-label">Limit</span><span class="wb-kv-val">${_wbEsc(_wbMoney(lv.limit))}</span></div>`);
        if (lv.max_price != null) levelItems.push(`<div><span class="wb-kv-label">Max price</span><span class="wb-kv-val">${_wbEsc(_wbMoney(lv.max_price))}</span></div>`);
        if (lv.stop != null) levelItems.push(`<div><span class="wb-kv-label">Stop</span><span class="wb-kv-val">${_wbEsc(_wbMoney(lv.stop))}</span></div>`);
        if (!levelItems.length) levelItems.push('<div><span class="wb-kv-label">Levels</span><span class="wb-kv-val text-muted">None recorded</span></div>');

        const om = _wbOutcomeMeta(row.outcome);
        const rm = _wbReasonMeta(row.reason);
        const outcomeLines = [`<p class="wb-detail-copy">${_wbEsc(om.detail)}</p>`];
        if (rm) {
            outcomeLines.push(`<p class="wb-detail-copy"><strong>Reason (${_wbEsc(row.reason)}):</strong> ${_wbEsc(rm.detail)}</p>`);
        }
        if (row.outcome === 'PRICE_REACHED') {
            const reachHow = row.reached_at ? (REACHED_AT_DETAIL[row.reached_at] || String(row.reached_at)) : '—';
            const stopState = row.stop_after_reach || 'NO_STOP_STATED';
            const stopMeta = STOP_AFTER_META[stopState] || { label: String(stopState), detail: '' };
            outcomeLines.push(
                `<div class="wb-kv-list">
                    <div><span class="wb-kv-label">Resolved date</span><span class="wb-kv-val">${_wbEsc(row.resolved_date || '—')}</span></div>
                    <div><span class="wb-kv-label">Sessions to reach</span><span class="wb-kv-val">${row.sessions_to_reach != null ? _wbEsc(String(row.sessions_to_reach)) : '—'}</span></div>
                    <div><span class="wb-kv-label">Reached price</span><span class="wb-kv-val">${_wbEsc(_wbMoney(row.reached_price))}</span></div>
                    <div><span class="wb-kv-label">How reached</span><span class="wb-kv-val">${_wbEsc(reachHow)}</span></div>
                    <div><span class="wb-kv-label">Stop after reach</span><span class="wb-kv-val">${_wbEsc(stopMeta.label)}</span></div>
                </div>`
            );
            if (stopMeta.detail) {
                outcomeLines.push(`<p class="wb-detail-copy">${_wbEsc(stopMeta.detail)}</p>`);
            }
            if (row.stop_level_crossed_before_reach === true) {
                outcomeLines.push('<p class="wb-detail-warn">⚠ Stated stop was crossed on an earlier session before the price condition was reached.</p>');
            }
        } else if (row.resolved_date) {
            outcomeLines.push(`<div class="wb-kv-list"><div><span class="wb-kv-label">Resolved date</span><span class="wb-kv-val">${_wbEsc(row.resolved_date)}</span></div></div>`);
        }

        const sc = (row.since_call_pct && typeof row.since_call_pct === 'object') ? row.since_call_pct : null;
        const ar = (row.after_reach && typeof row.after_reach === 'object') ? row.after_reach : null;
        const horizonRows = ['5d', '20d'].map((hk) => {
            const sinceVal = sc ? _wbNum(sc[hk]) : null;
            const hObj = ar ? ar[hk] : null;
            const stockVal = hObj ? _wbNum(hObj.stock_pct) : null;
            const spyVal = hObj ? _wbNum(hObj.vs_spy_pct) : null;
            const fromReachedVal = hObj ? _wbNum(hObj.from_reached_price_pct) : null;
            return `<tr>
                <td>${_wbEsc(hk)}</td>
                <td class="num ${_wbPctClass(sinceVal)}">${sinceVal !== null ? _wbEsc(_wbSignedPct(sinceVal)) : (sc ? 'Pending' : '—')}</td>
                <td class="num ${_wbPctClass(stockVal)}">${stockVal !== null ? _wbEsc(_wbSignedPct(stockVal)) : (row.outcome === 'PRICE_REACHED' ? 'Pending' : '—')}</td>
                <td class="num ${_wbPctClass(spyVal)}">${spyVal !== null ? _wbEsc(_wbSignedPct(spyVal)) : (row.outcome === 'PRICE_REACHED' ? 'Pending' : '—')}</td>
                <td class="num ${_wbPctClass(fromReachedVal)}">${fromReachedVal !== null ? _wbEsc(_wbSignedPct(fromReachedVal)) : (row.outcome === 'PRICE_REACHED' ? 'Pending' : '—')}</td>
            </tr>`;
        }).join('');

        return `<div class="wb-detail-inner">
            <div class="wb-detail-grid">
                <div class="wb-detail-col">
                    <div class="wb-detail-heading">Stated setup terms</div>
                    <div class="wb-kv-list">
                        <div><span class="wb-kv-label">Call ID</span><span class="wb-kv-val wb-mono">${row.id != null ? _wbEsc(String(row.id)) : '—'}</span></div>
                        <div><span class="wb-kv-label">Action</span><span class="wb-kv-val">${_wbEsc(row.action || '—')}</span></div>
                        <div><span class="wb-kv-label">Condition</span><span class="wb-kv-val">${_wbEsc(_wbConditionLabel(row.price_condition))}</span></div>
                        <div><span class="wb-kv-label">Close required</span><span class="wb-kv-val">${row.needs_close === true ? 'Yes' : (row.needs_close === false ? 'No' : '—')}</span></div>
                        <div><span class="wb-kv-label">Price at call</span><span class="wb-kv-val">${_wbEsc(_wbMoney(row.price_at_call))}</span></div>
                        ${levelItems.join('')}
                    </div>
                </div>
                <div class="wb-detail-col">
                    <div class="wb-detail-heading">Price-check &amp; limitation details</div>
                    ${outcomeLines.join('')}
                </div>
                <div class="wb-detail-col">
                    <div class="wb-detail-heading">Hypothetical price-move comparison</div>
                    <table class="wb-mini-table">
                        <thead>
                            <tr>
                                <th scope="col">Horizon</th>
                                <th scope="col" class="num">Since call</th>
                                <th scope="col" class="num">After reach</th>
                                <th scope="col" class="num">vs SPY</th>
                                <th scope="col" class="num">From reached px</th>
                            </tr>
                        </thead>
                        <tbody>${horizonRows}</tbody>
                    </table>
                    <p class="wb-detail-footnote">Hypothetical daily-bar price checks only; "From reached px" compares later close to the reach price. Not realised P&amp;L.</p>
                </div>
            </div>
        </div>`;
    }

    function _wbRenderOutcomePills(byOutcome, totalCalls) {
        const host = document.getElementById('wb-outcome-pills');
        if (!host) return;
        const active = _wbState.outcomeFilter || 'ALL';
        const makeBtn = (key, label, count) => {
            const isAct = active === key;
            const zeroCls = (key !== 'ALL' && count === 0) ? ' is-zero' : '';
            return `<button type="button" class="table-view-btn wb-pill${isAct ? ' active' : ''}${zeroCls}" data-wb-outcome="${_wbEsc(key)}" aria-pressed="${isAct ? 'true' : 'false'}">${_wbEsc(label)} <span class="wb-pill-count">(${count})</span></button>`;
        };
        const countOf = (k) => Number(byOutcome && byOutcome[k] != null ? byOutcome[k] : 0) || 0;
        const watchCluster = ['PRICE_REACHED', 'STILL_WATCHING', 'NOT_REACHED', 'STOP_BEFORE_ENTRY']
            .map((k) => makeBtn(k, OUTCOME_META[k].label, countOf(k))).join('');
        const atCallCluster = ['ALREADY_MET', 'INVALIDATED_AT_CALL']
            .map((k) => makeBtn(k, OUTCOME_META[k].label, countOf(k))).join('');
        const limitCluster = ['DECISION_DAY_UNCLEAR', 'NOT_CHECKABLE', 'NO_PRICE_HISTORY']
            .map((k) => makeBtn(k, OUTCOME_META[k].label, countOf(k))).join('');

        host.innerHTML = `${makeBtn('ALL', 'All', Number(totalCalls) || 0)}<span class="wb-pill-sep" aria-hidden="true"></span>${watchCluster}<span class="wb-pill-sep" aria-hidden="true"></span>${atCallCluster}<span class="wb-pill-sep" aria-hidden="true"></span>${limitCluster}`;
    }

    function _wbRenderMethodology(data) {
        const body = document.getElementById('wb-methodology-body');
        if (!body) return;
        if (!data || typeof data !== 'object') {
            body.innerHTML = '<span class="empty-msg">Methodology details will appear once data loads.</span>';
            return;
        }
        const meth = (data.methodology && typeof data.methodology === 'object') ? data.methodology : {};
        const methItems = Object.entries(meth).map(([k, v]) => {
            const label = METHODOLOGY_LABELS[k] || k;
            const text = METHODOLOGY_TEXT[v] || String(v);
            return `<li><strong>${_wbEsc(label)}:</strong> ${_wbEsc(text)}</li>`;
        }).join('');

        const reasons = (data.summary && data.summary.not_checkable_reasons && typeof data.summary.not_checkable_reasons === 'object')
            ? data.summary.not_checkable_reasons
            : {};
        const reasonEntries = Object.entries(reasons).filter(([, c]) => Number(c) > 0);
        const reasonHtml = reasonEntries.length
            ? `<ul class="wb-reason-list">${reasonEntries.map(([code, cnt]) => {
                const rm = _wbReasonMeta(code);
                return `<li><strong>${_wbEsc(rm ? rm.short : code)} (${_wbEsc(String(cnt))}):</strong> ${_wbEsc(rm ? rm.detail : code)} <span class="wb-mono text-muted">${_wbEsc(code)}</span></li>`;
            }).join('')}</ul>`
            : '<p class="wb-detail-copy text-muted">No uncheckable calls recorded in the current dataset.</p>';

        body.innerHTML = `<div class="wb-methodology-grid">
            <div>
                <div class="wb-detail-heading">Methodology</div>
                <ul class="wb-methodology-list">${methItems || '<li>No methodology metadata returned.</li>'}</ul>
            </div>
            <div>
                <div class="wb-detail-heading">Not-checkable breakdown</div>
                ${reasonHtml}
            </div>
        </div>`;
    }

    function _wbSyncSortHeaders() {
        const table = document.getElementById('wb-table');
        if (!table || !table.tHead || !table.tHead.rows[0]) return;
        Array.from(table.tHead.rows[0].cells).forEach((th) => {
            const btn = th.querySelector('button[data-wb-sort]');
            if (!btn) return;
            if (btn.dataset.wbSort === _wbState.sortKey) {
                th.setAttribute('aria-sort', _wbState.sortDir);
            } else {
                th.removeAttribute('aria-sort');
            }
        });
    }

    function renderPortfolioWaitingBuysSummary(data) {
        const host = document.getElementById('portfolio-waiting-buys-summary');
        if (!host) return;
        if (!data || !data.summary || typeof data.summary !== 'object') {
            host.innerHTML = '';
            return;
        }
        const s = data.summary;
        const by = (s.by_outcome && typeof s.by_outcome === 'object') ? s.by_outcome : {};
        const total = Number(s.waiting_buys) || 0;
        const reached = Number(by.PRICE_REACHED) || 0;
        const watching = Number(by.STILL_WATCHING) || 0;
        const limits = (Number(by.NOT_CHECKABLE) || 0) + (Number(by.DECISION_DAY_UNCLEAR) || 0) + (Number(by.NO_PRICE_HISTORY) || 0);
        const limitTxt = limits > 0 ? ` · ${limits} limited` : '';
        host.innerHTML = `<div class="quant-bt-summary-row wb-cross-link-row">
            <span><strong>Waiting buys (unscored price checks):</strong> ${total} calls · ${reached} reached · ${watching} watching${_wbEsc(limitTxt)}</span>
            <button type="button" class="glow-btn outline mini" data-open-waiting-buys-research="1">Open Waiting Buys in Research →</button>
        </div>`;
    }

    function renderWaitingBuys(data) {
        const card = document.getElementById('research-waiting-buys-card');
        const tbody = document.getElementById('wb-tbody');
        const feedback = document.getElementById('wb-feedback');
        const cautionHost = document.getElementById('wb-sample-caution');
        const metaEl = document.getElementById('wb-meta');
        const refreshBtn = document.getElementById('wb-refresh-btn');
        const clearBtn = document.getElementById('wb-clear-filters-btn');
        if (!tbody) return;

        if (card) card.setAttribute('aria-busy', _wbState.loading ? 'true' : 'false');
        if (refreshBtn) {
            refreshBtn.disabled = _wbState.loading;
            refreshBtn.textContent = _wbState.loading ? 'Loading…' : '↻ Refresh';
        }

        const hasData = Boolean(data && data.summary && typeof data.summary === 'object');
        const err = _wbState.error;

        if (feedback) {
            if (err && hasData) {
                const pxThrough = data.prices_through ? ` (prices through ${data.prices_through})` : '';
                feedback.innerHTML = `<div class="quant-error-banner wb-error-banner" role="alert">
                    <span>Refresh failed (${_wbEsc(err)}) — showing last loaded snapshot${_wbEsc(pxThrough)}.</span>
                    <button type="button" class="glow-btn outline mini" data-wb-retry="1">↻ Retry</button>
                </div>`;
            } else if (err && !hasData) {
                feedback.innerHTML = `<div class="quant-error-state wb-error-banner" role="alert">
                    <span>Waiting-buy price checks temporarily unavailable (${_wbEsc(err)}). No values fabricated.</span>
                    <button type="button" class="glow-btn outline mini" data-wb-retry="1">↻ Retry</button>
                </div>`;
            } else {
                feedback.innerHTML = '';
            }
        }

        if (metaEl) {
            const pxDate = (hasData && data.prices_through) ? data.prices_through : '—';
            const watchSessions = (hasData && data.methodology && data.methodology.watch_sessions != null)
                ? data.methodology.watch_sessions
                : 20;
            const staleTag = (err && hasData) ? ' · Stale' : '';
            metaEl.textContent = `Daily bars through ${pxDate} · ${watchSessions}-session window${staleTag}`;
            _wbSetClass(metaEl, 'is-stale', Boolean(err && hasData));
        }

        const hasActiveFilter = _wbState.outcomeFilter !== 'ALL' || (_wbState.searchQuery || '').trim().length > 0;
        if (clearBtn) clearBtn.hidden = !hasActiveFilter;

        if (!hasData) {
            _wbSetText('wb-kpi-total-main', '—');
            _wbSetText('wb-kpi-total-sub', '—');
            _wbSetText('wb-kpi-rate-main', '—');
            _wbSetText('wb-kpi-rate-sub', '—');
            _wbSetText('wb-kpi-spy-main', '—');
            _wbSetText('wb-kpi-spy-sub', '—');
            _wbSetText('wb-kpi-since-main', '—');
            _wbSetText('wb-kpi-since-sub', '—');
            _wbSetText('wb-kpi-limits-main', '—');
            _wbSetText('wb-kpi-limits-sub', '—');
            _wbSetText('wb-accounting', '');
            _wbSetText('wb-row-count', '—');
            if (cautionHost) cautionHost.innerHTML = '';
            _wbRenderOutcomePills({}, 0);
            _wbRenderMethodology(null);
            renderPortfolioWaitingBuysSummary(null);
            if (_wbState.loading) {
                tbody.innerHTML = '<tr><td colspan="8" class="empty-msg">Loading waiting-buy price checks…</td></tr>';
            } else if (err) {
                tbody.innerHTML = `<tr><td colspan="8" class="empty-msg">Waiting-buy price checks unavailable (${_wbEsc(err)}).</td></tr>`;
            } else {
                tbody.innerHTML = '<tr><td colspan="8" class="empty-msg">Waiting-buy price checks have not loaded yet.</td></tr>';
            }
            return;
        }

        const s = data.summary;
        const by = (s.by_outcome && typeof s.by_outcome === 'object') ? s.by_outcome : {};
        const countOf = (k) => Number(by[k] != null ? by[k] : 0) || 0;
        const totalCalls = Number(s.waiting_buys) || 0;
        const finishedCount = Number(s.finished_count) || 0;
        const finishedReached = Number(s.finished_reached_count) || 0;
        const reachedWithin5 = Number(s.finished_reached_within_5_sessions) || 0;
        const watching = countOf('STILL_WATCHING');
        const preResolved = countOf('ALREADY_MET') + countOf('INVALIDATED_AT_CALL');
        const uncheckable = countOf('NOT_CHECKABLE');
        const dayUnclear = countOf('DECISION_DAY_UNCLEAR');
        const noHistory = countOf('NO_PRICE_HISTORY');
        const limitsTotal = uncheckable + dayUnclear + noHistory;
        const sampleSmall = Boolean(s.sample_is_small || finishedCount < MIN_SAMPLE);

        // Caution banner for small sample (<20 finished calls)
        if (cautionHost) {
            if (sampleSmall) {
                cautionHost.innerHTML = `<div class="quant-bt-caution wb-caution" role="note">
                    ⚠ Small sample (${finishedCount} / ${MIN_SAMPLE} finished calls) — reach rate and 20d medians remain hidden until at least ${MIN_SAMPLE} setups complete the 20-session watch window.
                </div>`;
            } else {
                cautionHost.innerHTML = '';
            }
        }

        // KPI 1: Waiting-buy calls
        _wbSetText('wb-kpi-total-main', String(totalCalls));
        _wbSetText('wb-kpi-total-sub', `${finishedCount} finished · ${watching} watching · ${preResolved} pre-resolved`);

        // KPI 2: Finished reach rate (neutral color, never "win rate" or "hit rate")
        const rateEl = document.getElementById('wb-kpi-rate-main');
        const reachRate = _wbNum(s.reach_rate_pct);
        if (sampleSmall || reachRate === null) {
            _wbSetText('wb-kpi-rate-main', `— (${finishedCount}/${MIN_SAMPLE})`);
            if (rateEl) rateEl.className = 'portfolio-kpi-main text-muted';
        } else {
            _wbSetText('wb-kpi-rate-main', `${reachRate.toFixed(1)}%`);
            if (rateEl) rateEl.className = 'portfolio-kpi-main';
        }
        _wbSetText('wb-kpi-rate-sub', `${finishedReached} of ${finishedCount} reached · ${reachedWithin5} within 5d`);

        // KPI 3: 20d vs SPY after reach
        const spyEl = document.getElementById('wb-kpi-spy-main');
        const medSpy = _wbNum(s.median_vs_spy_20d_after_reach_pct);
        if (medSpy === null) {
            _wbSetText('wb-kpi-spy-main', `— (<${MIN_SAMPLE})`);
            if (spyEl) spyEl.className = 'portfolio-kpi-main text-muted';
            _wbSetText('wb-kpi-spy-sub', `Needs ≥${MIN_SAMPLE} reached calls with 20d bars`);
        } else {
            _wbSetText('wb-kpi-spy-main', _wbSignedPct(medSpy));
            if (spyEl) spyEl.className = `portfolio-kpi-main ${_wbPctClass(medSpy)}`;
            _wbSetText('wb-kpi-spy-sub', 'Median close→close · reached setups only');
        }

        // KPI 4: 20d since call (reached / not reached) — check each median independently
        const sinceEl = document.getElementById('wb-kpi-since-main');
        const medReached = _wbNum(s.median_20d_since_call_reached_pct);
        const medNotReached = _wbNum(s.median_20d_since_call_not_reached_pct);
        if (medReached === null && medNotReached === null) {
            _wbSetText('wb-kpi-since-main', `— (<${MIN_SAMPLE})`);
            if (sinceEl) sinceEl.className = 'portfolio-kpi-main text-muted';
        } else {
            const rTxt = medReached !== null ? _wbSignedPct(medReached, 2, false) : '—';
            const nTxt = medNotReached !== null ? _wbSignedPct(medNotReached, 2, false) : '—';
            _wbSetText('wb-kpi-since-main', `${rTxt} / ${nTxt}`);
            if (sinceEl) sinceEl.className = 'portfolio-kpi-main';
        }
        _wbSetText('wb-kpi-since-sub', 'Median 20d move from call price · Reached vs Not');

        // KPI 5: Checkability & limits
        const limitsEl = document.getElementById('wb-kpi-limits-main');
        _wbSetText('wb-kpi-limits-main', String(limitsTotal));
        if (limitsEl) limitsEl.className = `portfolio-kpi-main ${limitsTotal > 0 ? 'wb-limits-nonzero' : 'text-muted'}`;
        _wbSetText('wb-kpi-limits-sub', `${uncheckable} uncheckable · ${dayUnclear} day unclear · ${noHistory} no bars`);

        const returnedRows = Array.isArray(data.rows) ? data.rows : [];
        const repeats = Number(s.repeats_left_out) || 0;
        const besideOther = Number(s.held_beside_another_call) || 0;
        _wbSetText(
            'wb-accounting',
            `Repeats left out: ${repeats} · Held beside another call: ${besideOther} · Showing newest ${returnedRows.length} of ${totalCalls} calls`
        );

        _wbRenderOutcomePills(by, totalCalls);
        _wbRenderMethodology(data);
        _wbSyncSortHeaders();
        renderPortfolioWaitingBuysSummary(data);

        if (totalCalls === 0 || returnedRows.length === 0) {
            _wbSetText('wb-row-count', '0 calls');
            tbody.innerHTML = '<tr><td colspan="8" class="empty-msg">No conditional or limit buy calls logged yet. Daily-bar price checks will appear here once waiting buys are logged.</td></tr>';
            return;
        }

        const visible = _wbGetFilteredSortedRows(data);
        _wbSetText('wb-row-count', `Showing ${visible.length} of ${returnedRows.length} loaded calls`);

        if (!visible.length) {
            tbody.innerHTML = '<tr><td colspan="8" class="empty-msg">No waiting-buy calls match the active filter. <button type="button" class="glow-btn outline mini wb-inline-clear" data-wb-clear="1">Clear filters</button></td></tr>';
            return;
        }

        tbody.innerHTML = visible.map((row, idx) => {
            const key = _wbRowKey(row, idx);
            const detailId = `wb-detail-${idx}`;
            const expanded = _wbState.expandedRows.has(key);
            const dateMain = row.decided_date || '—';
            const dateSub = row.resolved_date
                ? `→ ${row.resolved_date}`
                : (row.outcome === 'STILL_WATCHING' ? 'watching' : '—');
            const closeReqHtml = row.needs_close === true
                ? ' · <span class="wb-inline-tag">Close req.</span>'
                : '';
            const subOutcome = _wbOutcomeSubLine(row);

            const mainRow = `<tr class="wb-row${expanded ? ' is-expanded' : ''}">
                <td data-value="${_wbEsc(dateMain)}">
                    <div class="wb-date-cell">
                        <button type="button" class="perf-expand-btn wb-expand-btn" data-wb-toggle="${_wbEsc(key)}" aria-expanded="${expanded ? 'true' : 'false'}" aria-controls="${_wbEsc(detailId)}" aria-label="${expanded ? 'Collapse' : 'Expand'} details for ${_wbEsc(row.ticker || 'call')} ${_wbEsc(dateMain)}">${expanded ? '▾' : '▸'}</button>
                        <div>
                            <span class="pos-main">${_wbEsc(dateMain)}</span>
                            <span class="pos-sub">${_wbEsc(dateSub)}</span>
                        </div>
                    </div>
                </td>
                <td data-value="${_wbEsc(row.ticker || '')}">
                    <span class="pos-main"><strong>${_wbEsc(row.ticker || '—')}</strong> <span class="wb-action-tag">${_wbEsc(row.action || '')}</span></span>
                    <span class="pos-sub">${_wbEsc(_wbConditionLabel(row.price_condition))}${closeReqHtml}</span>
                </td>
                <td>${_wbFormatLevels(row)}</td>
                <td data-value="${_wbEsc(row.outcome || '')}">
                    ${_wbOutcomeBadge(row.outcome)}
                    ${subOutcome ? `<span class="pos-sub wb-outcome-sub">${_wbEsc(subOutcome)}</span>` : ''}
                </td>
                <td>${_wbStopCell(row)}</td>
                <td class="num">${_wbAfterReachCell(row, '5d')}</td>
                <td class="num">${_wbAfterReachCell(row, '20d')}</td>
                <td class="num">${_wbSinceCallCell(row)}</td>
            </tr>`;

            const detailRow = expanded
                ? `<tr id="${_wbEsc(detailId)}" class="wb-detail-row"><td colspan="8">${_wbRenderDetailContent(row)}</td></tr>`
                : '';

            return mainRow + detailRow;
        }).join('');
    }

    async function fetchWaitingBuys(opts = {}) {
        const force = Boolean(opts && opts.force);
        const now = Date.now();
        if (!force && _wbState.lastFetchMs > 0 && (now - _wbState.lastFetchMs) < FETCH_THROTTLE_MS && _wbState.data) {
            renderWaitingBuys(_wbState.data);
            return _wbState.data;
        }
        const seq = ++_wbState.reqSeq;
        _wbState.loading = true;
        _wbState.error = null;
        renderWaitingBuys(_wbState.data);

        try {
            const res = await fetch(ENDPOINT, { method: 'GET', headers: { Accept: 'application/json' } });
            if (seq !== _wbState.reqSeq) return _wbState.data;
            if (!res.ok) {
                throw new Error(`HTTP ${res.status}`);
            }
            const payload = await res.json();
            if (seq !== _wbState.reqSeq) return _wbState.data;
            if (!payload || typeof payload !== 'object' || !payload.summary) {
                throw new Error('Unexpected response format');
            }
            _wbState.data = payload;
            _wbState.error = null;
            _wbState.lastFetchMs = Date.now();
            return payload;
        } catch (err) {
            if (seq !== _wbState.reqSeq) return _wbState.data;
            _wbState.error = (err && err.message) ? String(err.message) : 'Request failed';
            return _wbState.data;
        } finally {
            if (seq === _wbState.reqSeq) {
                _wbState.loading = false;
                renderWaitingBuys(_wbState.data);
            }
        }
    }

    function refreshIfStale(opts = {}) {
        const force = Boolean(opts && opts.force);
        const now = Date.now();
        if (!force && (_wbState.loading || (_wbState.lastFetchMs > 0 && (now - _wbState.lastFetchMs) < FETCH_THROTTLE_MS))) {
            return Promise.resolve(_wbState.data);
        }
        return fetchWaitingBuys({ force });
    }

    function _wbClearFilters() {
        _wbState.outcomeFilter = 'ALL';
        _wbState.searchQuery = '';
        const input = document.getElementById('wb-search-input');
        if (input) input.value = '';
        renderWaitingBuys(_wbState.data);
    }

    function _wbSort(key) {
        if (_wbState.sortKey === key) {
            _wbState.sortDir = _wbState.sortDir === 'descending' ? 'ascending' : 'descending';
        } else {
            _wbState.sortKey = key;
            _wbState.sortDir = key === 'ticker' ? 'ascending' : 'descending';
        }
        renderWaitingBuys(_wbState.data);
        const statusEl = document.getElementById('wb-sort-status');
        if (statusEl) {
            const visibleCount = _wbState.data ? _wbGetFilteredSortedRows(_wbState.data).length : 0;
            statusEl.textContent = `Sorted waiting buys by ${key}, ${_wbState.sortDir}, ${visibleCount} rows`;
        }
    }

    function _wbGetStateSnapshot() {
        return {
            hasData: Boolean(_wbState.data),
            loading: _wbState.loading,
            error: _wbState.error,
            outcomeFilter: _wbState.outcomeFilter,
            searchQuery: _wbState.searchQuery,
            sortKey: _wbState.sortKey,
            sortDir: _wbState.sortDir,
            expandedCount: _wbState.expandedRows.size,
        };
    }

    (function _bindWaitingBuysDom() {
        document.addEventListener('click', (ev) => {
            const t = ev.target;
            if (!t || !t.closest) return;

            if (t.closest('#wb-refresh-btn') || t.closest('[data-wb-retry]')) {
                fetchWaitingBuys({ force: true });
                return;
            }
            const pill = t.closest('#research-waiting-buys-card [data-wb-outcome]');
            if (pill) {
                _wbState.outcomeFilter = pill.dataset.wbOutcome || 'ALL';
                renderWaitingBuys(_wbState.data);
                return;
            }
            if (t.closest('#wb-clear-filters-btn') || t.closest('[data-wb-clear]')) {
                _wbClearFilters();
                return;
            }
            const expandBtn = t.closest('#research-waiting-buys-card [data-wb-toggle]');
            if (expandBtn) {
                const key = expandBtn.dataset.wbToggle;
                if (_wbState.expandedRows.has(key)) _wbState.expandedRows.delete(key);
                else _wbState.expandedRows.add(key);
                renderWaitingBuys(_wbState.data);
                return;
            }
            const sortBtn = t.closest('#wb-table thead button[data-wb-sort]');
            if (sortBtn) {
                _wbSort(sortBtn.dataset.wbSort);
                return;
            }
            if (t.closest('[data-open-waiting-buys-research]')) {
                if (typeof setWorkspaceView === 'function') setWorkspaceView('research');
                const card = document.getElementById('research-waiting-buys-card');
                if (card && typeof card.scrollIntoView === 'function') card.scrollIntoView({ block: 'start' });
            }
        });

        document.addEventListener('input', (ev) => {
            const t = ev.target;
            if (t && t.id === 'wb-search-input') {
                _wbState.searchQuery = t.value || '';
                renderWaitingBuys(_wbState.data);
            }
        });
    })();

    window.fetchWaitingBuys = fetchWaitingBuys;
    window.renderWaitingBuys = renderWaitingBuys;
    window.renderPortfolioWaitingBuysSummary = renderPortfolioWaitingBuysSummary;

    window.WaitingBuys = Object.freeze({
        fetchWaitingBuys,
        renderWaitingBuys,
        renderPortfolioWaitingBuysSummary,
        refreshIfStale,
        getState: _wbGetStateSnapshot,
    });
})();
