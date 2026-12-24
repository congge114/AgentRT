(() => {
  const state = {
    runs: [],
    selectedRunId: null,
    selectedSummary: null,
    inspectedNodeId: null,
    presets: [],
    workspaceRoot: ".",
    eventSource: null,
    listTimer: null,
  };

  const $ = (id) => document.getElementById(id);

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

  function renderRunList() {
    const ul = $("run-list");
    ul.innerHTML = "";
    if (!state.runs.length) {
      const li = document.createElement("li");
      li.className = "panel-hint";
      li.style.padding = "8px";
      li.textContent = "暂无运行记录";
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
          <span class="badge ${escapeHtml(run.status)}">${escapeHtml(run.status)}</span>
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
      stage.innerHTML = "<div class='panel-hint'>无节点定义</div>";
      return;
    }

    // BFS topological layering from entry (including parallel branches)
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
          edges.push({ from: id, to: b, label: "branch" });
          nextTargets.push(b);
        }
        for (const e of spec.edges || []) {
          for (const b of spec.branches) {
            edges.push({ from: b, to: e.to, label: e.when || "" });
          }
          if (!spec.branches.length) edges.push({ from: id, to: e.to, label: e.when || "" });
          nextTargets.push(e.to);
        }
      } else {
        for (const e of spec.edges || []) {
          edges.push({ from: id, to: e.to, label: e.when || "" });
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

    const boxW = 156;
    const boxH = 54;
    const gapX = 56;
    const gapY = 22;
    const pad = 18;
    const pos = new Map();
    let maxX = 0;
    let maxY = 0;
    const sortedLevels = [...columns.keys()].sort((a, b) => a - b);
    sortedLevels.forEach((lvl, colIdx) => {
      const colNodes = columns.get(lvl);
      colNodes.forEach((id, rowIdx) => {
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
        const typeLabel = nodes[id].type || "node";
        return `
          <g class="dag-node" data-node-id="${escapeHtml(id)}" transform="translate(${p.x},${p.y})">
            <rect width="${boxW}" height="${boxH}" rx="10" fill="var(--bg-elevated)" stroke="${stroke}" stroke-width="1.8" />
            <text x="12" y="23" fill="var(--text-primary)" font-size="12" font-weight="600">${escapeHtml(id.slice(0, 18))}</text>
            <text x="12" y="40" fill="var(--text-secondary)" font-size="11">${escapeHtml(typeLabel)} · ${escapeHtml(st)}</text>
          </g>
        `;
      })
      .join("");

    stage.innerHTML = `<svg width="${Math.max(maxX, 420)}" height="${Math.max(maxY, 96)}" role="img" aria-label="Workflow DAG">${edgeSvg}${nodeSvg}</svg>`;
    stage.querySelectorAll(".dag-node").forEach((el) => {
      el.addEventListener("click", () => inspectNode(el.dataset.nodeId));
    });
  }

  function inspectNode(nodeId) {
    const summary = state.selectedSummary;
    if (!summary) return;
    state.inspectedNodeId = nodeId;
    const nodeAttempts = summary.attempts.filter(
      (a) => a.node_id === nodeId || a.node_id.startsWith(`${nodeId}::turn_`)
    );
    const nodeSpec = summary.run.workflow_snapshot?.nodes?.[nodeId] || {};
    $("inspector-title").textContent = `节点详情：${nodeId}`;
    $("inspector-body").textContent = JSON.stringify(
      { spec: nodeSpec, attempts: nodeAttempts },
      null,
      2
    );
    $("btn-fork-node").hidden = !summary.run.workflow_snapshot?.nodes?.[nodeId];
    $("inspector-panel").hidden = false;
  }

  function renderAttempts(summary) {
    const tbody = $("attempts-tbody");
    tbody.innerHTML = "";
    $("attempt-count").textContent = `${summary.attempts.length} 条记录`;
    for (const att of summary.attempts) {
      const tr = document.createElement("tr");
      const routeText = att.model_tier ? `${att.model_tier} (${att.model_name || ""})` : "—";
      const durText = att.duration_ms != null ? `${att.duration_ms} ms` : "—";
      const tokText = att.total_tokens != null ? `${att.total_tokens}` : "—";
      tr.innerHTML = `
        <th scope="row">${escapeHtml(att.node_id)}</th>
        <td>${escapeHtml(att.kind)}</td>
        <td>#${escapeHtml(att.attempt_no)}</td>
        <td><span class="badge ${escapeHtml(att.status)}">${escapeHtml(att.status)}</span></td>
        <td>${escapeHtml(routeText)}</td>
        <td>${escapeHtml(durText)}</td>
        <td>${escapeHtml(tokText)}</td>
        <td><button type="button" class="btn-ghost">查看 I/O</button></td>
      `;
      tr.querySelector("button").addEventListener("click", () => {
        state.inspectedNodeId = null;
        $("btn-fork-node").hidden = true;
        $("inspector-title").textContent = `Attempt #${att.attempt_no} · ${att.node_id} (${att.kind})`;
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
    statusBadge.textContent = run.status;
    statusBadge.className = `badge ${run.status}`;
    $("detail-run-id").textContent = run.id;
    $("detail-workflow-name").textContent = run.workflow_name;

    const errEl = $("detail-error");
    if (run.error) {
      errEl.textContent = run.error;
      errEl.hidden = false;
    } else {
      errEl.hidden = true;
    }

    $("metric-current-node").textContent = run.current_node_id || "完成";
    $("metric-duration").textContent = `${metrics.total_duration_ms || 0} ms`;
    $("metric-tokens").textContent = `${metrics.total_tokens || 0}`;
    const tiers = Object.entries(metrics.tier_counts || {});
    $("metric-tiers").textContent = tiers.length
      ? tiers.map(([k, v]) => `${k}:${v}`).join(" / ")
      : "纯沙盒工具";

    const pendingApproval = approvals.find((a) => a.status === "pending");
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
        refreshRunListOnly();
      } catch {
        // ignore malformed chunk
      }
    });
    es.addEventListener("done", () => {
      closeEventStream();
      refreshRunListOnly();
    });
    es.onerror = () => {
      closeEventStream();
    };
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
      // Run may have been removed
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

  // Fallback light-dismiss when closedby="any" is unsupported (Safari/WebKit)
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

  function setupDialogs() {
    installDialogClosedByFallback();

    const newRunDialog = $("new-run-dialog");
    const openNewRun = () => {
      if (state.presets.length && !$("workflow-yaml").value.trim()) {
        applyPreset(state.presets[0].id);
      }
      newRunDialog.showModal();
    };
    $("btn-new-run").addEventListener("click", openNewRun);
    $("btn-empty-new").addEventListener("click", openNewRun);

    $("preset-select").addEventListener("change", (e) => applyPreset(e.target.value));

    newRunDialog.addEventListener("close", async () => {
      const choice = newRunDialog.returnValue;
      newRunDialog.returnValue = "";
      if (choice !== "start") return;
      try {
        const ctx = JSON.parse($("initial-context").value || "{}");
        const resp = await api("/api/runs", {
          method: "POST",
          body: JSON.stringify({
            workflow_yaml: $("workflow-yaml").value,
            run_id: $("custom-run-id").value.trim() || null,
            context: ctx,
          }),
        });
        $("custom-run-id").value = "";
        showToast(`已启动运行：${resp.run_id}`);
        await selectRun(resp.run_id);
        await refreshRuns();
      } catch (err) {
        showToast(`启动失败：${err.message}`);
      }
    });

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
        showToast(choice === "approve" ? "已批准并继续执行" : "已拒绝，正在触发 Saga 回滚");
        subscribeRunStream(state.selectedRunId);
        setTimeout(refreshRunListOnly, 250);
      } catch (err) {
        showToast(`审批操作失败：${err.message}`);
      }
    });

    // Checkpoint Fork modal
    const forkDialog = $("fork-dialog");
    $("btn-fork-node").addEventListener("click", () => {
      const nodeId = state.inspectedNodeId;
      const summary = state.selectedSummary;
      if (!nodeId || !summary) return;
      const spec = summary.run.workflow_snapshot?.nodes?.[nodeId] || {};
      $("fork-source-run").textContent = summary.run.id;
      $("fork-node-id").textContent = nodeId;
      const hasPrompt = spec.type === "llm" || spec.type === "agent";
      const hasArgs = spec.type === "tool";
      $("fork-prompt-wrap").hidden = !hasPrompt;
      $("fork-args-wrap").hidden = !hasArgs;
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
        showToast(`已从 ${nodeId} 分叉出新运行：${resp.run_id}`);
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
        showToast(`读取模型配置失败：${err.message}`);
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
          $("ollama-scan-status").textContent = `已发现 ${res.models.length} 个本机模型：${res.models.join(", ")}`;
        } else {
          $("ollama-scan-status").textContent = "未检测到运行中的本机 Ollama（可先运行 ollama serve）";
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
        showToast("已保存全局模型配置");
      } catch (err) {
        showToast(`保存配置失败：${err.message}`);
      }
    });

    // Local Harnesses & Agents discovery modal
    const harnessesDialog = $("harnesses-dialog");
    async function loadHarnessesIntoDialog() {
      $("harnesses-summary").textContent = "正在扫描本机 Harness 与 Agent…";
      const data = await api("/api/harnesses");
      const s = data.summary || {};
      $("harnesses-summary").textContent =
        `已发现 ${s.installed_harnesses || 0} 个已安装 Harness、${s.total_agents || 0} 个自定义 Agent、${s.total_skills || 0} 个 Skills（仅读取元数据，不读取任何密钥文件）`;
      $("btn-harnesses").textContent = `本机 Harness (${s.installed_harnesses || 0})`;

      const container = $("harnesses-container");
      container.innerHTML = "";
      const sorted = [...(data.harnesses || [])].sort(
        (a, b) => Number(b.installed) - Number(a.installed) || (b.agents?.length || 0) - (a.agents?.length || 0)
      );
      for (const h of sorted) {
        const card = document.createElement("article");
        card.className = "harness-card";
        const badgeClass = h.installed ? "succeeded" : "";
        const badgeText = h.installed ? "已安装" : "未安装";
        const metaParts = [];
        if (h.binary_path) metaParts.push(h.binary_path);
        if (h.default_model) metaParts.push(`model=${h.default_model}`);

        card.innerHTML = `
          <div class="harness-card-head">
            <div style="display:flex;align-items:center;gap:8px;">
              <strong>${escapeHtml(h.id)}</strong>
              <span class="badge ${badgeClass}">${badgeText}</span>
            </div>
            ${h.installed ? `<button type="button" class="btn btn-secondary btn-sm btn-use-harness">编排此 Harness</button>` : ""}
          </div>
          ${metaParts.length ? `<div class="harness-meta" title="${escapeHtml(metaParts.join(" · "))}">${escapeHtml(metaParts.join(" · "))}</div>` : ""}
        `;

        if (h.installed) {
          card.querySelector(".btn-use-harness").addEventListener("click", () => {
            openHarnessWorkflowTemplate(h.id, null, h.default_model);
          });
        }

        if (h.agents?.length) {
          for (const ag of h.agents) {
            const row = document.createElement("div");
            row.className = "harness-agent-row";
            row.innerHTML = `
              <div class="harness-agent-info">
                <div class="harness-agent-name">${escapeHtml(ag.name)}</div>
                <div class="harness-agent-desc" title="${escapeHtml(ag.description || ag.path)}">${escapeHtml(ag.description || ag.path)}</div>
              </div>
              ${h.installed ? `<button type="button" class="btn btn-primary btn-sm">编排此 Agent</button>` : ""}
            `;
            if (h.installed) {
              row.querySelector("button").addEventListener("click", () => {
                openHarnessWorkflowTemplate(h.id, ag.name, ag.model || h.default_model);
              });
            }
            card.appendChild(row);
          }
        }

        if (h.skills?.length) {
          const details = document.createElement("details");
          details.className = "harness-skills-details";
          details.innerHTML = `
            <summary>已发现 ${h.skills.length} 个 Skills</summary>
            <div class="harness-skill-tags">${h.skills.map((sk) => `<span class="badge">${escapeHtml(sk.name)}</span>`).join("")}</div>
          `;
          card.appendChild(details);
        }
        container.appendChild(card);
      }
    }

    function openHarnessWorkflowTemplate(harnessId, agentName, modelName) {
      harnessesDialog.close();
      const lines = [
        `name: harness-${harnessId}${agentName ? `-${agentName}` : ""}`,
        "entry: run_harness",
        "rollback_on_failure: true",
        "sandbox:",
        `  workspace_root: ${JSON.stringify(state.workspaceRoot)}`,
        "  default_timeout_sec: 120",
        "nodes:",
        "  run_harness:",
        "    type: harness",
        `    harness: ${harnessId}`,
      ];
      if (agentName) lines.push(`    agent: ${agentName}`);
      if (modelName) lines.push(`    model: ${modelName}`);
      lines.push('    prompt: "Summarize the files in the current workspace in 3 concise bullet points."');
      $("workflow-yaml").value = lines.join("\n") + "\n";
      $("preset-desc").textContent = `已基于本机 ${harnessId}${agentName ? ` / ${agentName}` : ""} 生成可持久化编排的工作流模板。`;
      newRunDialog.showModal();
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

  function applyPreset(presetId) {
    const found = state.presets.find((p) => p.id === presetId);
    if (!found) return;
    $("preset-select").value = found.id;
    $("preset-desc").textContent = found.description;
    $("workflow-yaml").value = found.yaml;
  }

  async function triggerSigkillDemo() {
    try {
      showToast("正在启动真实子进程并注入 SIGKILL…");
      const resp = await api("/api/demo/sigkill", { method: "POST" });
      showToast(resp.message);
      await selectRun(resp.run_id);
      await refreshRuns();
    } catch (err) {
      showToast(`SIGKILL 演示失败：${err.message}`);
    }
  }

  async function boot() {
    setupDialogs();
    $("btn-refresh").addEventListener("click", refreshRuns);
    $("btn-close-inspector").addEventListener("click", () => { $("inspector-panel").hidden = true; });
    $("btn-sigkill-demo").addEventListener("click", triggerSigkillDemo);
    $("btn-empty-sigkill").addEventListener("click", triggerSigkillDemo);
    $("btn-resume").addEventListener("click", async () => {
      if (!state.selectedRunId) return;
      try {
        await api(`/api/runs/${encodeURIComponent(state.selectedRunId)}/resume`, { method: "POST" });
        showToast(`已触发断点续跑：${state.selectedRunId}`);
        subscribeRunStream(state.selectedRunId);
        setTimeout(refreshRunListOnly, 250);
      } catch (err) {
        showToast(`续跑失败：${err.message}`);
      }
    });

    const [health, presetsData, harnessesData] = await Promise.all([
      api("/api/health"),
      api("/api/presets"),
      api("/api/harnesses").catch(() => ({ summary: {} })),
    ]);
    state.workspaceRoot = health.workspace_root || ".";
    $("version-label").textContent = `v${health.version} · Durable Runtime`;
    $("db-path").textContent = health.db_path;
    $("db-path").title = health.db_path;
    if (harnessesData.summary?.installed_harnesses != null) {
      $("btn-harnesses").textContent = `本机 Harness (${harnessesData.summary.installed_harnesses})`;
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

    await refreshRuns();
    state.listTimer = setInterval(() => {
      refreshRunListOnly().catch(() => {});
    }, 4000);
  }

  boot().catch((err) => showToast(`初始化失败：${err.message}`));
})();
