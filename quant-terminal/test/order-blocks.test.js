import { test } from "node:test";
import assert from "node:assert/strict";
import { autoOrderBlocks, councilOrderBlocks } from "../public/lib/order-blocks.js";
import { OrderBlocksOverlay } from "../public/js/order-blocks.js";
import { compute } from "../public/lib/indicators.js";

const DAY = 86400;
const T0 = Date.UTC(2026, 9, 1) / 1000;
const bar = (i, open, high, low, close, volume = 100_000) => ({
  time: T0 + i * DAY,
  open,
  high,
  low,
  close,
  volume,
});

function bullishSequence(volImpulse = 400_000) {
  return [
    bar(0, 10.0, 10.2, 9.9, 10.1),
    bar(1, 10.1, 10.3, 10.0, 10.2),
    bar(2, 10.2, 10.35, 10.1, 10.3),
    bar(3, 10.3, 10.45, 10.2, 10.4),
    bar(4, 10.4, 10.6, 10.3, 10.5),   // swing high 10.60
    bar(5, 10.45, 10.5, 10.25, 10.3),
    bar(6, 10.3, 10.4, 10.15, 10.2),
    bar(7, 10.2, 10.3, 10.05, 10.15),
    bar(8, 10.15, 10.25, 10.0, 10.1),
    bar(9, 10.1, 10.25, 10.05, 10.2),
    bar(10, 10.2, 10.25, 9.85, 9.9, 120_000),  // bearish origin candle -> Bullish OB
    bar(11, 9.95, 10.95, 9.9, 10.85, volImpulse), // BOS + >1.5x ATR displacement
    bar(12, 10.85, 11.2, 10.75, 11.1, 150_000),
    bar(13, 11.1, 11.25, 10.9, 11.0, 110_000),
  ];
}

test("autoOrderBlocks detects volume-confirmed bullish OB and rejects low-volume moves", () => {
  const res = autoOrderBlocks(bullishSequence(400_000));
  assert.equal(res.orderBlocks.zones.length, 1);
  assert.equal(res.orderBlocks.zones[0].kind, "BULLISH");
  assert.equal(res.orderBlocks.zones[0].status, "FRESH");
  assert.equal(res.orderBlocks.zones[0].low, 9.85);
  assert.equal(res.orderBlocks.zones[0].high, 10.25);

  const weak = autoOrderBlocks(bullishSequence(110_000));
  assert.equal(weak.orderBlocks.zones.length, 0);
});

test("order-blocks indicator runs via compute() and handles short histories", () => {
  const res = compute("order-blocks", bullishSequence());
  assert.equal(res.orderBlocks.zones.length, 1);
  assert.ok(compute("order-blocks", []).error);
});

test("councilOrderBlocks preserves zones and VAP anchors with distance to last close", () => {
  const council = {
    zones: [{ kind: "BULLISH", role: "SUPPORT", tf: "1d", low: 10.0, high: 10.5, status: "FRESH", confluence: ["POC"] }],
    vap: { poc: 10.25, pdh: 11.5, pdl: 9.8 },
  };
  const { orderBlocks } = councilOrderBlocks(bullishSequence(), council);
  assert.equal(orderBlocks.note, "Council OB / VAP");
  assert.equal(orderBlocks.vap.poc, 10.25);
  assert.ok(orderBlocks.zones[0].distPct < 0);
});

test("OrderBlocksOverlay never stretches chart autoscale", () => {
  const ov = new OrderBlocksOverlay({ shown: [] }, { zones: [], vap: { poc: 10 } });
  assert.equal(ov.autoscaleInfo(), null);
});
