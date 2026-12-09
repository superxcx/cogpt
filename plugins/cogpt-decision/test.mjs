import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

function spawnServer(dataDir, ledgerPath) {
  const proc = spawn(
    "bash",
    [path.join(process.cwd(), "bin/decision-server"), `--data-dir=${dataDir}`, `--ledger-path=${ledgerPath}`],
    { stdio: ["pipe", "pipe", "pipe"] }
  );
  let buf = "";
  const pending = new Map();
  proc.stdout.on("data", (chunk) => {
    buf += chunk.toString("utf-8");
    let idx;
    while ((idx = buf.indexOf("\n")) >= 0) {
      const line = buf.slice(0, idx).trim();
      buf = buf.slice(idx + 1);
      if (!line) continue;
      const msg = JSON.parse(line);
      if (msg.id !== undefined && pending.has(msg.id)) {
        const fn = pending.get(msg.id);
        pending.delete(msg.id);
        fn(msg);
      }
    }
  });
  proc.stderr.on("data", (d) => process.stderr.write("SRV_ERR: " + d.toString()));
  let seq = 1;
  function rpc(method, params) {
    const id = seq++;
    return new Promise((resolve, reject) => {
      const t = setTimeout(() => reject(new Error(`RPC timeout: ${method}`)), 5000);
      pending.set(id, (msg) => { clearTimeout(t); resolve(msg); });
      proc.stdin.write(JSON.stringify({ jsonrpc: "2.0", id, method, params }) + "\n");
    });
  }
  async function init() {
    const r = await rpc("initialize", {
      protocolVersion: "2025-03-26",
      capabilities: {},
      clientInfo: { name: "test", version: "0.2" },
    });
    assert.ok(!r.error, JSON.stringify(r.error));
    proc.stdin.write(JSON.stringify({ jsonrpc: "2.0", method: "notifications/initialized" }) + "\n");
  }
  function callTool(name, args) {
    return rpc("tools/call", { name, arguments: args });
  }
  return { proc, init, rpc, callTool };
}

async function waitUntilEpoch(targetSec) {
  while (Math.floor(Date.now() / 1000) < targetSec) {
    await new Promise((r) => setTimeout(r, 100));
  }
  await new Promise((r) => setTimeout(r, 50));
}

const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "cogpt-dec-v2-"));
const ledgerPath = path.join(tmpDir, "decisions.jsonl");

try {
  const s1 = spawnServer(tmpDir, ledgerPath);
  const s2 = spawnServer(tmpDir, ledgerPath);
  await Promise.all([s1.init(), s2.init()]);

  // 1. Default manual safety + server authorization & answer validation
  const m1 = await s1.callTool("present_decision_card", {
    card_id: "dc-manual-1",
    conversation_id: "conv-a",
    title: "Manual Safe Card",
    questions: [{ question: "Choose?", options: ["(Recommended) A", "B"] }],
  });
  assert.equal(m1.result.structuredContent.status, "manual_only");
  assert.equal(m1.result.structuredContent.timeout_sec, 0);
  assert.equal(m1.result.structuredContent.allow_unattended, false);

  // Invalid option rejected
  const badOpt = await s1.callTool("app_submit_card", {
    card_id: "dc-manual-1",
    selected: { q1: ["FAKE_OPTION"] },
  });
  assert.equal(badOpt.result.isError, true);

  // Single-select with 2 options rejected
  const badMulti = await s1.callTool("app_submit_card", {
    card_id: "dc-manual-1",
    selected: { q1: ["(Recommended) A", "B"] },
  });
  assert.equal(badMulti.result.isError, true);

  // Manual submit requesting enable_unattended=true MUST be downgraded to false because allow_unattended=false,
  // and plain manual submit MUST NOT write to unattended ledger
  const okManual = await s1.callTool("app_submit_card", {
    card_id: "dc-manual-1",
    selected: { q1: ["B"] },
    enable_unattended: true,
  });
  assert.equal(okManual.result.structuredContent.accepted, true);
  assert.equal(okManual.result.structuredContent.card.answers.enable_unattended, false);
  assert.equal(fs.existsSync(ledgerPath), false, "plain manual submit must NOT log to unattended ledger");

  // 2. Early timeout blocked (now < expires_at), then real timeout after expires_at settles THIS card ONLY (Option B)
  const t1 = await s1.callTool("present_decision_card", {
    card_id: "dc-timeout-1",
    conversation_id: "conv-a",
    title: "Timeout Card",
    questions: [{ question: "Proceed?", options: ["(Recommended) Yes", "No"] }],
    timeout_sec: 2,
    allow_timeout_settle: true,
    allow_unattended: true,
  });
  assert.equal(t1.result.structuredContent.status, "pending");

  const early = await s1.callTool("resolve_decision_card", {
    card_id: "dc-timeout-1",
    mark_timed_out: true,
  });
  assert.equal(early.result.structuredContent.accepted, false);
  assert.equal(early.result.structuredContent.early, true);
  assert.ok(early.result.structuredContent.remaining_sec >= 1);
  assert.equal(early.result.structuredContent.card.status, "pending");

  // Wait for expiry
  await waitUntilEpoch(t1.result.structuredContent.expires_at);
  const settled = await s1.callTool("resolve_decision_card", {
    card_id: "dc-timeout-1",
    mark_timed_out: true,
  });
  assert.equal(settled.result.structuredContent.accepted, true);
  assert.equal(settled.result.structuredContent.card.status, "timed_out");
  assert.equal(settled.result.structuredContent.card.answers.enable_unattended, false, "Option B: timeout must NOT enable ongoing unattended mode");
  assert.equal(settled.result.structuredContent.card.answers.selected.q1[0], "(Recommended) Yes");

  // Late user click after timeout gets accepted=false and sees authoritative timed_out state
  const lateClick = await s1.callTool("app_submit_card", {
    card_id: "dc-timeout-1",
    selected: { q1: ["No"] },
  });
  assert.equal(lateClick.result.structuredContent.accepted, false);
  assert.equal(lateClick.result.structuredContent.card.status, "timed_out");
  assert.equal(lateClick.result.structuredContent.card.answers.selected.q1[0], "(Recommended) Yes");

  // 3. Two parallel sessions settle two cards independently (no 'latest' collision)
  const [aCard] = await Promise.all([
    s1.callTool("present_decision_card", {
      card_id: "dc-sess-A",
      conversation_id: "conv-A",
      title: "Session A",
      questions: [{ question: "A?", options: ["(Recommended) A1", "A2"] }],
      timeout_sec: 1,
      allow_timeout_settle: true,
      allow_unattended: true,
    }),
    s2.callTool("present_decision_card", {
      card_id: "dc-sess-B",
      conversation_id: "conv-B",
      title: "Session B",
      questions: [{ question: "B?", options: ["(Recommended) B1", "B2"] }],
      timeout_sec: 1,
      allow_timeout_settle: true,
      allow_unattended: true,
    }),
  ]);
  const bSubmit = await s2.callTool("app_submit_card", {
    card_id: "dc-sess-B",
    selected: { q1: ["B2"] },
    enable_unattended: true,
  });
  assert.equal(bSubmit.result.structuredContent.accepted, true);
  assert.equal(bSubmit.result.structuredContent.card.answers.enable_unattended, true);
  await waitUntilEpoch(aCard.result.structuredContent.expires_at);
  const aResolve = await s1.callTool("resolve_decision_card", { card_id: "dc-sess-A", mark_timed_out: true });
  const bResolve = await s2.callTool("resolve_decision_card", { card_id: "dc-sess-B", mark_timed_out: true });
  assert.equal(aResolve.result.structuredContent.card.status, "timed_out");
  assert.equal(bResolve.result.structuredContent.card.status, "answered");
  assert.equal(bResolve.result.structuredContent.card.answers.selected.q1[0], "B2");

  // 4. Same-card concurrent submit vs timeout race across two server processes -> strictly ONE winner
  const raceCard = await s1.callTool("present_decision_card", {
    card_id: "dc-race-1",
    conversation_id: "conv-race",
    title: "Race Card",
    questions: [{ question: "Race?", options: ["(Recommended) R1", "R2"] }],
    timeout_sec: 1,
    allow_timeout_settle: true,
    allow_unattended: false,
  });
  await waitUntilEpoch(raceCard.result.structuredContent.expires_at);
  const [raceSubmit, raceTimeout] = await Promise.all([
    s1.callTool("app_submit_card", { card_id: "dc-race-1", selected: { q1: ["R2"] } }),
    s2.callTool("resolve_decision_card", { card_id: "dc-race-1", mark_timed_out: true }),
  ]);
  const wins = [raceSubmit.result.structuredContent.accepted, raceTimeout.result.structuredContent.accepted].filter(Boolean);
  assert.equal(wins.length, 1, "Exactly one actor must win same-card race");
  assert.equal(raceSubmit.result.structuredContent.card.status, raceTimeout.result.structuredContent.card.status);
  assert.equal(raceSubmit.result.structuredContent.card.decision_version, 1);

  // 5. Cancel timeout (one-way switch to manual_only) blocks timeout + supersede does NOT log to unattended ledger
  const cancelCard = await s1.callTool("present_decision_card", {
    card_id: "dc-cancel-1",
    conversation_id: "conv-c",
    title: "Cancel Card",
    questions: [{ question: "Cancel?", options: ["(Recommended) C1", "C2"] }],
    timeout_sec: 1,
    allow_timeout_settle: true,
  });
  const cancelled = await s1.callTool("app_cancel_timeout", { card_id: "dc-cancel-1" });
  assert.equal(cancelled.result.structuredContent.card.status, "manual_only");
  await waitUntilEpoch(cancelCard.result.structuredContent.expires_at);
  const afterCancel = await s1.callTool("resolve_decision_card", { card_id: "dc-cancel-1", mark_timed_out: true });
  assert.equal(afterCancel.result.structuredContent.accepted, false);
  assert.equal(afterCancel.result.structuredContent.card.status, "manual_only");

  const sup = await s1.callTool("resolve_decision_card", { card_id: "dc-cancel-1", supersede_reason: "user replied in chat" });
  assert.equal(sup.result.structuredContent.card.status, "superseded");

  // 6. Log unattended non-card decisions (auto + skipped)
  await s1.callTool("log_unattended_decision", {
    conversation_id: "conv-B",
    project_dir: "/tmp/proj",
    mode: "unattended_auto",
    title: "新建 worklog 子目录命名",
    chosen: "mpi-comm-opt",
    reason: "按推荐项自动采用",
    reversible: true,
  });
  await s1.callTool("log_unattended_decision", {
    conversation_id: "conv-B",
    project_dir: "/tmp/proj",
    mode: "unattended_skipped",
    title: "覆盖生产环境求解器二进制",
    chosen: "跳过最终部署，已备齐补丁留待用户拍板",
    reason: "触碰安全红线，托管不自动放行",
    reversible: false,
  });

  // Verify ledger contents: ONLY timeout_recommend, manual_enable_unattended, unattended_auto, unattended_skipped (ZERO manual_submit / chat_superseded!)
  const ledgerLines = fs.readFileSync(ledgerPath, "utf-8").trim().split("\n").map((l) => JSON.parse(l));
  const modes = ledgerLines.map((x) => x.mode);
  console.log("LEDGER MODES RECORDED:", modes);
  assert.ok(!modes.includes("manual_submit"), "manual_submit must NOT appear in ledger");
  assert.ok(!modes.includes("chat_superseded"), "chat_superseded must NOT appear in ledger");
  assert.ok(modes.includes("timeout_recommend"));
  assert.ok(modes.includes("manual_enable_unattended"));
  assert.ok(modes.includes("unattended_auto"));
  assert.ok(modes.includes("unattended_skipped"));

  // 7. Reload/recovery check after save (app_get_card returns exact persisted answers & version)
  const reloaded = await s2.callTool("app_get_card", { card_id: "dc-sess-B" });
  assert.equal(reloaded.result.structuredContent.status, "answered");
  assert.equal(reloaded.result.structuredContent.decision_version, 1);
  assert.equal(reloaded.result.structuredContent.answers.selected.q1[0], "B2");

  console.log("ALL_7_HARDENING_AND_RACE_TESTS_PASSED");
  s1.proc.kill();
  s2.proc.kill();
} finally {
  fs.rmSync(tmpDir, { recursive: true, force: true });
}
