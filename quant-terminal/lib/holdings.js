// Your real holdings, watchlist and the Council's fib levels, read from the Council Copilot dashboard on this computer when it's running. Display only:
// nothing is saved here, and nothing is sent back.

const DASHBOARD = "http://127.0.0.1:8000/api/chart_holdings";
const NONE = { available: false, holdings: [], watchlist: [], fib: {}, order_blocks: {} };
const usable = (symbol) => /^[A-Z0-9:.^=_-]{1,40}$/.test(symbol);
const positive = (v) => (Number.isFinite(Number(v)) && Number(v) > 0 ? Number(v) : null);

// { symbol: { mode, next, levels: [{ ratio, price }] } }, keeping only usable prices.
function fibLevels(fib) {
  const out = {};
  for (const [symbol, f] of Object.entries(fib || {})) {
    const levels = (f.levels || []).map((l) => ({ ratio: l.ratio === "HOD" ? "HOD" : positive(l.ratio), price: positive(l.price) })).filter((l) => l.ratio && l.price);
    if (usable(symbol) && levels.length) out[symbol] = { mode: f.mode === "RETRACEMENT" ? "RETRACEMENT" : "EXTENSION", next: positive(f.next), levels };
  }
  return out;
}

const OB_KINDS = new Set(["BULLISH", "BEARISH"]);
const OB_STATUSES = new Set(["FRESH", "TESTED", "BREAKER"]);
const OB_TFS = new Set(["1d", "15m"]);

function orderBlockData(raw) {
  const out = {};
  for (const [symbol, entry] of Object.entries(raw || {})) {
    if (!usable(symbol) || !entry || typeof entry !== "object") continue;
    const zones = (entry.zones || [])
      .map((z) => {
        const low = positive(z?.low), high = positive(z?.high);
        if (!low || !high || high < low || !OB_KINDS.has(z?.kind) || !OB_STATUSES.has(z?.status)) return null;
        return {
          kind: z.kind,
          role: z.role === "SUPPORT" ? "SUPPORT" : "RESISTANCE",
          tf: OB_TFS.has(z.tf) ? z.tf : "1d",
          low,
          high,
          status: z.status,
          vol_ratio: positive(z.vol_ratio),
          formed_at: typeof z.formed_at === "string" ? z.formed_at.slice(0, 32) : null,
          formed_ts: positive(z.formed_ts),
          confluence: Array.isArray(z.confluence) ? z.confluence.map((c) => String(c).slice(0, 16)).slice(0, 6) : [],
        };
      })
      .filter(Boolean);
    const vap = {};
    for (const k of ["pdh", "pdl", "poc", "vah", "val"]) {
      const v = positive(entry.vap?.[k]);
      if (v) vap[k] = v;
    }
    if (zones.length || Object.keys(vap).length) out[symbol] = { zones, vap };
  }
  return out;
}

export async function holdings(url = DASHBOARD) {
  try {
    const r = await fetch(url, { signal: AbortSignal.timeout(8000) });
    if (!r.ok) return NONE;
    const body = await r.json();
    const rows = body.holdings.map((h) => ({
      symbol: String(h.symbol),
      shares: positive(h.shares),
      breakEven: positive(h.break_even_usd),
      stop: positive(h.stop_usd),
    }));
    return { available: true, holdings: rows.filter((h) => h.shares && usable(h.symbol)), watchlist: (body.watchlist || []).map(String).filter(usable), fib: fibLevels(body.fib), order_blocks: orderBlockData(body.order_blocks) };
  } catch {
    return NONE; // the dashboard isn't running
  }
}
