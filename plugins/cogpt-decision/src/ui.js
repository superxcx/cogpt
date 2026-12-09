import {
  App,
  applyDocumentTheme,
  applyHostStyleVariables,
} from "@modelcontextprotocol/ext-apps";

const app = new App({ name: "cogpt-decision", version: "0.2.0" }, {});

let card = null;
let selections = {};
let noteText = "";
let tickTimer = null;
let busy = false;
let canSendMessage = true;
let notifyPending = false; // true when server saved our decision but sendMessage failed
let statusNotice = "";
let noticeKind = "warn";

const root = document.getElementById("root");

function fmtTime(sec) {
  const s = Math.max(0, Math.floor(sec));
  const m = Math.floor(s / 60);
  const r = s % 60;
  return `${String(m).padStart(2, "0")}:${String(r).padStart(2, "0")}`;
}

function escapeHtml(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function isTerminal(c) {
  return c && (c.status === "answered" || c.status === "timed_out" || c.status === "superseded");
}

function initSelectionsFromCard(c) {
  selections = {};
  if (c.answers && c.answers.selected) {
    for (const q of c.questions || []) {
      selections[q.id] = [...(c.answers.selected[q.id] || [])];
    }
    noteText = c.answers.note || "";
    return;
  }
  for (const q of c.questions || []) {
    selections[q.id] = q.options && q.options.length > 0 ? [q.options[0]] : [];
  }
  noteText = "";
}

function isRecommendedOption(opt, idx) {
  return idx === 0 && /(\(recommended\)|（推荐）|推荐)/i.test(opt);
}

function stripRecPrefix(opt) {
  return opt.replace(/^\s*(\(Recommended\)|（推荐）)\s*/i, "");
}

/**
 * Always format the chat notification from the AUTHORITATIVE persisted card object,
 * never from unverified local UI state, and include card_id + decision_version so the
 * agent treats resolve_decision_card(card_id) as the single source of truth.
 */
function formatAuthoritativeMessage(c) {
  const sel = c.answers?.selected || {};
  const lines = [`[决策卡 ${c.card_id} v${c.decision_version || 1} 已确认]`];
  for (let i = 0; i < (c.questions || []).length; i++) {
    const q = c.questions[i];
    const picked = sel[q.id] || [];
    lines.push(`${i + 1}. ${q.question} → ${picked.join("；") || "（未选）"}`);
  }
  if (c.answers?.note && c.answers.note.trim()) {
    lines.push(`补充说明：${c.answers.note.trim()}`);
  }
  if (c.answers?.enable_unattended) {
    lines.push("指令：本轮开启托管推进模式（后续常规可逆项按推荐自动执行并记账，红线与无法代决项跳过留到最终总结拍板）。");
  }
  lines.push(`请以 resolve_decision_card(card_id="${c.card_id}") 持久化结果为准并取消待决定时器。`);
  return lines.join("\n");
}

function stopTicker() {
  if (tickTimer) {
    clearInterval(tickTimer);
    tickTimer = null;
  }
}

function startTicker() {
  stopTicker();
  if (!card || card.status !== "pending" || !card.allow_timeout_settle || card.timeout_sec <= 0) {
    return;
  }
  tickTimer = setInterval(async () => {
    if (!card || card.status !== "pending") {
      stopTicker();
      return;
    }
    updateCountdownDom();
    const now = Math.floor(Date.now() / 1000);
    if (card.expires_at && now >= card.expires_at) {
      try {
        const res = await app.callServerTool({
          name: "app_get_card",
          arguments: { card_id: card.card_id },
        });
        if (res && res.structuredContent) {
          card = res.structuredContent;
          if (card.status !== "pending") {
            initSelectionsFromCard(card);
            stopTicker();
            render();
          }
        }
      } catch {
        // ignore transient poll errors
      }
    }
  }, 1000);
}

function updateCountdownDom() {
  if (!card || card.status !== "pending" || card.timeout_sec <= 0) return;
  const badge = document.getElementById("countdown-badge");
  const bar = document.getElementById("countdown-bar-fill");
  const now = Math.floor(Date.now() / 1000);
  const rem = Math.max(0, (card.expires_at || now) - now);
  const pct = Math.max(0, Math.min(100, (rem / Math.max(1, card.timeout_sec)) * 100));

  if (badge) {
    badge.textContent = rem <= 0 ? "⏱ 到点，等待后端结算本卡…" : `⏱ ${fmtTime(rem)} 后按推荐结算本卡`;
  }
  if (bar) {
    bar.style.width = `${pct}%`;
  }
}

async function sendNotificationForCard(c) {
  if (!canSendMessage) {
    notifyPending = true;
    noticeKind = "warn";
    statusNotice = `已保存决定（v${c.decision_version}），当前视图不支持自动发消息，请在聊天框回复「已确认 ${c.card_id}」。`;
    return false;
  }
  try {
    await app.sendMessage({
      role: "user",
      content: [{ type: "text", text: formatAuthoritativeMessage(c) }],
    });
    notifyPending = false;
    statusNotice = "";
    return true;
  } catch (err) {
    notifyPending = true;
    noticeKind = "warn";
    statusNotice = `决定已安全保存（v${c.decision_version}），但自动通知对话失败：${err?.message || String(err)}。请点击下方「重发通知」或在聊天框回复「已确认 ${c.card_id}」。`;
    return false;
  }
}

async function handleSubmit(enableUnattended) {
  if (!card || busy || isTerminal(card)) return;
  busy = true;
  statusNotice = "";
  render();

  const submitSelections = {};
  for (const q of card.questions || []) {
    if (enableUnattended) {
      submitSelections[q.id] = q.options.length > 0 ? [q.options[0]] : [];
    } else {
      submitSelections[q.id] = selections[q.id] || [];
    }
  }

  try {
    const res = await app.callServerTool({
      name: "app_submit_card",
      arguments: {
        card_id: card.card_id,
        selected: submitSelections,
        note: noteText,
        enable_unattended: Boolean(enableUnattended && card.allow_unattended),
      },
    });
    const out = res?.structuredContent;
    if (!out || !out.card) {
      noticeKind = "warn";
      statusNotice = res?.content?.[0]?.text || "提交未获服务端确认，请重试。";
      return;
    }

    // Always sync UI to authoritative server card
    card = out.card;
    initSelectionsFromCard(card);
    stopTicker();

    if (out.accepted) {
      await sendNotificationForCard(card);
    } else {
      // Another actor (timeout or another tab) already won the terminal transition — DO NOT send conflicting local choices!
      notifyPending = false;
      noticeKind = "warn";
      statusNotice = `该卡已先由「${card.status === "timed_out" ? "超时自动结算" : card.status === "superseded" ? "聊天直接回复" : "先前提交"}」锁定（v${card.decision_version}），已同步显示最终持久化结果，未发送冲突消息。`;
    }
  } catch (err) {
    noticeKind = "warn";
    statusNotice = `提交请求异常：${err?.message || String(err)}`;
  } finally {
    busy = false;
    render();
  }
}

async function handleRetryNotify() {
  if (!card || busy || card.status !== "answered") return;
  busy = true;
  render();
  try {
    await sendNotificationForCard(card);
  } finally {
    busy = false;
    render();
  }
}

async function handleCancelTimeout() {
  if (!card || busy || card.status !== "pending") return;
  busy = true;
  statusNotice = "";
  try {
    const res = await app.callServerTool({
      name: "app_cancel_timeout",
      arguments: { card_id: card.card_id },
    });
    if (res?.structuredContent?.card) {
      card = res.structuredContent.card;
      stopTicker();
    }
  } catch (err) {
    noticeKind = "warn";
    statusNotice = `取消倒计时失败：${err?.message || String(err)}`;
  } finally {
    busy = false;
    render();
  }
}

function render() {
  if (!card) {
    root.innerHTML = `<div class="loading">正在加载决策卡…</div>`;
    return;
  }

  const terminal = isTerminal(card);
  const locked = terminal || busy;
  const now = Math.floor(Date.now() / 1000);
  const rem = card.status === "pending" && card.expires_at ? Math.max(0, card.expires_at - now) : 0;
  const pct =
    card.status === "pending" && card.timeout_sec > 0
      ? Math.max(0, Math.min(100, (rem / card.timeout_sec) * 100))
      : 0;

  let badgeHtml = "";
  if (card.status === "answered") {
    badgeHtml = `<span class="badge badge-success">✅ 已提交（v${card.decision_version}）</span>`;
  } else if (card.status === "timed_out") {
    badgeHtml = `<span class="badge badge-warn">⏱ 超时已按推荐结算本卡</span>`;
  } else if (card.status === "superseded") {
    badgeHtml = `<span class="badge badge-neutral">💬 已在聊天框回复收口</span>`;
  } else if (card.status === "manual_only" || !card.allow_timeout_settle || card.timeout_sec <= 0) {
    badgeHtml = `<span class="badge badge-neutral">🔒 仅手动拍板</span>`;
  } else {
    badgeHtml = `<span id="countdown-badge" class="badge badge-info">⏱ ${fmtTime(rem)} 后按推荐结算本卡</span>`;
  }

  const questionsHtml = (card.questions || [])
    .map((q, qIdx) => {
      const picked = selections[q.id] || [];
      const optsHtml = (q.options || [])
        .map((opt, oIdx) => {
          const checked = picked.includes(opt);
          const rec = isRecommendedOption(opt, oIdx);
          const label = rec ? stripRecPrefix(opt) : opt;
          const inputType = q.multi_select ? "checkbox" : "radio";
          return `
            <label class="opt ${checked ? "opt-checked" : ""} ${locked ? "opt-disabled" : ""}" data-qid="${escapeHtml(q.id)}" data-oidx="${oIdx}">
              <input type="${inputType}" name="${escapeHtml(q.id)}" ${checked ? "checked" : ""} ${locked ? "disabled" : ""} />
              <span class="opt-text">${escapeHtml(label)}</span>
              ${rec ? `<span class="rec-tag">推荐</span>` : ""}
            </label>
          `;
        })
        .join("");

      return `
        <div class="q-block">
          <div class="q-title">${qIdx + 1}. ${escapeHtml(q.question)} ${q.multi_select ? '<span class="multi-hint">（可多选）</span>' : ""}</div>
          <div class="opt-list">${optsHtml}</div>
        </div>
      `;
    })
    .join("");

  let bannerHtml = "";
  if (card.status === "answered") {
    const modeTxt = card.answers?.enable_unattended
      ? "已按推荐提交，并手动开启本轮托管推进模式。"
      : "已保存并按你的选择执行。";
    bannerHtml = `<div class="banner banner-success">✅ ${modeTxt}${notifyPending ? "（等待通知对话）" : ""}</div>`;
  } else if (card.status === "timed_out") {
    bannerHtml = `<div class="banner banner-warn">⏱ 倒计时结束未收到回复，已按推荐项结算本卡（未自动开启后续持续托管）。</div>`;
  } else if (card.status === "superseded") {
    bannerHtml = `<div class="banner banner-neutral">💬 该决策已在聊天框直接答复收口：${escapeHtml(card.superseded_reason || "已手动确认")}</div>`;
  }

  let actionsHtml = "";
  if (terminal) {
    if (card.status === "answered" && notifyPending) {
      actionsHtml = `
        <div class="actions">
          <button id="btn-retry-notify" class="btn btn-primary" ${busy ? "disabled" : ""}>${busy ? "发送中…" : "重发通知给对话"}</button>
        </div>
      `;
    }
  } else {
    actionsHtml = `
      <div class="note-row">
        <input id="note-input" type="text" class="note-input" placeholder="补充说明或自定义要求（可选）" value="${escapeHtml(noteText)}" ${locked ? "disabled" : ""} />
      </div>
      <div class="actions">
        <button id="btn-submit" class="btn btn-primary" ${locked ? "disabled" : ""}>${busy ? "提交中…" : "提交我的选择"}</button>
        ${
          card.allow_unattended
            ? `<button id="btn-unattended" class="btn btn-accent" ${locked ? "disabled" : ""}>全部按推荐开启托管</button>`
            : ""
        }
        ${
          card.status === "pending" && card.allow_timeout_settle && card.timeout_sec > 0
            ? `<button id="btn-cancel-timeout" class="btn btn-ghost" ${busy ? "disabled" : ""}>取消倒计时，改为手动</button>`
            : ""
        }
      </div>
    `;
  }

  root.innerHTML = `
    <div class="card">
      <div class="header">
        <div class="header-left">
          <div class="title">${escapeHtml(card.title)}</div>
          ${card.summary ? `<div class="summary">${escapeHtml(card.summary)}</div>` : ""}
        </div>
        <div class="header-right">${badgeHtml}</div>
      </div>
      ${
        card.status === "pending" && card.allow_timeout_settle && card.timeout_sec > 0
          ? `<div class="countdown-bar"><div id="countdown-bar-fill" class="countdown-bar-fill" style="width:${pct}%"></div></div>`
          : ""
      }
      ${bannerHtml}
      <div class="questions">${questionsHtml}</div>
      ${actionsHtml}
      ${statusNotice ? `<div class="notice notice-${noticeKind}">${escapeHtml(statusNotice)}</div>` : ""}
    </div>
  `;

  if (!locked) {
    root.querySelectorAll(".opt").forEach((el) => {
      const input = el.querySelector("input");
      if (!input) return;
      input.addEventListener("change", () => {
        const qid = el.getAttribute("data-qid");
        const oidx = Number(el.getAttribute("data-oidx"));
        const q = (card.questions || []).find((x) => x.id === qid);
        if (!q) return;
        const optVal = q.options[oidx];
        if (q.multi_select) {
          const cur = new Set(selections[qid] || []);
          if (input.checked) cur.add(optVal);
          else cur.delete(optVal);
          selections[qid] = [...cur];
        } else {
          selections[qid] = [optVal];
        }
        render();
      });
    });

    const noteEl = document.getElementById("note-input");
    if (noteEl) {
      noteEl.addEventListener("input", (e) => {
        noteText = e.target.value;
      });
    }

    const btnSubmit = document.getElementById("btn-submit");
    if (btnSubmit) btnSubmit.addEventListener("click", () => handleSubmit(false));

    const btnUnattended = document.getElementById("btn-unattended");
    if (btnUnattended) btnUnattended.addEventListener("click", () => handleSubmit(true));

    const btnCancel = document.getElementById("btn-cancel-timeout");
    if (btnCancel) btnCancel.addEventListener("click", () => handleCancelTimeout());
  } else {
    const btnRetry = document.getElementById("btn-retry-notify");
    if (btnRetry) btnRetry.addEventListener("click", () => handleRetryNotify());
  }
}

async function hydrateFromServer(initialCard) {
  card = initialCard;
  initSelectionsFromCard(card);
  render();
  try {
    const res = await app.callServerTool({
      name: "app_get_card",
      arguments: { card_id: initialCard.card_id },
    });
    if (res && res.structuredContent) {
      card = res.structuredContent;
      initSelectionsFromCard(card);
      render();
    }
  } catch {
    // Keep initialCard if server tool unavailable
  }
  startTicker();
}

app.ontoolinput = () => {
  render();
};

app.ontoolresult = (result) => {
  if (result && result.structuredContent) {
    hydrateFromServer(result.structuredContent);
  }
};

app.onhostcontextchanged = (ctx) => {
  if (ctx?.theme) applyDocumentTheme(ctx.theme);
  if (ctx?.styles?.variables) applyHostStyleVariables(ctx.styles.variables);
};

async function main() {
  render();
  await app.connect();
  const caps = app.getHostCapabilities();
  canSendMessage = Boolean(caps?.message ?? true);
  const ctx = app.getHostContext();
  if (ctx?.theme) applyDocumentTheme(ctx.theme);
  if (ctx?.styles?.variables) applyHostStyleVariables(ctx.styles.variables);
}

main().catch((err) => {
  root.innerHTML = `<div class="notice">卡片初始化失败：${escapeHtml(err?.message || String(err))}</div>`;
});
