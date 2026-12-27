let selectedConvId = null;
let selectedConv = null;

async function api(path, opts = {}) {
  const res = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...opts,
  });
  if (!res.ok) {
    const err = await res.text();
    throw new Error(err || res.statusText);
  }
  return res.json();
}

async function loadMetrics() {
  const m = await api("/api/ops/metrics");
  document.getElementById("mContacted").textContent = m.contacted;
  document.getElementById("mResolved").textContent = m.resolved;
  document.getElementById("mRescuedPct").textContent = `${m.rescued_pct}%`;
  document.getElementById("mMedianTime").textContent = `${m.median_time_to_resolve_sec}s`;
  document.getElementById("mCost").textContent = `₹${m.cost_per_rescued_inr.toFixed(2)}`;
}

async function loadConversations() {
  const params = new URLSearchParams();
  const status = document.getElementById("statusFilter").value;
  const reason = document.getElementById("reasonFilter").value;
  const lang = document.getElementById("langFilter").value;
  const q = document.getElementById("searchInput").value.trim();
  if (status) params.set("status", status);
  if (reason) params.set("reason_code", reason);
  if (lang) params.set("language", lang);
  if (q) params.set("q", q);

  const list = await api(`/api/ops/conversations?${params.toString()}`);
  const container = document.getElementById("convList");
  if (!list.length) {
    container.innerHTML = `<div class="empty-state">No NDRs found. Click "Seed Demo NDRs" or "Sync TMS NDRs".</div>`;
    return;
  }
  container.innerHTML = list
    .map(
      (c) => `
      <div class="conv-item ${c.id === selectedConvId ? "active" : ""}" onclick="selectConversation('${c.id}')">
        <div class="conv-top">
          <span>${c.awb} · ${c.brand}</span>
          <span class="badge ${c.status}">${c.status}</span>
        </div>
        <div class="conv-sub">
          <span>${c.reason_code}</span>
          <span>${c.language.toUpperCase()} · ₹${c.cod_amount}</span>
        </div>
      </div>`
    )
    .join("");
}

async function selectConversation(id) {
  selectedConvId = id;
  const data = await api(`/api/ops/conversations/${id}`);
  selectedConv = data.conversation;

  document.getElementById("chatTitle").textContent = `${selectedConv.awb} — ${selectedConv.brand}`;
  document.getElementById("chatMeta").textContent = `${selectedConv.reason_code} · ${selectedConv.language} · Status: ${selectedConv.status}`;
  document.getElementById("chatControls").style.display = "flex";
  document.getElementById("chatInputArea").style.display = "block";

  const takeoverBtn = document.getElementById("takeoverBtn");
  const modeBadge = document.getElementById("inputModeBadge");
  if (selectedConv.human_takeover) {
    takeoverBtn.textContent = "Resume AI";
    modeBadge.textContent = "Ops Desk Manual Reply Mode";
  } else {
    takeoverBtn.textContent = "Take Over";
    modeBadge.textContent = "Customer Simulator (WhatsApp)";
  }

  const msgEl = document.getElementById("chatMessages");
  msgEl.innerHTML = data.messages
    .map(
      (m) => `
      <div class="msg ${m.sender}">
        <div>${escapeHtml(m.text)}</div>
        <div class="msg-meta">${m.sender.toUpperCase()} · ${new Date(m.created_at).toLocaleTimeString()}</div>
      </div>`
    )
    .join("");
  msgEl.scrollTop = msgEl.scrollHeight;

  document.getElementById("shipmentDetails").innerHTML = `
    <div><strong>Customer:</strong> ${escapeHtml(selectedConv.customer_name || "N/A")} (${escapeHtml(selectedConv.customer_phone || "")})</div>
    <div><strong>City:</strong> ${escapeHtml(selectedConv.city || "N/A")} · <strong>COD:</strong> ₹${selectedConv.cod_amount}</div>
    <div><strong>Outcome:</strong> ${escapeHtml(selectedConv.final_action || "Pending")}</div>
  `;

  const tlEl = document.getElementById("timelineList");
  tlEl.innerHTML = data.timeline
    .map(
      (t) => `
      <div class="tl-item">
        <div class="tl-type">${escapeHtml(t.event_type)}</div>
        <div class="tl-detail">${escapeHtml(t.detail)}</div>
        <div class="tl-time">${new Date(t.created_at).toLocaleString()}</div>
      </div>`
    )
    .join("");

  loadConversations();
}

function escapeHtml(str) {
  return String(str)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;");
}

document.getElementById("chatForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  if (!selectedConvId || !selectedConv) return;
  const input = document.getElementById("chatInput");
  const text = input.value.trim();
  if (!text) return;
  input.value = "";

  if (selectedConv.human_takeover) {
    await api(`/api/ops/conversations/${selectedConvId}/reply`, {
      method: "POST",
      body: JSON.stringify({ text }),
    });
  } else {
    await api(`/api/chat/${selectedConvId}/message`, {
      method: "POST",
      body: JSON.stringify({ text }),
    });
  }
  await selectConversation(selectedConvId);
  await loadMetrics();
});

document.getElementById("takeoverBtn").addEventListener("click", async () => {
  if (!selectedConvId || !selectedConv) return;
  await api(`/api/ops/conversations/${selectedConvId}/takeover`, {
    method: "POST",
    body: JSON.stringify({ takeover: !selectedConv.human_takeover }),
  });
  await selectConversation(selectedConvId);
});

document.getElementById("reminderBtn").addEventListener("click", async () => {
  if (!selectedConvId) return;
  await api(`/api/ops/conversations/${selectedConvId}/reminder`, { method: "POST" });
  await selectConversation(selectedConvId);
  await loadMetrics();
});

document.getElementById("seedDemoBtn").addEventListener("click", async () => {
  await api("/api/ops/seed-demo", { method: "POST" });
  await refreshAll();
});

document.getElementById("syncTmsBtn").addEventListener("click", async () => {
  const key = document.getElementById("tmsKeyInput").value.trim();
  try {
    await api("/api/ops/sync-tms", {
      method: "POST",
      body: JSON.stringify({ tms_api_key: key || null, limit: 20 }),
    });
    await refreshAll();
  } catch (err) {
    alert("Sync failed: " + err.message);
  }
});

["statusFilter", "reasonFilter", "langFilter"].forEach((id) =>
  document.getElementById(id).addEventListener("change", loadConversations)
);
document.getElementById("searchInput").addEventListener("input", loadConversations);

async function refreshAll() {
  await Promise.all([loadMetrics(), loadConversations()]);
}

refreshAll();
setInterval(refreshAll, 5000);
