// Institutional Order Blocks (BOS + ATR displacement + volume confirmation + mitigation/breaker)
// and Volume-at-Price (POC / VAH / VAL / PDH / PDL) formatting for Quant Terminal.
// Pure functions shared by the chart primitive and Node unit tests.

const MIN_BARS = 14;
const SWING_WING = 2;
const DISPLACEMENT_BARS = 3;
const DISPLACEMENT_ATR = 1.5;
const MIN_VOL_RATIO = 1.5;
const MAX_PER_SIDE = 3;

function computeAtr(bars, period = 14) {
  const n = bars.length;
  const tr = new Array(n);
  tr[0] = Math.max(0, bars[0].high - bars[0].low);
  for (let i = 1; i < n; i++) {
    const prev = bars[i - 1].close;
    tr[i] = Math.max(bars[i].high - bars[i].low, Math.abs(bars[i].high - prev), Math.abs(bars[i].low - prev));
  }
  const atr = new Array(n);
  let sum = 0;
  for (let i = 0; i < n; i++) {
    sum += tr[i];
    if (i >= period) sum -= tr[i - period];
    atr[i] = sum / Math.min(i + 1, period);
  }
  return atr;
}

function computeVolRatios(bars, period = 20) {
  const n = bars.length;
  let maxVol = 0;
  for (let i = 0; i < n; i++) if ((bars[i].volume || 0) > maxVol) maxVol = bars[i].volume || 0;
  if (maxVol <= 0) return { hasVol: false, ratios: new Array(n).fill(1) };
  const ratios = new Array(n).fill(1);
  let sum = 0;
  for (let i = 0; i < n; i++) {
    const v = Math.max(0, bars[i].volume || 0);
    sum += v;
    if (i >= period) sum -= Math.max(0, bars[i - period].volume || 0);
    const avg = sum / Math.min(i + 1, period);
    ratios[i] = avg > 0 ? v / avg : 1;
  }
  return { hasVol: true, ratios };
}

export function councilOrderBlocks(bars, council) {
  const last = bars?.length ? bars.at(-1).close : null;
  const zones = (council?.zones || []).map((z) => {
    const distPct =
      last && last > 0
        ? z.low <= last && last <= z.high
          ? 0
          : z.high < last
            ? ((z.high - last) / last) * 100
            : ((z.low - last) / last) * 100
        : null;
    return { ...z, distPct };
  });
  return {
    orderBlocks: {
      zones,
      vap: council?.vap || {},
      note: "Council OB / VAP",
    },
  };
}

export function autoOrderBlocks(bars, length = 120) {
  if (!Array.isArray(bars) || bars.length < MIN_BARS) {
    return { error: `needs ${MIN_BARS} bars` };
  }
  const start = Math.max(0, bars.length - Math.max(MIN_BARS, Number(length) || 120));
  const slice = bars.slice(start);
  const n = slice.length;
  const atr = computeAtr(slice, 14);
  const { hasVol, ratios } = computeVolRatios(slice, 20);

  const isSwingHigh = new Array(n).fill(false);
  const isSwingLow = new Array(n).fill(false);
  for (let p = SWING_WING; p < n - SWING_WING; p++) {
    let hiMax = -Infinity, hiMin = Infinity, loMin = Infinity, loMax = -Infinity;
    for (let j = p - SWING_WING; j <= p + SWING_WING; j++) {
      if (slice[j].high > hiMax) hiMax = slice[j].high;
      if (slice[j].high < hiMin) hiMin = slice[j].high;
      if (slice[j].low < loMin) loMin = slice[j].low;
      if (slice[j].low > loMax) loMax = slice[j].low;
    }
    if (slice[p].high >= hiMax && slice[p].high > hiMin) isSwingHigh[p] = true;
    if (slice[p].low <= loMin && slice[p].low < loMax) isSwingLow[p] = true;
  }

  const raw = [];
  let i = SWING_WING * 2 + 1;
  while (i < n - 2) {
    const atrI = atr[i];
    if (!Number.isFinite(atrI) || atrI <= 0) {
      i++;
      continue;
    }
    let lastSh = null, lastSl = null;
    for (let p = i - SWING_WING; p >= SWING_WING; p--) {
      if (lastSh === null && isSwingHigh[p]) lastSh = slice[p].high;
      if (lastSl === null && isSwingLow[p]) lastSl = slice[p].low;
      if (lastSh !== null && lastSl !== null) break;
    }
    const endImp = Math.min(n - 1, i + DISPLACEMENT_BARS);
    const b = slice[i];
    let created = null;
    if (b.close < b.open && lastSh !== null) {
      let bosIdx = -1, impHigh = -Infinity, peakVol = ratios[i];
      for (let m = i + 1; m <= endImp; m++) {
        if (slice[m].close < slice[m].open) break;
        if (slice[m].high > impHigh) impHigh = slice[m].high;
        if (ratios[m] > peakVol) peakVol = ratios[m];
        if (slice[m].close > lastSh && impHigh - b.high >= DISPLACEMENT_ATR * atrI) {
          bosIdx = m;
          break;
        }
      }
      if (bosIdx !== -1 && (!hasVol || peakVol >= MIN_VOL_RATIO)) {
        const low = b.low;
        const high = b.high - b.low > 2 * atrI ? Math.max(b.open, b.close) : b.high;
        if (high > low) {
          created = { kind: "BULLISH", tf: "auto", low, high, endImp: bosIdx, formed_ts: b.time, vol_ratio: Number(peakVol.toFixed(2)), confluence: [] };
        }
      }
    } else if (b.close > b.open && lastSl !== null) {
      let bosIdx = -1, impLow = Infinity, peakVol = ratios[i];
      for (let m = i + 1; m <= endImp; m++) {
        if (slice[m].close > slice[m].open) break;
        if (slice[m].low < impLow) impLow = slice[m].low;
        if (ratios[m] > peakVol) peakVol = ratios[m];
        if (slice[m].close < lastSl && b.low - impLow >= DISPLACEMENT_ATR * atrI) {
          bosIdx = m;
          break;
        }
      }
      if (bosIdx !== -1 && (!hasVol || peakVol >= MIN_VOL_RATIO)) {
        const high = b.high;
        const low = b.high - b.low > 2 * atrI ? Math.min(b.open, b.close) : b.low;
        if (high > low) {
          created = { kind: "BEARISH", tf: "auto", low, high, endImp: bosIdx, formed_ts: b.time, vol_ratio: Number(peakVol.toFixed(2)), confluence: [] };
        }
      }
    }
    if (created) {
      raw.push(created);
      i = created.endImp;
    } else {
      i++;
    }
  }

  const last = slice[n - 1].close;
  const active = [];
  for (const z of raw) {
    let kind = z.kind, status = "FRESH", alive = true;
    for (let k = z.endImp + 1; k < n; k++) {
      const bar = slice[k];
      if (kind === "BULLISH") {
        if (bar.close < z.low) {
          if (status !== "BREAKER" && (!hasVol || ratios[k] >= MIN_VOL_RATIO)) {
            kind = "BEARISH";
            status = "BREAKER";
          } else {
            alive = false;
            break;
          }
        } else if (bar.low <= z.high && bar.high >= z.low && status === "FRESH") {
          status = "TESTED";
        }
      } else {
        if (bar.close > z.high) {
          if (status !== "BREAKER" && (!hasVol || ratios[k] >= MIN_VOL_RATIO)) {
            kind = "BULLISH";
            status = "BREAKER";
          } else {
            alive = false;
            break;
          }
        } else if (bar.high >= z.low && bar.low <= z.high && status === "FRESH") {
          status = "TESTED";
        }
      }
    }
    if (!alive) continue;
    const inside = z.low <= last && last <= z.high;
    const role = inside ? (kind === "BULLISH" ? "SUPPORT" : "RESISTANCE") : z.high < last ? "SUPPORT" : "RESISTANCE";
    const distPct = inside ? 0 : z.high < last ? ((z.high - last) / last) * 100 : ((z.low - last) / last) * 100;
    active.push({ kind, role, tf: z.tf, low: z.low, high: z.high, status, vol_ratio: z.vol_ratio, formed_ts: z.formed_ts, confluence: [], distPct });
  }

  const sup = active.filter((z) => z.role === "SUPPORT").sort((a, b) => Math.abs(a.distPct) - Math.abs(b.distPct)).slice(0, MAX_PER_SIDE);
  const res = active.filter((z) => z.role === "RESISTANCE").sort((a, b) => Math.abs(a.distPct) - Math.abs(b.distPct)).slice(0, MAX_PER_SIDE);
  return { orderBlocks: { zones: [...sup, ...res], vap: {}, note: "Automatic" } };
}
