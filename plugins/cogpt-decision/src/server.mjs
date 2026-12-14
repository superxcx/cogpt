import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import crypto from "node:crypto";
import { fileURLToPath } from "node:url";
import { z } from "zod/v4";
import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { StdioServerTransport } from "@modelcontextprotocol/sdk/server/stdio.js";
import {
  registerAppTool,
  registerAppResource,
  RESOURCE_MIME_TYPE,
} from "@modelcontextprotocol/ext-apps/server";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const PLUGIN_ROOT = path.resolve(__dirname, "..");
const APP_URI = "ui://cogpt-decision/card.html";

function parseArg(prefix, fallback) {
  for (const arg of process.argv.slice(2)) {
    if (arg.startsWith(prefix)) {
      return arg.slice(prefix.length);
    }
  }
  return fallback;
}

const DATA_DIR = parseArg("--data-dir=", path.join(PLUGIN_ROOT, ".data"));
const CARDS_DIR = path.join(DATA_DIR, "cards");
const LOCKS_DIR = path.join(DATA_DIR, "locks");
const LEDGER_PATH =
  process.env.COGPT_DECISION_LEDGER ||
  parseArg("--ledger-path=", path.join(os.homedir(), ".askgpt", "decisions.jsonl"));

const TERMINAL_STATUSES = new Set(["answered", "timed_out", "superseded"]);
const SAFE_ID_RE = /^[a-zA-Z0-9._-]{3,80}$/;

function ensureDirs() {
  fs.mkdirSync(CARDS_DIR, { recursive: true });
  fs.mkdirSync(LOCKS_DIR, { recursive: true });
  fs.mkdirSync(path.dirname(LEDGER_PATH), { recursive: true });
}

function cardPath(cardId) {
  return path.join(CARDS_DIR, `${cardId}.json`);
}

function lockPath(cardId) {
  return path.join(LOCKS_DIR, `${cardId}.lock`);
}

function sleepMs(ms) {
  const sab = new SharedArrayBuffer(4);
  const ia = new Int32Array(sab);
  Atomics.wait(ia, 0, 0, ms);
}

/**
 * Per-card exclusive file lock using O_CREAT | O_EXCL so concurrent submit/cancel/timeout
 * calls on the same card strictly serialize and only one writer wins the terminal state.
 */
function withCardLock(cardId, fn, maxWaitMs = 3000) {
  ensureDirs();
  const lp = lockPath(cardId);
  const deadline = Date.now() + maxWaitMs;
  let fd = null;
  while (true) {
    try {
      fd = fs.openSync(lp, "wx");
      fs.writeFileSync(fd, `${process.pid} ${Date.now()}\n`);
      break;
    } catch (err) {
      if (err && err.code === "EEXIST") {
        // Reclaim stale lock older than 15s (crashed process safety)
        try {
          const st = fs.statSync(lp);
          if (Date.now() - st.mtimeMs > 15000) {
            fs.unlinkSync(lp);
            continue;
          }
        } catch {
          // ignore race on stat/unlink
        }
        if (Date.now() >= deadline) {
          throw new Error(`Timed out acquiring lock for card ${cardId}`);
        }
        sleepMs(15);
        continue;
      }
      throw err;
    }
  }
  try {
    return fn();
  } finally {
    try {
      if (fd !== null) fs.closeSync(fd);
    } catch {
      // ignore
    }
    try {
      fs.unlinkSync(lp);
    } catch {
      // ignore
    }
  }
}

function readCardRaw(cardId) {
  const p = cardPath(cardId);
  if (!fs.existsSync(p)) return null;
  try {
    return JSON.parse(fs.readFileSync(p, "utf-8"));
  } catch {
    return null;
  }
}

function writeCardAtomic(card) {
  ensureDirs();
  const p = cardPath(card.card_id);
  const tmp = `${p}.${process.pid}.${crypto.randomBytes(3).toString("hex")}.tmp`;
  fs.writeFileSync(tmp, JSON.stringify(card, null, 2), "utf-8");
  fs.renameSync(tmp, p);
}

/**
 * Prune ONLY terminal cards beyond maxTerminal so active pending / manual_only cards
 * are NEVER evicted.
 */
function pruneTerminalCards(maxTerminal = 200) {
  try {
    ensureDirs();
    const files = fs.readdirSync(CARDS_DIR).filter((f) => f.endsWith(".json"));
    const terminals = [];
    for (const f of files) {
      const full = path.join(CARDS_DIR, f);
      try {
        const c = JSON.parse(fs.readFileSync(full, "utf-8"));
        if (c && TERMINAL_STATUSES.has(c.status)) {
          terminals.push({ full, ts: c.answered_at || c.created_at || 0 });
        }
      } catch {
        // ignore corrupt entry
      }
    }
    if (terminals.length <= maxTerminal) return;
    terminals.sort((a, b) => b.ts - a.ts);
    for (const old of terminals.slice(maxTerminal)) {
      try {
        fs.unlinkSync(old.full);
      } catch {
        // ignore
      }
    }
  } catch {
    // non-fatal
  }
}

function appendLedger(entry) {
  try {
    ensureDirs();
    const rec = {
      ts: Math.floor(Date.now() / 1000),
      iso: new Date().toISOString(),
      ...entry,
    };
    fs.appendFileSync(LEDGER_PATH, JSON.stringify(rec) + "\n", "utf-8");
  } catch {
    // never crash decision flow on ledger append failure
  }
}

function loadCardHtml() {
  const htmlPath = process.env.COGPT_DECISION_HTML || path.join(PLUGIN_ROOT, "dist", "card.html");
  if (!fs.existsSync(htmlPath)) {
    return "<!doctype html><html><body><p>cogpt-decision UI bundle not found. Run build.mjs.</p></body></html>";
  }
  return fs.readFileSync(htmlPath, "utf-8");
}

function buildRecommendedAnswers(card) {
  const selected = {};
  for (const q of card.questions) {
    selected[q.id] = q.options.length > 0 ? [q.options[0]] : [];
  }
  return {
    selected,
    note: "",
    // Option B policy: timeout settles THIS card only; does NOT grant ongoing unattended mode
    enable_unattended: false,
    source: "timeout_settle_card_only",
  };
}

function validateSelection(card, selected) {
  if (!selected || typeof selected !== "object") {
    return { ok: false, error: "selected must be an object mapping question id -> option array" };
  }
  const qMap = new Map(card.questions.map((q) => [q.id, q]));
  const cleaned = {};
  for (const key of Object.keys(selected)) {
    if (!qMap.has(key)) {
      return { ok: false, error: `Unknown question id: ${key}` };
    }
  }
  for (const q of card.questions) {
    const raw = selected[q.id];
    if (!Array.isArray(raw) || raw.length === 0) {
      return { ok: false, error: `Question ${q.id} requires at least one selected option` };
    }
    const dedup = [];
    const seen = new Set();
    for (const item of raw) {
      if (typeof item !== "string" || !q.options.includes(item)) {
        return { ok: false, error: `Invalid option for ${q.id}: ${String(item)}` };
      }
      if (!seen.has(item)) {
        seen.add(item);
        dedup.push(item);
      }
    }
    if (!q.multi_select && dedup.length !== 1) {
      return { ok: false, error: `Single-select question ${q.id} must have exactly 1 option` };
    }
    cleaned[q.id] = dedup;
  }
  return { ok: true, selected: cleaned };
}

function summarizeCardForLedger(card) {
  const items = [];
  const sel = card.answers?.selected || {};
  for (const q of card.questions || []) {
    items.push({
      question: q.question,
      chosen: sel[q.id] || [],
    });
  }
  let mode = "manual_submit";
  if (card.status === "timed_out") {
    mode = "timeout_recommend";
  } else if (card.status === "superseded") {
    mode = "chat_superseded";
  } else if (card.answers?.enable_unattended) {
    mode = "manual_enable_unattended";
  }
  return {
    event: "card_settled",
    card_id: card.card_id,
    decision_version: card.decision_version,
    conv_id: card.conversation_id || "",
    project_dir: card.project_dir || "",
    title: card.title,
    summary: card.summary || "",
    status: card.status,
    mode,
    enable_unattended: Boolean(card.answers?.enable_unattended),
    items,
    note: card.answers?.note || "",
    superseded_reason: card.superseded_reason || "",
  };
}

const server = new McpServer({
  name: "cogpt-decision",
  version: "0.2.0",
});

registerAppResource(
  server,
  "cogpt Decision Card",
  APP_URI,
  {
    description: "Interactive inline decision card with optional single-card timeout settlement.",
    mimeType: RESOURCE_MIME_TYPE,
    _meta: {
      ui: {
        prefersBorder: true,
      },
    },
  },
  async () => ({
    contents: [
      {
        uri: APP_URI,
        mimeType: RESOURCE_MIME_TYPE,
        text: loadCardHtml(),
      },
    ],
  })
);

const QuestionInputSchema = z.object({
  question: z.string().min(1).describe("The question text shown to the user."),
  options: z
    .array(z.string().min(1))
    .min(2)
    .max(8)
    .describe("Option labels. Put the recommended choice first, prefixed with '(Recommended)' or '（推荐）'."),
  multi_select: z.boolean().optional().default(false).describe("Allow selecting multiple options."),
});

registerAppTool(
  server,
  "present_decision_card",
  {
    title: "Show Decision Card",
    description:
      "Render an inline interactive decision card in the conversation. Defaults to SAFE MANUAL-ONLY (timeout_sec=0, allow_timeout_settle=false, allow_unattended=false). " +
      "Policy: timeout ONLY settles THIS card using recommended choices and NEVER automatically enables ongoing unattended mode; ongoing unattended mode requires explicit user action (clicking the button or saying so in chat). " +
      "CRITICAL CALL ORDER when timeout_sec > 0: generate a unique card_id first (e.g. 'dc-20261206-abc123'), call schedule(DurationSeconds=timeout_sec+3, TimerCondition='any', Prompt referencing that exact card_id) BEFORE calling present_decision_card(card_id=...), and make present_decision_card the VERY LAST tool call of your turn so the card stays expanded. " +
      "CRITICAL LAYOUT ORDER: Output all explanations, tables, and summaries BEFORE calling present_decision_card (in the same assistant message before the tool call or earlier). After present_decision_card returns, reply with AT MOST 1 short sentence (<=20 chars, e.g. '请在上方决策卡拍板。') and NEVER write reports or tables below the card so it stays at the bottom of the chat.",
    inputSchema: z.object({
      card_id: z
        .string()
        .regex(SAFE_ID_RE, "card_id must be 3-80 chars of [a-zA-Z0-9._-]")
        .optional()
        .describe("Pre-generated unique card ID shared with the schedule timer (strongly recommended when timeout_sec > 0)."),
      conversation_id: z
        .string()
        .optional()
        .default("")
        .describe("Current Antigravity conversation ID for dashboard attribution."),
      project_dir: z
        .string()
        .optional()
        .default("")
        .describe("Current project directory path for dashboard attribution."),
      title: z.string().optional().default("方案拍板与确认").describe("Card header title."),
      summary: z.string().optional().default("").describe("Short 1-2 line context summary above questions."),
      questions: z.array(QuestionInputSchema).min(1).max(6).describe("One or more decision questions."),
      timeout_sec: z
        .number()
        .int()
        .min(0)
        .max(3600)
        .optional()
        .default(0)
        .describe("Single-card timeout in seconds (0 = manual only, default 0; use 600 for 10-min auto-settle of THIS card). Must be 0 for plan-only or safety redlines."),
      allow_timeout_settle: z
        .boolean()
        .optional()
        .default(false)
        .describe("Must be explicitly true (along with timeout_sec > 0) to allow server-side timeout settlement of THIS card."),
      allow_unattended: z
        .boolean()
        .optional()
        .default(false)
        .describe("Must be explicitly true to show the manual one-click '全部按推荐开启托管' button on this card. Must be false for plan-only or safety redlines."),
    }),
    _meta: {
      ui: {
        resourceUri: APP_URI,
      },
    },
  },
  async (args) => {
    const now = Math.floor(Date.now() / 1000);
    const cardId = args.card_id || `dc-${now}-${crypto.randomBytes(4).toString("hex")}`;
    const allowTimeout = Boolean(args.allow_timeout_settle) && (args.timeout_sec ?? 0) > 0;
    const timeoutSec = allowTimeout ? args.timeout_sec : 0;

    const created = withCardLock(cardId, () => {
      const existing = readCardRaw(cardId);
      if (existing) {
        return { error: `Card ID already exists: ${cardId}` };
      }
      const card = {
        card_id: cardId,
        conversation_id: args.conversation_id || "",
        project_dir: args.project_dir || "",
        title: args.title || "方案拍板与确认",
        summary: args.summary || "",
        questions: args.questions.map((q, idx) => ({
          id: `q${idx + 1}`,
          question: q.question,
          options: q.options,
          multi_select: Boolean(q.multi_select),
        })),
        timeout_sec: timeoutSec,
        allow_timeout_settle: allowTimeout,
        allow_unattended: Boolean(args.allow_unattended),
        created_at: now,
        expires_at: allowTimeout ? now + timeoutSec : 0,
        status: allowTimeout ? "pending" : "manual_only",
        decision_version: 0,
        answers: null,
        answered_at: null,
        superseded_reason: "",
      };
      writeCardAtomic(card);
      return { card };
    });

    if (created.error) {
      return {
        isError: true,
        content: [{ type: "text", text: created.error }],
      };
    }

    pruneTerminalCards(200);

    const c = created.card;
    const instructions = allowTimeout
      ? `Inline decision card ${c.card_id} created (timeout_sec=${c.timeout_sec}, expires_at=${c.expires_at}, single-card timeout settle only). End your turn NOW without calling any more tools so the inline card stays expanded. CRITICAL LAYOUT: The card is rendered ABOVE your next message — reply with AT MOST 1 short sentence (<=20 chars, e.g. '请在上方决策卡拍板。') and DO NOT write summaries, tables, or explanations below the card. When notified of user submit, verify via resolve_decision_card(card_id='${c.card_id}') and cancel the pending timer. If the timer fires first, call resolve_decision_card(card_id='${c.card_id}', mark_timed_out=true).`
      : `Inline decision card ${c.card_id} created (manual only, no auto-timeout). End your turn NOW without calling any more tools so the inline card stays expanded. CRITICAL LAYOUT: The card is rendered ABOVE your next message — reply with AT MOST 1 short sentence (<=20 chars, e.g. '请在上方决策卡拍板。') and DO NOT write summaries, tables, or explanations below the card.`;

    return {
      content: [{ type: "text", text: instructions }],
      structuredContent: c,
    };
  }
);

server.registerTool(
  "resolve_decision_card",
  {
    title: "Resolve or Close Decision Card",
    description:
      "Read authoritative persisted state of a decision card by explicit card_id (no 'latest' alias). " +
      "Pass mark_timed_out=true ONLY when the scheduled timer fires: server enforces now >= expires_at (returns remaining_sec if early) and ONLY settles THIS card if still 'pending' and allow_timeout_settle=true (never enables ongoing unattended mode automatically). " +
      "Pass supersede_reason (non-empty) when the user explicitly answered or cancelled in chat text without clicking the card.",
    inputSchema: z.object({
      card_id: z.string().regex(SAFE_ID_RE).describe("Explicit card_id to resolve."),
      mark_timed_out: z
        .boolean()
        .optional()
        .default(false)
        .describe("Set true ONLY when the scheduled timer wakes up; server checks now >= expires_at before settling."),
      supersede_reason: z
        .string()
        .optional()
        .default("")
        .describe("Non-empty reason to close a pending/manual_only card as 'superseded' when the user answered directly in chat."),
    }),
  },
  async ({ card_id, mark_timed_out, supersede_reason }) => {
    const out = withCardLock(card_id, () => {
      const card = readCardRaw(card_id);
      if (!card) {
        return { notFound: true };
      }
      const now = Math.floor(Date.now() / 1000);

      // 1. Explicit chat supersede (only if not already terminal)
      if (supersede_reason && supersede_reason.trim() && !TERMINAL_STATUSES.has(card.status)) {
        card.status = "superseded";
        card.answered_at = now;
        card.decision_version = (card.decision_version || 0) + 1;
        card.superseded_reason = supersede_reason.trim();
        writeCardAtomic(card);
        // Manual chat supersede is NOT logged to unattended decision ledger
        return {
          card,
          accepted: true,
          early: false,
          remaining_sec: 0,
        };
      }

      // 2. Timer settlement request (strictly enforces expires_at & single-card policy)
      if (mark_timed_out) {
        if (TERMINAL_STATUSES.has(card.status)) {
          return { card, accepted: false, early: false, remaining_sec: 0 };
        }
        if (card.status === "manual_only" || !card.allow_timeout_settle || card.timeout_sec <= 0) {
          return { card, accepted: false, early: false, remaining_sec: 0 };
        }
        if (now < (card.expires_at || 0)) {
          return {
            card,
            accepted: false,
            early: true,
            remaining_sec: (card.expires_at || 0) - now,
          };
        }
        card.status = "timed_out";
        card.answered_at = now;
        card.decision_version = (card.decision_version || 0) + 1;
        card.answers = buildRecommendedAnswers(card);
        writeCardAtomic(card);
        appendLedger(summarizeCardForLedger(card));
        return { card, accepted: true, early: false, remaining_sec: 0 };
      }

      const rem = card.status === "pending" && card.expires_at ? Math.max(0, card.expires_at - now) : 0;
      return { card, accepted: false, early: false, remaining_sec: rem };
    });

    if (out.notFound) {
      return {
        isError: true,
        content: [{ type: "text", text: `Card not found: ${card_id}` }],
      };
    }

    const payload = {
      accepted: out.accepted,
      early: out.early,
      remaining_sec: out.remaining_sec,
      decision_version: out.card.decision_version,
      card: out.card,
    };
    return {
      content: [{ type: "text", text: JSON.stringify(payload, null, 2) }],
      structuredContent: payload,
    };
  }
);

server.registerTool(
  "log_unattended_decision",
  {
    title: "Log Unattended Mode Decision",
    description:
      "Append a non-card decision made during user-authorized unattended mode (auto-adopted reversible item or skipped item waiting for final review) into ~/.askgpt/decisions.jsonl so it appears in the monitoring dashboard ledger.",
    inputSchema: z.object({
      conversation_id: z.string().optional().default(""),
      project_dir: z.string().optional().default(""),
      mode: z.enum(["unattended_auto", "unattended_skipped"]).describe("Whether this item was auto-adopted or skipped for final user approval."),
      title: z.string().min(1).describe("Short decision title."),
      chosen: z.string().min(1).describe("Chosen recommended option or skip action."),
      reason: z.string().optional().default("").describe("Brief rationale or condition."),
      reversible: z.boolean().optional().default(true).describe("Whether this decision is easily reversible."),
    }),
  },
  async (args) => {
    const entry = {
      event: "unattended_decision",
      card_id: "",
      decision_version: 1,
      conv_id: args.conversation_id || "",
      project_dir: args.project_dir || "",
      title: args.title,
      summary: args.reason || "",
      status: args.mode === "unattended_auto" ? "auto_adopted" : "skipped",
      mode: args.mode,
      enable_unattended: true,
      reversible: Boolean(args.reversible),
      items: [{ question: args.title, chosen: [args.chosen] }],
      note: args.reason || "",
    };
    appendLedger(entry);
    return {
      content: [{ type: "text", text: `Logged ${args.mode} decision: ${args.title} -> ${args.chosen}` }],
      structuredContent: entry,
    };
  }
);

// App-only tools (hidden from model, callable only by the inline iframe UI)
registerAppTool(
  server,
  "app_get_card",
  {
    title: "Get Card State",
    description: "Fetch latest persisted card state for UI hydration.",
    inputSchema: z.object({
      card_id: z.string().regex(SAFE_ID_RE),
    }),
    _meta: {
      ui: {
        visibility: ["app"],
      },
    },
  },
  async ({ card_id }) => {
    const card = readCardRaw(card_id);
    if (!card) {
      return {
        isError: true,
        content: [{ type: "text", text: `Card not found: ${card_id}` }],
      };
    }
    return {
      content: [{ type: "text", text: JSON.stringify(card) }],
      structuredContent: card,
    };
  }
);

registerAppTool(
  server,
  "app_submit_card",
  {
    title: "Submit Card Decision",
    description: "Atomically validate and persist user decision from the inline card. Returns accepted=true only if this call won the terminal transition.",
    inputSchema: z.object({
      card_id: z.string().regex(SAFE_ID_RE),
      selected: z.record(z.string(), z.array(z.string())),
      note: z.string().optional().default(""),
      enable_unattended: z.boolean().optional().default(false),
    }),
    _meta: {
      ui: {
        visibility: ["app"],
      },
    },
  },
  async ({ card_id, selected, note, enable_unattended }) => {
    const out = withCardLock(card_id, () => {
      const card = readCardRaw(card_id);
      if (!card) {
        return { notFound: true };
      }
      if (TERMINAL_STATUSES.has(card.status)) {
        return {
          accepted: false,
          reason: `already_${card.status}`,
          decision_version: card.decision_version,
          card,
        };
      }
      const check = validateSelection(card, selected);
      if (!check.ok) {
        return { validationError: check.error };
      }
      // Enforce server-side authorization: never honor enable_unattended unless card permits it
      const grantedUnattended = Boolean(card.allow_unattended && enable_unattended);
      card.status = "answered";
      card.answered_at = Math.floor(Date.now() / 1000);
      card.decision_version = (card.decision_version || 0) + 1;
      card.answers = {
        selected: check.selected,
        note: String(note || "").slice(0, 1000),
        enable_unattended: grantedUnattended,
        source: grantedUnattended ? "user_recommend_unattended" : "user_submit",
      };
      writeCardAtomic(card);
      // Only record into unattended ledger when user explicitly enabled unattended mode via this card
      if (grantedUnattended) {
        appendLedger(summarizeCardForLedger(card));
      }
      return {
        accepted: true,
        reason: "ok",
        decision_version: card.decision_version,
        card,
      };
    });

    if (out.notFound) {
      return {
        isError: true,
        content: [{ type: "text", text: `Card not found: ${card_id}` }],
      };
    }
    if (out.validationError) {
      return {
        isError: true,
        content: [{ type: "text", text: out.validationError }],
      };
    }

    return {
      content: [{ type: "text", text: JSON.stringify(out) }],
      structuredContent: out,
    };
  }
);

registerAppTool(
  server,
  "app_cancel_timeout",
  {
    title: "Cancel Auto-Timeout (Switch to Manual Only)",
    description: "One-way switch from pending countdown to manual_only so backend timers will never auto-settle this card.",
    inputSchema: z.object({
      card_id: z.string().regex(SAFE_ID_RE),
    }),
    _meta: {
      ui: {
        visibility: ["app"],
      },
    },
  },
  async ({ card_id }) => {
    const out = withCardLock(card_id, () => {
      const card = readCardRaw(card_id);
      if (!card) return { notFound: true };
      if (card.status === "pending") {
        card.status = "manual_only";
        card.allow_timeout_settle = false;
        card.timeout_sec = 0;
        card.expires_at = 0;
        writeCardAtomic(card);
        return { accepted: true, card };
      }
      return { accepted: false, card };
    });

    if (out.notFound) {
      return {
        isError: true,
        content: [{ type: "text", text: `Card not found: ${card_id}` }],
      };
    }
    return {
      content: [{ type: "text", text: JSON.stringify(out) }],
      structuredContent: out,
    };
  }
);

const transport = new StdioServerTransport();
await server.connect(transport);
