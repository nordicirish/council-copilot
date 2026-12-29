// Draws Institutional Order Blocks (shaded Supply/Demand & Breaker rectangles)
// and Bloomberg-style Volume-at-Price (POC / VAH / VAL / PDH / PDL) reference lines.
import { fmtPrice } from "./api.js";

const VAP_STYLE = [
  { key: "poc", label: "POC", color: "#fbc02d", dash: [5, 3], width: 1.5 },
  { key: "vah", label: "VAH", color: "#ab47bc", dash: [3, 3], width: 1 },
  { key: "val", label: "VAL", color: "#ab47bc", dash: [3, 3], width: 1 },
  { key: "pdh", label: "PDH", color: "#4fc3f7", dash: [2, 3], width: 1 },
  { key: "pdl", label: "PDL", color: "#4fc3f7", dash: [2, 3], width: 1 },
];

const LABEL_GAP = 13;

export class OrderBlocksOverlay {
  constructor(pane, data) {
    this.pane = pane;
    this.data = data || { zones: [], vap: {} };
    this._view = {
      zOrder: () => "bottom",
      renderer: () => ({
        draw: (target) => target.useMediaCoordinateSpace(({ context, mediaSize }) => this.draw(context, mediaSize)),
      }),
    };
  }

  attached({ series }) {
    this.series = series;
  }

  detached() {
    this.series = null;
  }

  updateAllViews() {}

  paneViews() {
    return [this._view];
  }

  autoscaleInfo() {
    return null; // never distort chart price scale for distant historical OBs
  }

  draw(ctx, size) {
    if (!this.series) return;
    const usedLabelY = [];
    const canPlaceLabel = (y) => {
      if (usedLabelY.some((prev) => Math.abs(prev - y) < LABEL_GAP)) return false;
      usedLabelY.push(y);
      return true;
    };

    ctx.save();

    // 1. Shaded Order Block & Breaker zones
    for (const z of this.data.zones || []) {
      const yTop = this.series.priceToCoordinate(z.high);
      const yBot = this.series.priceToCoordinate(z.low);
      if (yTop == null || yBot == null) continue;
      const top = Math.min(yTop, yBot);
      const height = Math.max(2, Math.abs(yBot - yTop));
      if (top + height < 0 || top > size.height) continue;

      const xRaw = z.formed_ts ? this.pane.timeToX?.(z.formed_ts) : null;
      const x = xRaw != null && Number.isFinite(xRaw) ? Math.max(0, Math.min(size.width - 40, xRaw)) : 0;
      const w = Math.max(0, size.width - x);

      const isBull = z.kind === "BULLISH";
      const isBreaker = z.status === "BREAKER";
      const isFresh = z.status === "FRESH";
      const fill = isBull
        ? isFresh ? "rgba(38, 166, 154, 0.18)" : "rgba(38, 166, 154, 0.10)"
        : isFresh ? "rgba(239, 83, 80, 0.18)" : "rgba(239, 83, 80, 0.10)";
      const stroke = isBull ? "#26a69a" : "#ef5350";

      ctx.fillStyle = fill;
      ctx.fillRect(x, top, w, height);

      ctx.strokeStyle = stroke;
      ctx.lineWidth = isFresh ? 1.25 : 1;
      ctx.setLineDash(isBreaker ? [4, 3] : []);
      ctx.strokeRect(x, top, w, height);

      const midY = top + height / 2;
      if (midY >= 8 && midY <= size.height - 4 && canPlaceLabel(midY)) {
        const tfTag = z.tf && z.tf !== "auto" ? z.tf.toUpperCase() : "OB";
        const kindTag = isBreaker ? "BRK" : "OB";
        const statusTag = isBreaker ? "" : ` ${z.status}`;
        const conf = Array.isArray(z.confluence) && z.confluence.length ? ` [${z.confluence.slice(0, 2).join("+")}]` : "";
        const text = `${tfTag} ${kindTag}${statusTag}${conf}  ${fmtPrice(z.low)}–${fmtPrice(z.high)}`;
        ctx.font = `${isFresh ? "600 " : ""}10px -apple-system, Segoe UI, Roboto, sans-serif`;
        ctx.fillStyle = stroke;
        ctx.textAlign = "right";
        ctx.textBaseline = "middle";
        ctx.fillText(text, size.width - 6, midY);
      }
    }

    // 2. Bloomberg-style VAP & Prior-Day structural lines (POC, VAH, VAL, PDH, PDL)
    const vap = this.data.vap || {};
    for (const st of VAP_STYLE) {
      const price = vap[st.key];
      if (!Number.isFinite(price) || price <= 0) continue;
      const y = this.series.priceToCoordinate(price);
      if (y == null || y < 0 || y > size.height) continue;

      ctx.strokeStyle = st.color;
      ctx.lineWidth = st.width;
      ctx.setLineDash(st.dash);
      ctx.beginPath();
      ctx.moveTo(0, y);
      ctx.lineTo(size.width, y);
      ctx.stroke();

      if (canPlaceLabel(y)) {
        ctx.font = `${st.key === "poc" ? "600 " : ""}10px -apple-system, Segoe UI, Roboto, sans-serif`;
        ctx.fillStyle = st.color;
        ctx.textAlign = "right";
        ctx.textBaseline = "bottom";
        ctx.fillText(`${st.label} ${fmtPrice(price)}`, size.width - 6, y - 1);
      }
    }

    ctx.restore();
  }
}
