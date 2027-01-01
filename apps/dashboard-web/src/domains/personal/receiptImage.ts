import perduraMark from "@/assets/perdura-mark.svg?inline";
import { RECEIPT_WORK_ITEM_LINES, partsText, type ReceiptLine } from "./receiptModel";

const WIDTH = 448;
const PAD = 24;
const SCALE = 2;
const SIZE = 12.5;
const LEADING = 19;
const NOTCH = 10;
const MARK_SIZE = 20;

type Tone = "text" | "quiet" | "ok" | "ask" | "bad" | "rule";
export type DrawOp =
  | Readonly<{ kind: "text"; x: number; y: number; text: string; tone: Tone; bold?: boolean }>
  | Readonly<{ kind: "rule"; y: number }>
  | Readonly<{ kind: "mark"; x: number; y: number }>
  | Readonly<{ kind: "stamp"; x: number; y: number; width: number; text: string; tone: Tone }>;

type Measure = (text: string, bold: boolean) => number;

/** Break text into lines no wider than the width; CJK text breaks between characters. */
export function wrapText(text: string, width: number, measure: Measure, bold = false): string[] {
  const tokens = text.match(/[⺀-鿿＀-￯]|\s+|[^\s⺀-鿿＀-￯]+/g) ?? [];
  const lines: string[] = [];
  let current = "";
  for (const token of tokens) {
    if (token.trim() === "") {
      if (current !== "") current += token;
      continue;
    }
    if (current !== "" && measure(current + token, bold) > width) {
      lines.push(current.trimEnd());
      current = "";
    }
    if (measure(token, bold) <= width) {
      current += token;
      continue;
    }
    for (const character of token) {
      if (current !== "" && measure(current + character, bold) > width) {
        lines.push(current);
        current = "";
      }
      current += character;
    }
  }
  if (current.trim() !== "" || lines.length === 0) lines.push(current.trimEnd());
  return lines;
}

/** Position every line of the receipt on a fixed-width sheet. */
export function layoutReceipt(lines: readonly ReceiptLine[], measure: Measure): { ops: DrawOp[]; height: number } {
  const ops: DrawOp[] = [];
  const inner = WIDTH - PAD * 2;
  const timeWidth = Math.max(0, ...lines.map(line => line.kind === "row" ? measure(line.time, false) : 0));
  const indent = timeWidth === 0 ? 0 : timeWidth + 10;
  let y = PAD;
  const block = (rows: readonly string[], x: number, tone: Tone, bold = false) => {
    for (const row of rows) { ops.push({ kind: "text", x, y: y + LEADING * 0.75, text: row, tone, bold }); y += LEADING; }
  };
  for (const line of lines) {
    switch (line.kind) {
      case "title": {
        const stamp = line.stamp.toLocaleUpperCase();
        const stampWidth = measure(stamp, true) + 24;
        ops.push(
          { kind: "mark", x: PAD, y: y + 3 },
          { kind: "text", x: PAD + MARK_SIZE + 6, y: y + 17, text: line.brand, tone: "text", bold: true },
          { kind: "stamp", x: WIDTH - PAD - stampWidth, y, width: stampWidth, text: stamp, tone: line.tone === "plain" ? "text" : line.tone },
        );
        y += 32;
        block(wrapText(line.title, inner, measure), PAD, "quiet");
        break;
      }
      case "rule": y += 8; ops.push({ kind: "rule", y }); y += 10; break;
      case "label": block(wrapText(line.text, inner, measure), PAD, "quiet"); break;
      case "work_item": {
        const rows = line.text.split(/\r\n|[\r\n]/).flatMap(paragraph => wrapText(paragraph, inner, measure));
        const shown = rows.slice(0, RECEIPT_WORK_ITEM_LINES);
        if (rows.length > shown.length) {
          const last = Array.from(shown[shown.length - 1] ?? "");
          while (last.length > 0 && measure(`${last.join("")}…`, false) > inner) last.pop();
          shown[shown.length - 1] = `${last.join("").trimEnd()}…`;
        }
        block(shown, PAD, "text");
        break;
      }
      case "row": {
        ops.push({ kind: "text", x: PAD, y: y + LEADING * 0.75, text: line.time, tone: "quiet" });
        block(wrapText(partsText(line.parts), inner - indent, measure), PAD + indent, line.tone === "stop" ? "bad" : line.tone === "ask" ? "ask" : "text");
        break;
      }
      case "item": block(wrapText(`${line.title} · ${line.detail}`, inner, measure, true), PAD, "ok", true); break;
      case "figures": {
        const gap = 8;
        const unit = (inner - gap * (line.totals.length - 1)) / 4;
        const widths = [unit, unit * 0.6, unit, unit * 1.4];
        y += gap;
        const top = y;
        const labels = line.totals.map((total, index) => wrapText(total.label, widths[index] ?? unit, measure));
        const valueTop = top + Math.max(...labels.map(rows => rows.length)) * LEADING;
        let bottom = valueTop;
        let x = PAD;
        for (const [index, total] of line.totals.entries()) {
          const width = widths[index] ?? unit;
          y = top;
          block(labels[index], x, "quiet");
          y = valueTop;
          block(wrapText(total.value, width, measure, true), x, "text", true);
          if (total.secondValue !== undefined) block(wrapText(total.secondValue, width, measure, true), x, "text", true);
          if (total.secondLine !== undefined) block(wrapText(total.secondLine, width, measure), x, "quiet");
          bottom = Math.max(bottom, y);
          x += width + gap;
        }
        y = bottom;
        break;
      }
      case "why": block(wrapText(line.text, inner, measure), PAD, "text"); break;
    }
  }
  return { ops, height: y + PAD + NOTCH };
}

function token(root: CSSStyleDeclaration, name: string, fallback: string): string {
  const value = root.getPropertyValue(name).trim();
  return value === "" ? fallback : value;
}

/**
 * The printed paper's own palette: a saved or shared receipt is white paper
 * with dark ink whatever theme the page shows, so these are the light theme's
 * values rather than the page's current tokens.
 */
const PAPER = "#ffffff";
const INK: Readonly<Record<Tone, string>> = {
  text: "#202631", quiet: "#596371", ok: "#1f4d3f", ask: "#935800", bad: "#9f5042", rule: "#c9ced6",
};

/** The receipt as a PNG, drawn from the same lines the page and the text read. */
export async function renderReceiptImage(lines: readonly ReceiptLine[]): Promise<Blob> {
  const root = getComputedStyle(document.documentElement);
  const family = token(root, "--font-mono", "monospace");
  const mark = new Image();
  mark.src = perduraMark;
  await Promise.all([mark.decode(), document.fonts?.load(`${SIZE}px ${family}`).catch(() => undefined)]);
  const canvas = document.createElement("canvas");
  const context = canvas.getContext("2d");
  if (context === null) throw new Error("Canvas is unavailable");
  const font = (bold: boolean) => `${bold ? 700 : 400} ${SIZE}px ${family}`;
  const measure: Measure = (text, bold) => { context.font = font(bold); return context.measureText(text).width; };
  const { ops, height } = layoutReceipt(lines, measure);
  canvas.width = WIDTH * SCALE;
  canvas.height = Math.ceil(height) * SCALE;
  context.scale(SCALE, SCALE);
  const colors = INK;
  context.fillStyle = PAPER;
  context.beginPath();
  context.moveTo(0, 0);
  context.lineTo(WIDTH, 0);
  context.lineTo(WIDTH, height - NOTCH / 2);
  for (let x = WIDTH; x > 0; x -= NOTCH) { context.lineTo(x - NOTCH / 2, height); context.lineTo(Math.max(0, x - NOTCH), height - NOTCH / 2); }
  context.closePath();
  context.fill();
  for (const op of ops) {
    if (op.kind === "rule") {
      context.strokeStyle = colors.rule; context.setLineDash([4, 3]); context.lineWidth = 1;
      context.beginPath(); context.moveTo(PAD, op.y); context.lineTo(WIDTH - PAD, op.y); context.stroke(); context.setLineDash([]);
    } else if (op.kind === "mark") {
      context.drawImage(mark, op.x, op.y, MARK_SIZE, MARK_SIZE);
    } else if (op.kind === "stamp") {
      context.save();
      context.translate(op.x + op.width / 2, op.y + 13); context.rotate(-0.05);
      context.strokeStyle = colors[op.tone]; context.fillStyle = colors[op.tone]; context.lineWidth = 2;
      context.strokeRect(-op.width / 2, -13, op.width, 26);
      context.font = font(true); context.textAlign = "center"; context.textBaseline = "middle";
      context.fillText(op.text, 0, 1);
      context.restore();
    } else {
      context.font = font(op.bold === true); context.fillStyle = colors[op.tone]; context.textAlign = "left"; context.textBaseline = "alphabetic";
      context.fillText(op.text, op.x, op.y);
    }
  }
  return new Promise((resolve, reject) => canvas.toBlob(blob => blob === null ? reject(new Error("The image could not be made")) : resolve(blob), "image/png"));
}
