(() => {
  const STATUS_LABELS = {
    pending: "等待开始",
    running: "运行中",
    waiting_approval: "等你确认",
    succeeded: "已完成",
    failed: "失败",
    interrupted: "上次中断",
    rolling_back: "正在撤销",
    rolled_back: "已自动撤销",
  };

  const KIND_LABELS = {
    execute: "执行",
    compensate: "撤销回滚",
  };

  const NODE_TYPE_LABELS = {
    harness: "本机助手",
    llm: "大模型",
    agent: "自主助手",
    tool: "文件/命令",
    parallel: "并行分发",
    router: "条件分支",
    human_gate: "人工确认",
  };

  const state = {
    runs: [],
    selectedRunId: null,
    selectedSummary: null,
    inspectedNodeId: null,
    presets: [],
    harnesses: [],
    customAgents: [],
    providers: {},
    ollamaModels: [],
    workspaceRoot: ".",
    activeCreateTab: "simple",
    eventSource: null,
    listTimer: null,
  };

  const $ = (id) => document.getElementById(id);
  const labelStatus = (s) => STATUS_LABELS[s] || s;
  const labelKind = (k) => KIND_LABELS[k] || k;
  const labelType = (t) => NODE_TYPE_LABELS[t] || t;

  async function api(path, options = {}) {
    const res = await fetch(path, {
      headers: { "Content-Type": "application/json" },
      ...options,
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      throw new Error(data.detail || `HTTP ${res.status}`);
    }
    return data;
  }

  function showToast(msg) {
    const el = $("toast");
    el.textContent = msg;
    el.hidden = false;
    clearTimeout(el._timer);
    el._timer = setTimeout(() => { el.hidden = true; }, 4500);
  }

  function escapeHtml(value) {
    return String(value ?? "")
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;");
  }

  function yamlQuote(str) {
    return JSON.stringify(String(str ?? ""));
  }

  function selectedSimpleModel() {
    const pick = $("simple-model-select").value;
    if (pick === "__custom__") {
      return $("simple-custom-model").value.trim() || null;
    }
    return pick || null;
  }

  function populateSimpleModels() {
    const execVal = $("simple-executor").value;
    const sel = $("simple-model-select");
    sel.innerHTML = "";

    const candidates = [];
    let defaultLabel = "自动 / 跟随默认模型";

    if (execVal.startsWith("harness:")) {
      const [, harnessId, , agentDefault] = execVal.split(":");
      const h = state.harnesses.find((item) => item.id === harnessId);
      const defModel = agentDefault || h?.default_model || "";
      if (defModel) defaultLabel = `默认（${defModel}）`;
      for (const m of h?.available_models || []) {
        candidates.push(m);
      }
      if (agentDefault && !candidates.includes(agentDefault)) {
        candidates.unshift(agentDefault);
      }
    } else if (execVal.startsWith("custom_llm:")) {
      const customId = execVal.slice("custom_llm:".length);
      const ag = state.customAgents.find((a) => a.id === customId);
      const tier = ag?.harness === "llm_local" ? "local" : "cloud";
      const saved = ag?.model || state.providers?.[tier]?.model || "";
      if (saved) {
        defaultLabel = `默认（${saved}）`;
        candidates.push(saved);
      }
      for (const m of [...state.ollamaModels, "gpt-4o-mini", "gpt-4o", "deepseek-chat"]) {
        if (!candidates.includes(m)) candidates.push(m);
      }
    } else if (execVal === "model:local") {
      const saved = state.providers?.local?.model;
      if (saved) {
        defaultLabel = `已配置本地模型（${saved}）`;
        candidates.push(saved);
      }
      for (const m of state.ollamaModels) {
        if (!candidates.includes(m)) candidates.push(m);
      }
    } else {
      const savedCloud = state.providers?.cloud?.model;
      const savedLocal = state.providers?.local?.model;
      if (savedCloud) {
        defaultLabel = `已配置云端模型（${savedCloud}）`;
        candidates.push(savedCloud);
      } else if (savedLocal) {
        defaultLabel = `已配置模型（${savedLocal}）`;
        candidates.push(savedLocal);
      }
      for (const m of [...state.ollamaModels, "gpt-4o-mini", "gpt-4o", "deepseek-chat", "claude-3-7-sonnet"]) {
        if (!candidates.includes(m)) candidates.push(m);
      }
    }

    const defOpt = document.createElement("option");
    defOpt.value = "";
    defOpt.textContent = defaultLabel;
    sel.appendChild(defOpt);

    for (const m of candidates) {
      const opt = document.createElement("option");
      opt.value = m;
      opt.textContent = m;
      sel.appendChild(opt);
    }

    const customOpt = document.createElement("option");
    customOpt.value = "__custom__";
    customOpt.textContent = "✏️ 自定义输入模型名…";
    sel.appendChild(customOpt);

    $("simple-custom-model-wrap").hidden = true;
    $("simple-custom-model").value = "";
  }

  function populateForkModelDatalist() {
    const dl = $("fork-models-list");
    dl.innerHTML = "";
    const all = new Set();
    for (const h of state.harnesses) {
      for (const m of h.available_models || []) all.add(m);
    }
    for (const m of state.ollamaModels) all.add(m);
    if (state.providers?.local?.model) all.add(state.providers.local.model);
    if (state.providers?.cloud?.model) all.add(state.providers.cloud.model);
    for (const m of all) {
      const opt = document.createElement("option");
      opt.value = m;
      dl.appendChild(opt);
    }
  }

  function buildSimpleWorkflowYaml() {
    const execVal = $("simple-executor").value;
    const chosenModel = selectedSimpleModel();
    const prompt = $("simple-prompt").value.trim();
    if (!prompt) throw new Error("请先写一句你想让助手做什么");
    const ws = $("simple-workspace").value.trim() || state.workspaceRoot;
    const needApproval = $("simple-need-approval").checked;
    const autoRollback = $("simple-auto-rollback").checked;

    const lines = [
      `name: ${yamlQuote(prompt.slice(0, 24).replace(/\s+/g, "-"))}`,
      "entry: main_task",
      `rollback_on_failure: ${autoRollback ? "true" : "false"}`,
      "sandbox:",
      `  workspace_root: ${yamlQuote(ws)}`,
      "  default_timeout_sec: 120",
      "nodes:",
      "  main_task:",
    ];

    if (execVal.startsWith("harness:")) {
      const [, harnessId, agentName] = execVal.split(":");
      lines.push("    type: harness");
      lines.push(`    harness: ${harnessId}`);
      if (agentName) lines.push(`    agent: ${agentName}`);
      if (chosenModel) lines.push(`    model: ${yamlQuote(chosenModel)}`);
    } else if (execVal.startsWith("custom_llm:")) {
      const customId = execVal.slice("custom_llm:".length);
      const ag = state.customAgents.find((a) => a.id === customId);
      const tier = ag?.harness === "llm_local" ? "local" : "cloud";
      lines.push("    type: llm");
      lines.push(`    tier: ${tier}`);
      const effModel = chosenModel || ag?.model;
      if (effModel) lines.push(`    model: ${yamlQuote(effModel)}`);
      const sysPrompt = ag?.prompt_body || ag?.description;
      if (sysPrompt) lines.push(`    system: ${yamlQuote(sysPrompt)}`);
    } else if (execVal === "model:local" || execVal === "model:cloud") {
      const tier = execVal.split(":")[1];
      lines.push("    type: llm");
      lines.push(`    tier: ${tier}`);
      if (chosenModel) lines.push(`    model: ${yamlQuote(chosenModel)}`);
    } else {
      lines.push("    type: agent");
      lines.push("    tier: auto");
      lines.push("    max_turns: 4");
      if (chosenModel) lines.push(`    model: ${yamlQuote(chosenModel)}`);
    }

    if (needApproval) {
      lines.push("    requires_approval: true");
      lines.push(`    approval_summary: ${yamlQuote(`即将执行任务：${prompt.slice(0, 100)}`)}`);
    }
    lines.push(`    prompt: ${yamlQuote(prompt)}`);
    return lines.join("\n") + "\n";
  }

  function populateSimpleExecutors() {
    const sel = $("simple-executor");
    const prev = sel.value;
    sel.innerHTML = "";
    const options = [];
    for (const h of state.harnesses) {
      if (!h.installed) continue;
      options.push({
        value: `harness:${h.id}::${h.default_model || ""}`,
        label: `本机 ${h.id}${h.default_model ? `（默认 ${h.default_model}）` : ""}`,
      });
      for (const ag of h.agents || []) {
        const tag = ag.scope === "custom" ? "已添加助手" : "本机专职助手";
        options.push({
          value: `harness:${h.id}:${ag.name}:${ag.model || h.default_model || ""}`,
          label: `${tag}：${ag.name}（通过 ${h.id} 运行）`,
        });
      }
    }
    for (const ag of state.customAgents) {
      if (ag.harness === "llm_local" || ag.harness === "llm_cloud") {
        const labelTier = ag.harness === "llm_local" ? "本地 Ollama" : "云端模型";
        options.push({
          value: `custom_llm:${ag.id}`,
          label: `已添加助手：${ag.name}（${labelTier}）`,
        });
      }
    }
    options.push({ value: "model:local", label: "本地免费模型（Ollama，需先在模型设置里扫描）" });
    options.push({ value: "model:cloud", label: "云端大模型（需先在模型设置里配置）" });
    options.push({ value: "agent:auto", label: "自主多步助手（模型自动读/写文件）" });

    for (const item of options) {
      const opt = document.createElement("option");
      opt.value = item.value;
      opt.textContent = item.label;
      sel.appendChild(opt);
    }
    if (prev && options.some((o) => o.value === prev)) {
      sel.value = prev;
    }
    if (!$("simple-workspace").value.trim()) {
      $("simple-workspace").value = state.workspaceRoot;
    }
    populateSimpleModels();
  }

  function switchCreateTab(tabName) {
    state.activeCreateTab = tabName;
    for (const name of ["simple", "preset", "yaml"]) {
      const active = name === tabName;
      $(`tab-${name}`).classList.toggle("active", active);
      $(`tab-${name}`).setAttribute("aria-selected", String(active));
      $(`pane-${name}`).hidden = !active;
    }
  }

  function renderRunList() {
    const ul = $("run-list");
    ul.innerHTML = "";
    if (!state.runs.length) {
      const li = document.createElement("li");
      li.className = "panel-hint";
      li.style.padding = "8px";
      li.textContent = "还没有任务，点上方「发起新任务」试试";
      ul.appendChild(li);
      return;
    }
    for (const run of state.runs) {
      const li = document.createElement("li");
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = `run-item${run.id === state.selectedRunId ? " active" : ""}`;
      btn.innerHTML = `
        <div class="run-item-top">
          <span class="run-item-name">${escapeHtml(run.workflow_name)}</span>
          <span class="badge ${escapeHtml(run.status)}">${escapeHtml(labelStatus(run.status))}</span>
        </div>
        <div class="run-item-id">${escapeHtml(run.id)}</div>
      `;
      btn.addEventListener("click", () => selectRun(run.id));
      li.appendChild(btn);
      ul.appendChild(li);
    }
  }

  function buildNodeStatusMap(summary) {
    const map = {};
    for (const att of summary.attempts) {
      if (att.kind === "compensate" && att.status === "succeeded") {
        map[att.node_id] = "rolled_back";
      } else {
        map[att.node_id] = att.status;
      }
    }
    if (summary.run.status === "waiting_approval") {
      const pending = summary.approvals.find((a) => a.status === "pending");
      if (pending) map[pending.node_id] = "waiting_approval";
    }
    return map;
  }

  function renderDag(summary) {
    const stage = $("dag-stage");
    const wf = summary.run.workflow_snapshot || {};
    const nodes = wf.nodes || {};
    const nodeIds = Object.keys(nodes);
    if (!nodeIds.length) {
      stage.innerHTML = "<div class='panel-hint'>暂无流程图节点</div>";
      return;
    }

    const levels = new Map();
    const queue = [];
    if (wf.entry && nodes[wf.entry]) {
      levels.set(wf.entry, 0);
      queue.push(wf.entry);
    }
    const edges = [];
    while (queue.length) {
      const id = queue.shift();
      const lvl = levels.get(id);
      const spec = nodes[id];
      const nextTargets = [];
      if (spec.type === "parallel" && Array.isArray(spec.branches)) {
        for (const b of spec.branches) {
          edges.push({ from: id, to: b });
          nextTargets.push(b);
        }
        for (const e of spec.edges || []) {
          for (const b of spec.branches) edges.push({ from: b, to: e.to });
          if (!spec.branches.length) edges.push({ from: id, to: e.to });
          nextTargets.push(e.to);
        }
      } else {
        for (const e of spec.edges || []) {
          edges.push({ from: id, to: e.to });
          nextTargets.push(e.to);
        }
      }
      for (const target of nextTargets) {
        if (!nodes[target]) continue;
        const proposed = spec.type === "parallel" && !(spec.branches || []).includes(target) ? lvl + 2 : lvl + 1;
        if (!levels.has(target) || levels.get(target) < proposed) {
          levels.set(target, proposed);
          queue.push(target);
        }
      }
    }
    for (const id of nodeIds) {
      if (!levels.has(id)) levels.set(id, 0);
    }

    const columns = new Map();
    for (const [id, lvl] of levels.entries()) {
      if (!columns.has(lvl)) columns.set(lvl, []);
      columns.get(lvl).push(id);
    }

    const boxW = 166;
    const boxH = 56;
    const gapX = 54;
    const gapY = 20;
    const pad = 16;
    const pos = new Map();
    let maxX = 0;
    let maxY = 0;
    [...columns.keys()].sort((a, b) => a - b).forEach((lvl, colIdx) => {
      columns.get(lvl).forEach((id, rowIdx) => {
        const x = pad + colIdx * (boxW + gapX);
        const y = pad + rowIdx * (boxH + gapY);
        pos.set(id, { x, y });
        maxX = Math.max(maxX, x + boxW + pad);
        maxY = Math.max(maxY, y + boxH + pad);
      });
    });

    const statusMap = buildNodeStatusMap(summary);
    const strokeColors = {
      succeeded: "var(--ok)",
      running: "var(--accent)",
      waiting_approval: "var(--warn)",
      interrupted: "var(--warn)",
      failed: "var(--danger)",
      rolled_back: "var(--danger)",
      pending: "var(--border)",
    };

    const edgeSvg = edges
      .filter((e) => pos.has(e.from) && pos.has(e.to))
      .map((e) => {
        const a = pos.get(e.from);
        const b = pos.get(e.to);
        const x1 = a.x + boxW;
        const y1 = a.y + boxH / 2;
        const x2 = b.x;
        const y2 = b.y + boxH / 2;
        const mx = (x1 + x2) / 2;
        return `<path d="M ${x1} ${y1} C ${mx} ${y1}, ${mx} ${y2}, ${x2} ${y2}" fill="none" stroke="var(--text-secondary)" stroke-opacity="0.45" stroke-width="1.6" />`;
      })
      .join("");

    const nodeSvg = nodeIds
      .map((id) => {
        const p = pos.get(id);
        const st = statusMap[id] || "pending";
        const stroke = strokeColors[st] || "var(--border)";
        const typeLabel = labelType(nodes[id].type || "node");
        return `
          <g class="dag-node" data-node-id="${escapeHtml(id)}" transform="translate(${p.x},${p.y})">
            <rect width="${boxW}" height="${boxH}" rx="10" fill="var(--bg-elevated)" stroke="${stroke}" stroke-width="1.8" />
            <text x="12" y="23" fill="var(--text-primary)" font-size="12" font-weight="600">${escapeHtml(id.slice(0, 19))}</text>
            <text x="12" y="41" fill="var(--text-secondary)" font-size="11">${escapeHtml(typeLabel)} · ${escapeHtml(labelStatus(st))}</text>
          </g>
        `;
      })
      .join("");

    stage.innerHTML = `<svg width="${Math.max(maxX, 420)}" height="${Math.max(maxY, 96)}" role="img" aria-label="任务流程图">${edgeSvg}${nodeSvg}</svg>`;
    stage.querySelectorAll(".dag-node").forEach((el) => {
      el.addEventListener("click", () => inspectNode(el.dataset.nodeId));
    });
  }

  function summarizeOutput(att) {
    if (!att) return "这一步还没有执行结果。";
    if (att.error) return `执行出错：${att.error}`;
    const out = att.output;
    if (out == null) return "无输出内容。";
    if (typeof out === "string") return out;
    if (typeof out === "object") {
      if (typeof out.stdout === "string" && out.stdout.trim()) return out.stdout.trim();
      if (typeof out.content === "string" && out.content.trim()) return out.content.trim();
      if (out.path && out.bytes != null) return `已写入文件：${out.path}（${out.bytes} 字节）`;
      if (out.fs_restore) return `已撤销文件改动：${out.fs_restore.restored}（${out.fs_restore.action}）`;
    }
    return JSON.stringify(out, null, 2);
  }

  function inspectNode(nodeId) {
    const summary = state.selectedSummary;
    if (!summary) return;
    state.inspectedNodeId = nodeId;
    const nodeAttempts = summary.attempts.filter(
      (a) => a.node_id === nodeId || a.node_id.startsWith(`${nodeId}::turn_`)
    );
    const nodeSpec = summary.run.workflow_snapshot?.nodes?.[nodeId] || {};
    const latest = nodeAttempts[nodeAttempts.length - 1];
    $("inspector-title").textContent = `步骤结果：${nodeId}`;
    $("inspector-readable").textContent = summarizeOutput(latest);
    $("inspector-body").textContent = JSON.stringify({ spec: nodeSpec, attempts: nodeAttempts }, null, 2);
    $("btn-fork-node").hidden = !summary.run.workflow_snapshot?.nodes?.[nodeId];
    $("inspector-panel").hidden = false;
  }

  function renderAttempts(summary) {
    const tbody = $("attempts-tbody");
    tbody.innerHTML = "";
    $("attempt-count").textContent = `${summary.attempts.length} 条记录`;
    for (const att of summary.attempts) {
      const tr = document.createElement("tr");
      const routeText = att.model_tier ? `${att.model_tier.replace("harness:", "")} (${att.model_name || ""})` : "本地沙盒";
      const durText = att.duration_ms != null ? `${att.duration_ms} ms` : "—";
      const tokText = att.total_tokens != null ? `${att.total_tokens}` : "—";
      tr.innerHTML = `
        <th scope="row">${escapeHtml(att.node_id)}</th>
        <td>${escapeHtml(labelKind(att.kind))}</td>
        <td>第 ${escapeHtml(att.attempt_no)} 次</td>
        <td><span class="badge ${escapeHtml(att.status)}">${escapeHtml(labelStatus(att.status))}</span></td>
        <td>${escapeHtml(routeText)}</td>
        <td>${escapeHtml(durText)}</td>
        <td>${escapeHtml(tokText)}</td>
        <td><button type="button" class="btn-ghost">看结果</button></td>
      `;
      tr.querySelector("button").addEventListener("click", () => {
        state.inspectedNodeId = null;
        $("btn-fork-node").hidden = true;
        $("inspector-title").textContent = `${att.node_id} · 第 ${att.attempt_no} 次${labelKind(att.kind)}`;
        $("inspector-readable").textContent = summarizeOutput(att);
        $("inspector-body").textContent = JSON.stringify(att, null, 2);
        $("inspector-panel").hidden = false;
      });
      tbody.appendChild(tr);
    }
  }

  function renderDetail(summary) {
    $("empty-state").hidden = true;
    $("run-detail").hidden = false;

    const { run, metrics, approvals } = summary;
    const statusBadge = $("detail-status");
    statusBadge.textContent = labelStatus(run.status);
    statusBadge.className = `badge ${run.status}`;
    $("detail-run-id").textContent = run.id;
    $("detail-workflow-name").textContent = run.workflow_name;

    // Plain-language next-action guide banner
    const guide = $("guide-banner");
    const pendingApproval = approvals.find((a) => a.status === "pending");
    if (run.status === "waiting_approval" && pendingApproval) {
      guide.textContent = `⏸ 任务已安全暂停，正在等你确认：「${pendingApproval.action_summary}」——请点右上角「去确认这一步」。`;
      guide.hidden = false;
    } else if (run.status === "running" && run.owner_pid == null) {
      guide.textContent = "🔄 检测到任务曾中途停止，已自动保存断点——点右上角「从断点继续跑」，前面完成的步骤不会重跑。";
      guide.hidden = false;
    } else if (run.status === "rolled_back") {
      guide.textContent = "↩️ 任务未完成，但系统已按记录自动撤销前面改动过的文件，工作区已恢复原状。";
      guide.hidden = false;
    } else {
      guide.hidden = true;
    }

    const errEl = $("detail-error");
    if (run.error) {
      errEl.textContent = `错误说明：${run.error}`;
      errEl.hidden = false;
    } else {
      errEl.hidden = true;
    }

    $("metric-current-node").textContent = run.current_node_id || "全部完成";
    $("metric-duration").textContent = `${metrics.total_duration_ms || 0} ms`;
    $("metric-tokens").textContent = `${metrics.total_tokens || 0}`;
    const tiers = Object.entries(metrics.tier_counts || {});
    $("metric-tiers").textContent = tiers.length
      ? tiers.map(([k, v]) => `${k.replace("harness:", "")}×${v}`).join(" / ")
      : "本地安全沙盒";

    $("btn-open-approval").hidden = !(run.status === "waiting_approval" && pendingApproval);
    $("btn-resume").hidden = !["running", "pending", "rolling_back"].includes(run.status);

    renderDag(summary);
    renderAttempts(summary);
  }

  function closeEventStream() {
    if (state.eventSource) {
      state.eventSource.close();
      state.eventSource = null;
    }
    $("sse-badge").hidden = true;
  }

  function subscribeRunStream(runId) {
    closeEventStream();
    if (typeof EventSource === "undefined") return;
    const es = new EventSource(`/api/runs/${encodeURIComponent(runId)}/events`);
    state.eventSource = es;
    $("sse-badge").hidden = false;

    es.addEventListener("snapshot", (ev) => {
      if (state.selectedRunId !== runId) return;
      try {
        state.selectedSummary = JSON.parse(ev.data);
        renderDetail(state.selectedSummary);
        refreshRunListOnly().catch(() => {});
      } catch {
        // ignore
      }
    });
    es.addEventListener("done", () => {
      closeEventStream();
      refreshRunListOnly().catch(() => {});
    });
    es.onerror = () => closeEventStream();
  }

  async function refreshRunListOnly() {
    const data = await api("/api/runs");
    state.runs = data.runs || [];
    renderRunList();
  }

  async function refreshRuns() {
    await refreshRunListOnly();
    if (state.selectedRunId) {
      await loadSelectedRun();
    } else if (state.runs.length && !$("run-detail").hidden) {
      await selectRun(state.runs[0].id);
    }
  }

  async function loadSelectedRun() {
    if (!state.selectedRunId) return;
    try {
      state.selectedSummary = await api(`/api/runs/${encodeURIComponent(state.selectedRunId)}`);
      renderDetail(state.selectedSummary);
    } catch {
      // ignore
    }
  }

  async function selectRun(runId) {
    state.selectedRunId = runId;
    state.inspectedNodeId = null;
    $("inspector-panel").hidden = true;
    renderRunList();
    await loadSelectedRun();
    subscribeRunStream(runId);
  }

  function installDialogClosedByFallback() {
    if ("closedBy" in HTMLDialogElement.prototype) return;
    const outside = (e, dialog) => {
      const r = dialog.getBoundingClientRect();
      return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom;
    };
    for (const dialog of document.querySelectorAll('dialog[closedby="any"]')) {
      let pressedOutside = false;
      dialog.addEventListener("pointerdown", (e) => { pressedOutside = outside(e, dialog); });
      dialog.addEventListener("pointerup", (e) => {
        if (pressedOutside && outside(e, dialog)) dialog.close();
      });
    }
  }

  function applyPreset(presetId) {
    const found = state.presets.find((p) => p.id === presetId);
    if (!found) return;
    $("preset-select").value = found.id;
    $("preset-desc").textContent = found.description;
    $("workflow-yaml").value = found.yaml;
  }

  async function startPresetDirectly(presetId) {
    const found = state.presets.find((p) => p.id === presetId);
    if (!found) return;
    try {
      const resp = await api("/api/runs", {
        method: "POST",
        body: JSON.stringify({ workflow_yaml: found.yaml }),
      });
      showToast(`已启动演示：${found.title}`);
      await selectRun(resp.run_id);
      await refreshRunListOnly();
    } catch (err) {
      showToast(`启动失败：${err.message}`);
    }
  }

  function setupDialogs() {
    installDialogClosedByFallback();

    const newRunDialog = $("new-run-dialog");
    $("tab-simple").addEventListener("click", () => switchCreateTab("simple"));
    $("tab-preset").addEventListener("click", () => switchCreateTab("preset"));
    $("tab-yaml").addEventListener("click", () => {
      // If user already typed in simple mode, preview generated YAML automatically
      if ($("simple-prompt").value.trim()) {
        try {
          $("workflow-yaml").value = buildSimpleWorkflowYaml();
        } catch {
          // keep existing YAML
        }
      }
      switchCreateTab("yaml");
    });

    const openNewRun = () => {
      populateSimpleExecutors();
      switchCreateTab("simple");
      newRunDialog.showModal();
    };
    $("simple-executor").addEventListener("change", populateSimpleModels);
    $("simple-model-select").addEventListener("change", () => {
      const isCustom = $("simple-model-select").value === "__custom__";
      $("simple-custom-model-wrap").hidden = !isCustom;
      if (isCustom) $("simple-custom-model").focus();
    });
    $("btn-new-run").addEventListener("click", openNewRun);
    $("btn-empty-new").addEventListener("click", openNewRun);
    $("btn-empty-hitl").addEventListener("click", () => startPresetDirectly("hitl_gate"));
    $("preset-select").addEventListener("change", (e) => applyPreset(e.target.value));

    newRunDialog.addEventListener("close", async () => {
      const choice = newRunDialog.returnValue;
      newRunDialog.returnValue = "";
      if (choice !== "start") return;
      try {
        let yamlText = "";
        let ctx = {};
        let customId = null;
        if (state.activeCreateTab === "simple") {
          yamlText = buildSimpleWorkflowYaml();
        } else if (state.activeCreateTab === "preset") {
          const found = state.presets.find((p) => p.id === $("preset-select").value);
          yamlText = found ? found.yaml : $("workflow-yaml").value;
        } else {
          yamlText = $("workflow-yaml").value;
          ctx = JSON.parse($("initial-context").value || "{}");
          customId = $("custom-run-id").value.trim() || null;
        }
        const resp = await api("/api/runs", {
          method: "POST",
          body: JSON.stringify({ workflow_yaml: yamlText, run_id: customId, context: ctx }),
        });
        $("custom-run-id").value = "";
        showToast(`任务已启动：${resp.run_id}`);
        await selectRun(resp.run_id);
        await refreshRunListOnly();
      } catch (err) {
        showToast(`启动失败：${err.message}`);
      }
    });

    // HITL Approval modal
    const approvalDialog = $("approval-dialog");
    $("btn-open-approval").addEventListener("click", () => {
      const pending = state.selectedSummary?.approvals?.find((a) => a.status === "pending");
      if (!pending) return;
      $("approval-node").textContent = pending.node_id;
      $("approval-summary").textContent = pending.action_summary;
      $("approval-comment").value = "";
      approvalDialog.showModal();
    });

    approvalDialog.addEventListener("close", async () => {
      const choice = approvalDialog.returnValue;
      approvalDialog.returnValue = "";
      if (choice !== "approve" && choice !== "reject") return;
      if (!state.selectedRunId) return;
      try {
        await api(`/api/runs/${encodeURIComponent(state.selectedRunId)}/${choice}`, {
          method: "POST",
          body: JSON.stringify({
            comment: $("approval-comment").value.trim() || null,
            resume: true,
          }),
        });
        showToast(choice === "approve" ? "已同意，任务继续执行中…" : "已拒绝，正在自动撤销前面的改动…");
        subscribeRunStream(state.selectedRunId);
        setTimeout(() => refreshRunListOnly().catch(() => {}), 250);
      } catch (err) {
        showToast(`操作失败：${err.message}`);
      }
    });

    // Fork modal
    const forkDialog = $("fork-dialog");
    $("btn-fork-node").addEventListener("click", () => {
      const nodeId = state.inspectedNodeId;
      const summary = state.selectedSummary;
      if (!nodeId || !summary) return;
      const spec = summary.run.workflow_snapshot?.nodes?.[nodeId] || {};
      $("fork-source-run").textContent = summary.run.id;
      $("fork-node-id").textContent = nodeId;
      const hasPrompt = spec.type === "llm" || spec.type === "agent" || spec.type === "harness";
      const hasArgs = spec.type === "tool";
      $("fork-model-wrap").hidden = !hasPrompt;
      $("fork-prompt-wrap").hidden = !hasPrompt;
      $("fork-args-wrap").hidden = !hasArgs;
      if (hasPrompt) {
        populateForkModelDatalist();
        $("fork-model").value = spec.model || "";
      }
      $("fork-prompt").value = hasPrompt ? (spec.prompt || "") : "";
      $("fork-args").value = hasArgs ? JSON.stringify(spec.args || {}, null, 2) : "";
      forkDialog.showModal();
    });

    forkDialog.addEventListener("close", async () => {
      const choice = forkDialog.returnValue;
      forkDialog.returnValue = "";
      if (choice !== "fork") return;
      const nodeId = state.inspectedNodeId;
      const sourceRunId = state.selectedRunId;
      if (!nodeId || !sourceRunId) return;
      try {
        const override = {};
        if (!$("fork-model-wrap").hidden && $("fork-model").value.trim()) {
          override.model = $("fork-model").value.trim();
        }
        if (!$("fork-prompt-wrap").hidden && $("fork-prompt").value.trim()) {
          override.prompt = $("fork-prompt").value;
        }
        if (!$("fork-args-wrap").hidden && $("fork-args").value.trim()) {
          override.args = JSON.parse($("fork-args").value);
        }
        const resp = await api(`/api/runs/${encodeURIComponent(sourceRunId)}/fork`, {
          method: "POST",
          body: JSON.stringify({
            from_node_id: nodeId,
            node_overrides: Object.keys(override).length ? { [nodeId]: override } : null,
            resume: true,
          }),
        });
        showToast(`已从「${nodeId}」分叉出新任务：${resp.run_id}`);
        await selectRun(resp.run_id);
        await refreshRunListOnly();
      } catch (err) {
        showToast(`分叉失败：${err.message}`);
      }
    });

    // Global Model Providers & Ollama Discovery modal
    const providersDialog = $("providers-dialog");
    $("btn-providers").addEventListener("click", async () => {
      try {
        const cfg = await api("/api/providers");
        $("providers-config-path").textContent = cfg.config_path;
        const local = cfg.models?.local || {};
        const cloud = cfg.models?.cloud || {};
        $("local-base-url").value = local.base_url || "http://127.0.0.1:11434/v1";
        $("local-model").value = local.model || "";
        $("cloud-base-url").value = cloud.base_url || "";
        $("cloud-model").value = cloud.model || "";
        $("cloud-key-env").value = cloud.api_key_env || "OPENAI_API_KEY";
        $("ollama-scan-status").textContent = "";
        providersDialog.showModal();
      } catch (err) {
        showToast(`读取模型设置失败：${err.message}`);
      }
    });

    $("btn-scan-ollama").addEventListener("click", async () => {
      $("ollama-scan-status").textContent = "正在扫描本机 Ollama…";
      try {
        const rawBase = $("local-base-url").value.trim() || "http://127.0.0.1:11434/v1";
        const hostBase = rawBase.replace(/\/v1\/?$/, "");
        const res = await api(`/api/providers/ollama?base_url=${encodeURIComponent(hostBase)}`);
        const dl = $("ollama-models-list");
        dl.innerHTML = "";
        for (const m of res.models || []) {
          const opt = document.createElement("option");
          opt.value = m;
          dl.appendChild(opt);
        }
        if (res.models?.length) {
          if (!$("local-model").value.trim()) $("local-model").value = res.models[0];
          $("ollama-scan-status").textContent = `找到 ${res.models.length} 个本地模型：${res.models.join(", ")}`;
        } else {
          $("ollama-scan-status").textContent = "未检测到运行中的 Ollama（如需使用本地模型，先打开 Ollama 再点扫描）";
        }
      } catch (err) {
        $("ollama-scan-status").textContent = `扫描失败：${err.message}`;
      }
    });

    providersDialog.addEventListener("close", async () => {
      const choice = providersDialog.returnValue;
      providersDialog.returnValue = "";
      if (choice !== "save") return;
      try {
        const models = {};
        if ($("local-base-url").value.trim() && $("local-model").value.trim()) {
          models.local = {
            base_url: $("local-base-url").value.trim(),
            model: $("local-model").value.trim(),
          };
        }
        if ($("cloud-base-url").value.trim() && $("cloud-model").value.trim()) {
          models.cloud = {
            base_url: $("cloud-base-url").value.trim(),
            model: $("cloud-model").value.trim(),
            api_key_env: $("cloud-key-env").value.trim() || null,
          };
        }
        await api("/api/providers", { method: "PUT", body: JSON.stringify({ models }) });
        state.providers = models;
        populateSimpleModels();
        showToast("模型设置已保存");
      } catch (err) {
        showToast(`保存失败：${err.message}`);
      }
    });

    // Local Harnesses & Agents discovery modal
    const harnessesDialog = $("harnesses-dialog");
    const addAgentDialog = $("add-agent-dialog");

    function populateAddAgentHarnesses() {
      const sel = $("agent-harness");
      sel.innerHTML = "";
      for (const h of state.harnesses) {
        const opt = document.createElement("option");
        opt.value = h.id;
        opt.textContent = `${h.id}${h.installed ? "（本机已安装）" : "（未安装）"}`;
        sel.appendChild(opt);
      }
      const localOpt = document.createElement("option");
      localOpt.value = "llm_local";
      localOpt.textContent = "本地免费模型（Ollama）";
      sel.appendChild(localOpt);
      const cloudOpt = document.createElement("option");
      cloudOpt.value = "llm_cloud";
      cloudOpt.textContent = "云端大模型（OpenAI 兼容）";
      sel.appendChild(cloudOpt);
    }

    function openAddAgentModal() {
      populateAddAgentHarnesses();
      populateForkModelDatalist();
      $("agent-file-path").value = "";
      $("agent-name").value = "";
      $("agent-model").value = "";
      $("agent-desc").value = "";
      $("agent-body").value = "";
      addAgentDialog.showModal();
    }

    function applyInspectedAgentFile(fileInfo) {
      $("agent-file-path").value = fileInfo.path || "";
      if (fileInfo.name) $("agent-name").value = fileInfo.name;
      if (fileInfo.description) $("agent-desc").value = fileInfo.description;
      if (fileInfo.model) $("agent-model").value = fileInfo.model;
      showToast(`已读取已有 Agent：${fileInfo.name}`);
    }

    $("btn-open-add-agent").addEventListener("click", openAddAgentModal);
    $("btn-simple-add-agent").addEventListener("click", () => {
      newRunDialog.close();
      openAddAgentModal();
    });

    $("btn-pick-agent-file").addEventListener("click", async () => {
      try {
        const res = await api("/api/system/pick-agent-file", { method: "POST" });
        if (!res.cancelled && res.file) {
          applyInspectedAgentFile(res.file);
        }
      } catch (err) {
        showToast(`打开文件选择器失败：${err.message}`);
      }
    });

    $("btn-load-agent-file").addEventListener("click", async () => {
      const p = $("agent-file-path").value.trim();
      if (!p) return showToast("请先输入或选择一个 .md 文件路径");
      try {
        const info = await api("/api/agents/inspect-file", {
          method: "POST",
          body: JSON.stringify({ path: p }),
        });
        applyInspectedAgentFile(info);
      } catch (err) {
        showToast(`读取文件失败：${err.message}`);
      }
    });

    addAgentDialog.addEventListener("close", async () => {
      const choice = addAgentDialog.returnValue;
      addAgentDialog.returnValue = "";
      if (choice !== "add") return;
      try {
        const res = await api("/api/agents/custom", {
          method: "POST",
          body: JSON.stringify({
            name: $("agent-name").value.trim() || null,
            harness: $("agent-harness").value,
            model: $("agent-model").value.trim() || null,
            path: $("agent-file-path").value.trim() || null,
            description: $("agent-desc").value.trim() || null,
            prompt_body: $("agent-body").value.trim() || null,
          }),
        });
        showToast(`已添加助手：${res.agent.name}`);
        await loadHarnessesIntoDialog();
      } catch (err) {
        showToast(`添加失败：${err.message}`);
      }
    });

    async function loadHarnessesIntoDialog() {
      $("harnesses-summary").textContent = "正在扫描本机已安装的 AI 助手…";
      const data = await api("/api/harnesses");
      state.harnesses = data.harnesses || [];
      state.customAgents = data.custom_agents || [];
      populateSimpleExecutors();
      const s = data.summary || {};
      $("harnesses-summary").textContent =
        `共找到 ${s.installed_harnesses || 0} 个可用工具、${s.total_agents || 0} 个专职助手、${s.total_skills || 0} 个技能（仅读取说明，绝不读取密钥）`;
      $("btn-harnesses").textContent = `本机助手 (${s.installed_harnesses || 0})`;

      const container = $("harnesses-container");
      container.innerHTML = "";

      // Show custom LLM-backed agents card if any
      const llmCustom = state.customAgents.filter(
        (a) => a.harness === "llm_local" || a.harness === "llm_cloud"
      );
      if (llmCustom.length) {
        const card = document.createElement("article");
        card.className = "harness-card";
        card.innerHTML = `
          <div class="harness-card-head">
            <div style="display:flex;align-items:center;gap:8px;">
              <strong>自定义模型助手</strong>
              <span class="badge succeeded">已添加 ${llmCustom.length} 个</span>
            </div>
          </div>
        `;
        for (const ag of llmCustom) {
          const row = document.createElement("div");
          row.className = "harness-agent-row";
          row.innerHTML = `
            <div class="harness-agent-info">
              <div class="harness-agent-name">${escapeHtml(ag.name)} <span class="badge">${escapeHtml(ag.model || ag.harness)}</span></div>
              <div class="harness-agent-desc" title="${escapeHtml(ag.description || ag.path || "")}">${escapeHtml(ag.description || ag.path || "自定义角色提示词")}</div>
            </div>
            <div class="inspector-actions">
              <button type="button" class="btn btn-primary btn-sm btn-use-custom">派给它</button>
              <button type="button" class="btn-ghost btn-del-custom">移除</button>
            </div>
          `;
          row.querySelector(".btn-use-custom").addEventListener("click", () => {
            openSimpleWithExecutor(`custom_llm:${ag.id}`);
          });
          row.querySelector(".btn-del-custom").addEventListener("click", async () => {
            await api(`/api/agents/custom/${encodeURIComponent(ag.id)}`, { method: "DELETE" });
            showToast(`已移除助手：${ag.name}`);
            await loadHarnessesIntoDialog();
          });
          card.appendChild(row);
        }
        container.appendChild(card);
      }

      const sorted = [...state.harnesses].sort(
        (a, b) => Number(b.installed) - Number(a.installed) || (b.agents?.length || 0) - (a.agents?.length || 0)
      );
      for (const h of sorted) {
        const card = document.createElement("article");
        card.className = "harness-card";
        const badgeClass = h.installed ? "succeeded" : "";
        const badgeText = h.installed ? "可用" : "未安装";
        const metaParts = [];
        if (h.binary_path) metaParts.push(h.binary_path);
        if (h.default_model) metaParts.push(`默认模型：${h.default_model}`);

        card.innerHTML = `
          <div class="harness-card-head">
            <div style="display:flex;align-items:center;gap:8px;">
              <strong>${escapeHtml(h.id)}</strong>
              <span class="badge ${badgeClass}">${badgeText}</span>
            </div>
            ${h.installed ? `<button type="button" class="btn btn-secondary btn-sm btn-use-harness">叫它干活</button>` : ""}
          </div>
          ${metaParts.length ? `<div class="harness-meta" title="${escapeHtml(metaParts.join(" · "))}">${escapeHtml(metaParts.join(" · "))}</div>` : ""}
        `;

        if (h.installed) {
          card.querySelector(".btn-use-harness").addEventListener("click", () => {
            openSimpleWithExecutor(`harness:${h.id}::${h.default_model || ""}`);
          });
        }

        if (h.agents?.length) {
          for (const ag of h.agents) {
            const row = document.createElement("div");
            row.className = "harness-agent-row";
            const customBadge = ag.scope === "custom" ? `<span class="badge succeeded">手动添加</span>` : "";
            row.innerHTML = `
              <div class="harness-agent-info">
                <div class="harness-agent-name">${escapeHtml(ag.name)} ${customBadge}</div>
                <div class="harness-agent-desc" title="${escapeHtml(ag.description || ag.path || "")}">${escapeHtml(ag.description || ag.path || "")}</div>
              </div>
              <div class="inspector-actions">
                ${h.installed ? `<button type="button" class="btn btn-primary btn-sm btn-pick-ag">派给它</button>` : ""}
                ${ag.scope === "custom" && ag.id ? `<button type="button" class="btn-ghost btn-del-ag">移除</button>` : ""}
              </div>
            `;
            if (h.installed) {
              row.querySelector(".btn-pick-ag").addEventListener("click", () => {
                openSimpleWithExecutor(`harness:${h.id}:${ag.name}:${ag.model || h.default_model || ""}`);
              });
            }
            if (ag.scope === "custom" && ag.id) {
              row.querySelector(".btn-del-ag").addEventListener("click", async () => {
                await api(`/api/agents/custom/${encodeURIComponent(ag.id)}`, { method: "DELETE" });
                showToast(`已移除助手：${ag.name}`);
                await loadHarnessesIntoDialog();
              });
            }
            card.appendChild(row);
          }
        }

        if (h.skills?.length) {
          const details = document.createElement("details");
          details.className = "harness-skills-details";
          details.innerHTML = `
            <summary>自带 ${h.skills.length} 个技能</summary>
            <div class="harness-skill-tags">${h.skills.map((sk) => `<span class="badge">${escapeHtml(sk.name)}</span>`).join("")}</div>
          `;
          card.appendChild(details);
        }
        container.appendChild(card);
      }
    }

    function openSimpleWithExecutor(executorValue) {
      harnessesDialog.close();
      populateSimpleExecutors();
      $("simple-executor").value = executorValue;
      populateSimpleModels();
      switchCreateTab("simple");
      newRunDialog.showModal();
      $("simple-prompt").focus();
    }

    $("btn-harnesses").addEventListener("click", async () => {
      harnessesDialog.showModal();
      try {
        await loadHarnessesIntoDialog();
      } catch (err) {
        $("harnesses-summary").textContent = `扫描失败：${err.message}`;
      }
    });
    $("btn-rescan-harnesses").addEventListener("click", () => {
      loadHarnessesIntoDialog().catch((err) => {
        $("harnesses-summary").textContent = `扫描失败：${err.message}`;
      });
    });
    harnessesDialog.addEventListener("close", () => {
      harnessesDialog.returnValue = "";
    });
  }

  async function triggerSigkillDemo() {
    try {
      showToast("正在模拟任务中途崩溃，请稍候 1 秒…");
      const resp = await api("/api/demo/sigkill", { method: "POST" });
      showToast("模拟崩溃完成！现在点右上角「从断点继续跑」，看看前面步骤是否被跳过。");
      await selectRun(resp.run_id);
      await refreshRunListOnly();
    } catch (err) {
      showToast(`演示失败：${err.message}`);
    }
  }

  async function boot() {
    setupDialogs();
    $("btn-refresh").addEventListener("click", () => refreshRuns().catch(() => {}));
    $("btn-close-inspector").addEventListener("click", () => { $("inspector-panel").hidden = true; });
    $("btn-sigkill-demo").addEventListener("click", triggerSigkillDemo);
    $("btn-empty-sigkill").addEventListener("click", triggerSigkillDemo);
    $("btn-resume").addEventListener("click", async () => {
      if (!state.selectedRunId) return;
      try {
        await api(`/api/runs/${encodeURIComponent(state.selectedRunId)}/resume`, { method: "POST" });
        showToast("已从断点继续执行…");
        subscribeRunStream(state.selectedRunId);
        setTimeout(() => refreshRunListOnly().catch(() => {}), 250);
      } catch (err) {
        showToast(`继续执行失败：${err.message}`);
      }
    });

    const [health, presetsData, harnessesData, providersData, ollamaData] = await Promise.all([
      api("/api/health"),
      api("/api/presets"),
      api("/api/harnesses").catch(() => ({ harnesses: [], summary: {} })),
      api("/api/providers").catch(() => ({ models: {} })),
      api("/api/providers/ollama").catch(() => ({ models: [] })),
    ]);
    state.workspaceRoot = health.workspace_root || ".";
    state.harnesses = harnessesData.harnesses || [];
    state.customAgents = harnessesData.custom_agents || [];
    state.providers = providersData.models || {};
    state.ollamaModels = ollamaData.models || [];
    $("version-label").textContent = `v${health.version} · 多 Agent 调度台`;
    $("db-path").textContent = health.db_path;
    $("db-path").title = health.db_path;
    if (harnessesData.summary?.installed_harnesses != null) {
      $("btn-harnesses").textContent = `本机助手 (${harnessesData.summary.installed_harnesses})`;
    }

    state.presets = presetsData.presets || [];
    const sel = $("preset-select");
    sel.innerHTML = "";
    for (const p of state.presets) {
      const opt = document.createElement("option");
      opt.value = p.id;
      opt.textContent = p.title;
      sel.appendChild(opt);
    }
    if (state.presets.length) applyPreset(state.presets[0].id);
    populateSimpleExecutors();

    await refreshRuns();
    state.listTimer = setInterval(() => {
      refreshRunListOnly().catch(() => {});
    }, 4000);
  }

  boot().catch((err) => showToast(`初始化失败：${err.message}`));
})();
