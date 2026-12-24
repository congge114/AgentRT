(() => {
  const STATUS_LABELS = {
    pending: "等待开始",
    running: "运行中",
    waiting_approval: "等你确认",
    succeeded: "已完成",
    failed: "失败",
    cancelled: "已停止",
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
    auto_team: "多 Agent 团队",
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
    dispatchMode: "auto_team",
    selectedPlatform: "antigravity",
    eventSource: null,
    listTimer: null,
    listSeq: 0,
    selectSeq: 0,
    filter: "",
    reconnectTimer: null,
    activeView: null,
    manualView: false,
    logsOpened: false,
    resultText: "",
    snapshotTime: 0,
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

  function showToast(msg, icon, duration = 4500) {
    const el = $("toast");
    const dialogs = document.querySelectorAll("dialog[open]");
    const host = dialogs[dialogs.length - 1] || $("workspace");
    if (el.parentElement !== host) host.append(el);
    el.textContent = msg;
    if (icon) el.prepend(iconSvg(icon));
    el.hidden = false;
    clearTimeout(el._timer);
    el._timer = setTimeout(() => { el.hidden = true; }, duration);
  }

  function escapeHtml(value) {
    return String(value ?? "")
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;")
      .replaceAll('"', "&quot;")
      .replaceAll("'", "&#39;");
  }

  function element(tag, text, className) {
    const el = document.createElement(tag);
    if (text != null) el.textContent = text;
    if (className) el.className = className;
    return el;
  }

  function iconSvg(id, cls = "icon") {
    const ns = "http://www.w3.org/2000/svg";
    const svg = document.createElementNS(ns, "svg");
    const use = document.createElementNS(ns, "use");
    svg.setAttribute("class", cls);
    svg.setAttribute("aria-hidden", "true");
    use.setAttribute("href", `#ic-${id}`);
    svg.append(use);
    return svg;
  }

  function iconButton(id, label, handler) {
    const button = actionButton(null, handler);
    button.title = label;
    button.setAttribute("aria-label", label);
    button.append(iconSvg(id));
    return button;
  }

  function actionButton(label, handler, className = "btn-ghost") {
    const button = element("button", label, className);
    button.type = "button";
    button.addEventListener("click", handler);
    return button;
  }

  async function copyText(text) {
    if (!text) return;
    try {
      await navigator.clipboard.writeText(text);
    } catch {
      const input = element("textarea");
      input.className = "sr-only";
      input.value = text;
      document.body.append(input);
      input.select();
      try {
        if (!document.execCommand("copy")) throw new Error();
      } catch {
        return showToast("复制失败，请手动选择文本复制");
      } finally {
        input.remove();
      }
    }
    showToast("已复制", "check", 1600);
  }

  function appendInline(parent, text) {
    const tokens = /`([^`\n]+)`|\*\*([^*\n]+)\*\*|\*([^*\n]+)\*/g;
    let start = 0;
    for (const match of text.matchAll(tokens)) {
      if (match.index > start) parent.append(element("span", text.slice(start, match.index)));
      const tag = match[1] ? "code" : match[2] ? "strong" : "em";
      parent.append(element(tag, match[1] || match[2] || match[3]));
      start = match.index + match[0].length;
    }
    if (start < text.length) parent.append(element("span", text.slice(start)));
    return parent;
  }

  function renderMarkdown(container, text) {
    const lines = String(text ?? "").replace(/\r\n?/g, "\n").split("\n");
    const fragment = document.createDocumentFragment();
    const listItem = /^\s*([-*]|\d+\.)\s+(.+)$/;
    const cells = (line) => line.trim().replace(/^\||\|$/g, "").split("|").map((s) => s.trim());
    const isTable = (i) => lines[i].includes("|") && lines[i + 1]?.includes("|")
      && cells(lines[i + 1]).every((cell) => /^:?-{3,}:?$/.test(cell));
    const beginsBlock = (i) => /^\s*(?:```|#{1,4}\s|>|$)/.test(lines[i]) || listItem.test(lines[i]) || isTable(i);
    let i = 0;
    while (i < lines.length) {
      const line = lines[i].trim();
      const heading = line.match(/^(#{1,4})\s+(.+)/);
      const item = lines[i].match(listItem);
      if (!line) {
        i++;
      } else if (line.startsWith("```")) {
        const body = [];
        i++;
        while (i < lines.length && lines[i].trim() !== "```") body.push(lines[i++]);
        if (i < lines.length) i++;
        const code = body.join("\n");
        const block = element("div", null, "md-code");
        const header = element("div", null, "md-code-header");
        header.append(element("span", line.slice(3).trim() || "代码"), iconButton("copy", "复制代码", () => copyText(code)));
        const pre = element("pre");
        pre.append(element("code", code));
        block.append(header, pre);
        fragment.append(block);
      } else if (heading) {
        fragment.append(appendInline(element("h" + heading[1].length), heading[2]));
        i++;
      } else if (isTable(i)) {
        const wrap = element("div", null, "md-table");
        const table = element("table");
        const head = table.createTHead().insertRow();
        for (const cell of cells(lines[i])) head.append(appendInline(element("th"), cell));
        i += 2;
        const body = table.createTBody();
        while (i < lines.length && lines[i].includes("|") && !lines[i].trim().startsWith("```")) {
          const row = body.insertRow();
          for (const cell of cells(lines[i++])) appendInline(row.insertCell(), cell);
        }
        wrap.append(table);
        fragment.append(wrap);
      } else if (item) {
        const ordered = item[1].endsWith(".");
        const list = element(ordered ? "ol" : "ul");
        if (ordered) list.start = parseInt(item[1], 10);
        while (i < lines.length) {
          const next = lines[i].match(listItem);
          if (!next || next[1].endsWith(".") !== ordered) break;
          list.append(appendInline(element("li"), next[2]));
          i++;
        }
        fragment.append(list);
      } else if (line.startsWith(">")) {
        const quote = [];
        while (i < lines.length && /^\s*>/.test(lines[i])) quote.push(lines[i++].replace(/^\s*> ?/, ""));
        fragment.append(appendInline(element("blockquote"), quote.join("\n")));
      } else {
        const paragraph = [lines[i++]];
        while (i < lines.length && !beginsBlock(i)) paragraph.push(lines[i++]);
        fragment.append(appendInline(element("p"), paragraph.join("\n")));
      }
    }
    container.replaceChildren(fragment);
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

  const PLATFORM_NAMES = {
    antigravity: "Antigravity (agy)",
    codex: "Codex",
    claude: "Claude Code",
    gemini: "Gemini CLI",
    opencode: "OpenCode",
    aider: "Aider",
    cursor: "Cursor",
    goose: "Goose",
    llm_local: "本地 Ollama",
    llm_cloud: "云端模型",
    agent_auto: "自主多步助手",
  };

  function availablePlatforms() {
    const list = [];
    for (const h of state.harnesses) {
      if (h.installed) {
        const count = (h.agents?.length || 0) + (h.skills?.length || 0);
        list.push({
          id: h.id,
          label: `${PLATFORM_NAMES[h.id] || h.id}${count ? ` (${count})` : ""}`,
        });
      }
    }
    list.push({ id: "llm_local", label: "本地 Ollama" });
    list.push({ id: "llm_cloud", label: "云端模型" });
    list.push({ id: "agent_auto", label: "自主多步助手" });
    return list;
  }

  function renderPlatformPills() {
    const wrap = $("simple-platform-pills");
    const platforms = availablePlatforms();
    if (!platforms.some((p) => p.id === state.selectedPlatform)) {
      state.selectedPlatform = platforms[0]?.id || "llm_local";
    }
    wrap.innerHTML = "";
    for (const p of platforms) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = `platform-pill${p.id === state.selectedPlatform ? " active" : ""}`;
      btn.setAttribute("role", "radio");
      btn.setAttribute("aria-checked", String(p.id === state.selectedPlatform));
      btn.textContent = p.label;
      btn.addEventListener("click", () => {
        state.selectedPlatform = p.id;
        renderPlatformPills();
        populateSimpleAgents();
      });
      wrap.appendChild(btn);
    }
  }

  function updateSimpleExecutorHint() {
    const plat = state.selectedPlatform;
    if (state.dispatchMode === "auto_team") {
      $("simple-executor-hint").textContent =
        `由 ${PLATFORM_NAMES[plat] || plat} 作为主控自动拆解子任务，并行派给勾选的团队成员执行并汇总最终结果。`;
      return;
    }
    const val = $("simple-agent-select").value;
    if (plat === "llm_local") {
      $("simple-executor-hint").textContent = "直接调用本机 Ollama 模型（可在左侧「模型设置」一键扫描本机模型）。";
      return;
    }
    if (plat === "llm_cloud") {
      $("simple-executor-hint").textContent = "直接调用你在「模型设置」里配置的云端模型。";
      return;
    }
    if (plat === "agent_auto") {
      $("simple-executor-hint").textContent = "自主多步助手会在沙盒内自己读/写文件，每轮自动落盘支持断点续跑。";
      return;
    }
    const h = state.harnesses.find((x) => x.id === plat);
    if (!val) {
      $("simple-executor-hint").textContent = `使用 ${PLATFORM_NAMES[plat] || plat} 的默认主 Agent 执行任务。`;
      return;
    }
    if (val.startsWith("custom_llm:")) {
      const ag = state.customAgents.find((a) => `custom_llm:${a.id}` === val);
      $("simple-executor-hint").textContent = ag?.description || "使用你手动添加的自定义助手。";
      return;
    }
    const ag = (h?.agents || []).find((a) => a.name === val) || (h?.skills || []).find((s) => s.name === val);
    $("simple-executor-hint").textContent = ag?.description
      ? `${val}：${ag.description}`
      : `通过 ${PLATFORM_NAMES[plat] || plat} 运行「${val}」。`;
  }

  function populateSimpleAgents(preferredAgent = null) {
    const sel = $("simple-agent-select");
    const plat = state.selectedPlatform;
    sel.innerHTML = "";

    const addOption = (parent, value, label) => {
      const opt = document.createElement("option");
      opt.value = value;
      opt.textContent = label;
      parent.appendChild(opt);
    };

    const h = state.harnesses.find((x) => x.id === plat);
    if (h) {
      addOption(sel, "", `默认主 Agent（直接用 ${PLATFORM_NAMES[plat] || plat}）`);
      if (h.agents?.length) {
        const grp = document.createElement("optgroup");
        grp.label = `${plat === "antigravity" ? "agy" : plat} 专职 Agent (${h.agents.length})`;
        for (const ag of h.agents) {
          const tag = ag.scope === "custom" ? " / 手动添加" : ag.scope === "system" ? " / 内置" : "";
          addOption(grp, ag.name, `${ag.name}${tag}`);
        }
        sel.appendChild(grp);
      }
      if (h.skills?.length) {
        const grp = document.createElement("optgroup");
        grp.label = `${plat === "antigravity" ? "agy" : plat} 技能 (${h.skills.length})`;
        for (const sk of h.skills) {
          addOption(grp, sk.name, `${sk.name}（技能）`);
        }
        sel.appendChild(grp);
      }
    } else if (plat === "llm_local" || plat === "llm_cloud") {
      addOption(sel, "", plat === "llm_local" ? "默认本地助手" : "默认云端助手");
      const customLlm = state.customAgents.filter((a) => a.harness === plat);
      if (customLlm.length) {
        const grp = document.createElement("optgroup");
        grp.label = `已添加的自定义助手 (${customLlm.length})`;
        for (const ag of customLlm) {
          addOption(grp, `custom_llm:${ag.id}`, ag.name);
        }
        sel.appendChild(grp);
      }
    } else {
      addOption(sel, "", "自主多步助手（可读写沙盒文件）");
    }

    if (preferredAgent != null) {
      sel.value = preferredAgent;
    }
    updateSimpleExecutorHint();
    populateSimpleModels();
  }

  function populateSimpleModels() {
    const plat = state.selectedPlatform;
    const chosenAgent = $("simple-agent-select").value;
    const sel = $("simple-model-select");
    sel.innerHTML = "";

    const candidates = [];
    const seen = new Set();
    const addCandidate = (id, label) => {
      if (!id || seen.has(id)) return;
      seen.add(id);
      candidates.push({ id, label: label || id });
    };

    let defaultLabel = "默认模型";
    const h = state.harnesses.find((item) => item.id === plat);

    if (h) {
      const ag = (h.agents || []).find((a) => a.name === chosenAgent);
      const defModel = ag?.model || h.default_model || "";
      if (defModel) defaultLabel = `默认（${defModel}）`;
      if (ag?.model) addCandidate(ag.model, ag.model);
      for (const m of h.model_options || []) addCandidate(m.id, m.label);
      for (const id of h.available_models || []) addCandidate(id, id);
    } else if (plat === "llm_local") {
      const ag = state.customAgents.find((a) => `custom_llm:${a.id}` === chosenAgent);
      const saved = ag?.model || state.providers?.local?.model;
      if (saved) {
        defaultLabel = `默认（${saved}）`;
        addCandidate(saved, saved);
      }
      for (const m of state.ollamaModels) addCandidate(m, m);
    } else {
      const ag = state.customAgents.find((a) => `custom_llm:${a.id}` === chosenAgent);
      const savedCloud = ag?.model || state.providers?.cloud?.model;
      const savedLocal = state.providers?.local?.model;
      if (savedCloud) {
        defaultLabel = `默认（${savedCloud}）`;
        addCandidate(savedCloud, savedCloud);
      } else if (savedLocal) {
        defaultLabel = `默认（${savedLocal}）`;
        addCandidate(savedLocal, savedLocal);
      }
      for (const m of [...state.ollamaModels, "gpt-4o-mini", "gpt-4o", "deepseek-chat", "claude-3-7-sonnet"]) {
        addCandidate(m, m);
      }
    }

    const defOpt = document.createElement("option");
    defOpt.value = "";
    defOpt.textContent = defaultLabel;
    sel.appendChild(defOpt);

    for (const m of candidates) {
      const opt = document.createElement("option");
      opt.value = m.id;
      opt.textContent = m.label;
      sel.appendChild(opt);
    }

    const customOpt = document.createElement("option");
    customOpt.value = "__custom__";
    customOpt.textContent = "自定义输入模型名…";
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

  function setDispatchMode(mode) {
    state.dispatchMode = mode;
    const isTeam = mode === "auto_team";
    $("mode-auto-team").classList.toggle("active", isTeam);
    $("mode-auto-team").setAttribute("aria-checked", String(isTeam));
    $("mode-single").classList.toggle("active", !isTeam);
    $("mode-single").setAttribute("aria-checked", String(!isTeam));

    $("simple-agent-field").hidden = isTeam;
    $("simple-subtasks-field").hidden = !isTeam;
    $("simple-team-roster-wrap").hidden = !isTeam;
    $("simple-platform-label").textContent = isTeam
      ? "1. 选择主控规划平台（由它拆任务与汇总）"
      : "1. 选择平台（可直接选 agy 或 codex）";
    $("simple-model-label").textContent = isTeam
      ? "2. 选择主控模型（可自选或手填）"
      : "3. 选择模型（可自选或手填）";
    $("simple-approval-label").textContent = isTeam
      ? "拆完分工方案后，先弹窗给我看一眼再派发"
      : "执行前先弹窗让我确认（防误操作）";
    updateSimpleExecutorHint();
  }

  function populateTeamRoster() {
    const grid = $("simple-team-roster");
    grid.innerHTML = "";
    const workers = [];
    const seen = new Set();
    const pushWorker = (key, label, spec, checked = true) => {
      if (seen.has(key)) return;
      seen.add(key);
      workers.push({ key, label, spec, checked });
    };

    for (const h of state.harnesses) {
      if (!h.installed) continue;
      const platShort = h.id === "antigravity" ? "agy" : h.id;
      pushWorker(
        `${h.id}::__default__`,
        `${platShort} / 主 Agent`,
        { harness: h.id, description: `${PLATFORM_NAMES[h.id] || h.id} 通用执行助手` },
        true
      );
      for (const ag of (h.agents || []).slice(0, 6)) {
        const defaultOn =
          ag.scope === "custom" ||
          ["review-agent", "badtest-auditor", "vibecraft-reviewer"].includes(ag.name);
        pushWorker(
          `${h.id}::${ag.name}`,
          `${platShort} / ${ag.name}`,
          {
            harness: h.id,
            agent: ag.name,
            ...(ag.model ? { model: ag.model } : {}),
            description: ag.description || `${platShort} 专职助手 ${ag.name}`,
          },
          defaultOn
        );
      }
    }
    for (const ag of state.customAgents) {
      if (ag.harness === "llm_local" || ag.harness === "llm_cloud") {
        pushWorker(
          `custom::${ag.id}`,
          `${ag.name} (${ag.harness === "llm_local" ? "Ollama" : "云端"})`,
          {
            harness: ag.harness,
            ...(ag.model ? { model: ag.model } : {}),
            description: ag.description || ag.name,
          },
          true
        );
      }
    }
    if (!workers.length) {
      pushWorker("llm_local", "本地 Ollama 助手", { harness: "llm_local", description: "本地模型执行器" }, true);
      pushWorker("llm_cloud", "云端大模型助手", { harness: "llm_cloud", description: "云端模型执行器" }, true);
    }

    for (const w of workers) {
      const lbl = document.createElement("label");
      lbl.className = "roster-item";
      lbl.title = w.spec.description || w.label;
      const cb = document.createElement("input");
      cb.type = "checkbox";
      cb.checked = w.checked;
      cb.dataset.spec = JSON.stringify(w.spec);
      const txt = document.createElement("span");
      txt.textContent = w.label;
      lbl.append(cb, txt);
      grid.appendChild(lbl);
    }
  }

  function selectedTeamWorkers() {
    const picked = [];
    for (const cb of $("simple-team-roster").querySelectorAll("input[type='checkbox']:checked")) {
      try {
        picked.push(JSON.parse(cb.dataset.spec));
      } catch {
        // ignore
      }
    }
    return picked;
  }

  async function rememberWorkspace(path) {
    if (!path) return;
    state.workspaceRoot = path;
    try {
      await api("/api/ui-prefs", { method: "PUT", body: JSON.stringify({ last_workspace: path }) });
    } catch (err) {
      showToast(`无法保存工作目录：${err.message}`);
    }
  }

  function applyTeamPreset(preset) {
    const workers = preset.workers || preset.team_workers || [];
    const checkboxes = [...$("simple-team-roster").querySelectorAll("input")];
    const picked = new Set();
    for (const worker of workers) {
      const match = checkboxes.find((cb) => {
        const spec = JSON.parse(cb.dataset.spec);
        return !picked.has(cb) && spec.harness === worker.harness && spec.agent === worker.agent
          && (!worker.model || spec.model === worker.model)
          && (worker.agent || !worker.description || spec.description === worker.description);
      });
      if (match) picked.add(match);
    }
    for (const cb of checkboxes) cb.checked = picked.has(cb);
    if (picked.size !== workers.length) showToast(`有 ${workers.length - picked.size} 个助手不可用，请核对团队成员`);
  }

  async function refreshTeamPresets() {
    const data = await api("/api/team-presets");
    const bar = $("team-presets-bar");
    bar.replaceChildren();
    const presets = Array.isArray(data) ? data : data.presets || data.team_presets || [];
    for (const preset of presets) {
      const group = element("span", null, "preset-chip");
      const remove = iconButton("x", `删除预设 ${preset.name}`, async () => {
        if (!confirm(`删除团队预设「${preset.name}」？`)) return;
        try {
          await api(`/api/team-presets/${encodeURIComponent(preset.id)}`, { method: "DELETE" });
          await refreshTeamPresets();
        } catch (err) {
          showToast(err.message);
        }
      });
      group.append(actionButton(preset.name, () => applyTeamPreset(preset)), remove);
      bar.append(group);
    }
  }

  function setupWorkspaceAndTeams() {
    $("btn-pick-workspace").addEventListener("click", async () => {
      try {
        const data = await api("/api/system/pick-folder", { method: "POST" });
        const path = data.path || data.folder;
        if (data.cancelled || !path) return;
        $("simple-workspace").value = path;
        await rememberWorkspace(path);
      } catch (err) {
        showToast(`选择文件夹失败：${err.message}`);
      }
    });
    const nameRow = $("preset-name-row");
    const nameField = $("team-preset-name");
    $("btn-save-team-preset").addEventListener("click", () => {
      nameRow.hidden = !nameRow.hidden;
      if (!nameRow.hidden) nameField.focus();
    });
    nameField.addEventListener("keydown", (event) => {
      if (event.isComposing || event.metaKey) return;
      if (event.key === "Enter" || event.key === "Escape") {
        event.preventDefault();
        if (event.key === "Enter") $("btn-confirm-team-preset").click();
        else nameRow.hidden = true;
      }
    });
    $("btn-confirm-team-preset").addEventListener("click", async () => {
      const workers = selectedTeamWorkers();
      if (!workers.length) return showToast("请至少勾选一个助手");
      const name = nameField.value.trim();
      if (!name) return nameField.focus();
      try {
        await api("/api/team-presets", { method: "POST", body: JSON.stringify({ name, workers }) });
        nameRow.hidden = true;
        nameField.value = "";
        await refreshTeamPresets();
      } catch (err) {
        showToast(`保存团队预设失败：${err.message}`);
      }
    });
  }

  function buildSimpleWorkflowYaml() {
    const plat = state.selectedPlatform;
    const chosenAgent = $("simple-agent-select").value;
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
      "  default_timeout_sec: 180",
      "nodes:",
      "  main_task:",
    ];

    if (state.dispatchMode === "auto_team") {
      const workers = selectedTeamWorkers();
      if (!workers.length) throw new Error("请至少勾选 1 个参与分工的 Agent");
      const maxSub = Number($("simple-max-subtasks").value || 3);
      lines.push("    type: auto_team");
      lines.push(`    max_subtasks: ${maxSub}`);
      lines.push(`    max_concurrency: ${Math.min(maxSub, 4)}`);
      if (state.harnesses.some((h) => h.id === plat)) {
        lines.push(`    planner_harness: ${plat}`);
      } else if (plat === "llm_local" || plat === "llm_cloud") {
        lines.push(`    planner_harness: ${plat}`);
      }
      if (chosenModel) lines.push(`    planner_model: ${yamlQuote(chosenModel)}`);
      if (needApproval) lines.push("    require_plan_approval: true");
      lines.push(`    team_workers: ${JSON.stringify(workers)}`);
      lines.push(`    prompt: ${yamlQuote(prompt)}`);
      return lines.join("\n") + "\n";
    }

    if (state.harnesses.some((h) => h.id === plat)) {
      lines.push("    type: harness");
      lines.push(`    harness: ${plat}`);
      if (chosenAgent) lines.push(`    agent: ${yamlQuote(chosenAgent)}`);
      if (chosenModel) lines.push(`    model: ${yamlQuote(chosenModel)}`);
    } else if (plat === "llm_local" || plat === "llm_cloud") {
      const tier = plat === "llm_local" ? "local" : "cloud";
      lines.push("    type: llm");
      lines.push(`    tier: ${tier}`);
      const ag = state.customAgents.find((a) => `custom_llm:${a.id}` === chosenAgent);
      const effModel = chosenModel || ag?.model;
      if (effModel) lines.push(`    model: ${yamlQuote(effModel)}`);
      const sysPrompt = ag?.prompt_body || ag?.description;
      if (sysPrompt) lines.push(`    system: ${yamlQuote(sysPrompt)}`);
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
    if (!$("simple-workspace").value.trim()) {
      $("simple-workspace").value = state.workspaceRoot;
    }
    renderPlatformPills();
    populateSimpleAgents();
    populateTeamRoster();
    setDispatchMode(state.dispatchMode);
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

  function relativeTime(date) {
    const minutes = Math.floor((Date.now() - date.getTime()) / 60000);
    if (!Number.isFinite(minutes)) return "";
    if (minutes < 1) return "刚刚";
    if (minutes < 60) return `${minutes} 分钟前`;
    if (minutes < 1440) return `${Math.floor(minutes / 60)} 小时前`;
    return `${Math.floor(minutes / 1440)} 天前`;
  }

  async function deleteRun(run) {
    if (!confirm(`确定删除「${run.workflow_name}」的任务记录？此操作无法撤销。`)) return;
    try {
      await api(`/api/runs/${encodeURIComponent(run.id)}`, { method: "DELETE" });
      if (state.selectedRunId === run.id) await selectRun(null);
      await refreshRunListOnly();
    } catch (err) {
      showToast(`删除失败：${err.message}`);
    }
  }

  function renderRunList() {
    const ul = $("run-list");
    const today = new Date();
    today.setHours(0, 0, 0, 0);
    const yesterday = new Date(today);
    yesterday.setDate(today.getDate() - 1);
    const groups = { 待确认: [], 今天: [], 昨天: [], 更早: [] };
    for (const run of state.runs) {
      const date = new Date(run.updated_at || run.created_at || run.started_at);
      const group = run.status === "waiting_approval" ? "待确认"
        : date >= today ? "今天" : date >= yesterday ? "昨天" : "更早";
      groups[group].push({ run, date });
    }
    const fragment = document.createDocumentFragment();
    if (!state.runs.length) fragment.append(element("li", "暂无符合条件的任务", "panel-hint"));
    for (const [name, entries] of Object.entries(groups)) {
      if (!entries.length) continue;
      fragment.append(element("li", name, "run-group"));
      for (const { run, date } of entries) {
        const active = run.id === state.selectedRunId;
        const item = element("li", null, active ? "run-item active" : "run-item");
        item.dataset.id = run.id;
        const button = actionButton("", () => selectRun(run.id), "run-select");
        button.setAttribute("aria-current", String(active));
        const top = element("span", null, "run-item-top");
        const dot = element("span", null, `status-dot ${run.status}`);
        dot.title = labelStatus(run.status);
        dot.setAttribute("role", "img");
        dot.setAttribute("aria-label", dot.title);
        top.append(dot, element("span", run.workflow_name, "run-item-name"));
        const meta = [relativeTime(date), run.current_node_id].filter(Boolean).join(" / ");
        button.append(top, element("span", meta, "run-item-meta"));
        const actions = element("span", null, "run-actions");
        actions.append(iconButton("copy", "复制任务 ID", () => copyText(run.id)),
          iconButton("trash", "删除任务", () => deleteRun(run)));
        item.append(button, actions);
        fragment.append(item);
      }
    }
    const focused = document.activeElement;
    const row = focused?.closest(".run-item");
    const index = row ? [...row.querySelectorAll("button")].indexOf(focused) : -1;
    ul.replaceChildren(fragment);
    if (index >= 0) {
      const next = [...ul.children].find((li) => li.dataset.id === row.dataset.id);
      next?.querySelectorAll("button")[index]?.focus({ preventScroll: true });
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
    const current = summary.run.current_node_id;
    if (current && summary.run.status === "running" && !map[current]) map[current] = "running";
    return map;
  }

  function renderDag(summary) {
    const stage = $("dag-stage");
    const wf = summary.run.workflow_snapshot || {};
    const origNodes = wf.nodes || {};
    const nodes = {};
    const displayLabels = {};
    for (const [k, v] of Object.entries(origNodes)) {
      nodes[k] = v;
      displayLabels[k] = k;
    }

    // Dynamically expand auto_team nodes into Plan -> Parallel Workers -> Synthesize graph
    for (const [id, spec] of Object.entries(origNodes)) {
      if (spec.type !== "auto_team") continue;
      const planId = `${id}::plan`;
      const synthId = `${id}::synthesize`;
      const planAtt = [...summary.attempts].reverse().find((a) => a.node_id === planId && a.status === "succeeded");
      const subtasks = planAtt?.output?.subtasks || [];
      const workerIds = subtasks.map((s) => `${id}::worker::${s.id}`);

      delete nodes[id];
      nodes[planId] = {
        type: "auto_team",
        edges: workerIds.length ? workerIds.map((w) => ({ to: w })) : [{ to: synthId }],
      };
      displayLabels[planId] = "1. 主控拆解任务";

      for (const s of subtasks) {
        const wId = `${id}::worker::${s.id}`;
        const who = s.agent || s.harness || s.tier || "agent";
        nodes[wId] = { type: "harness", edges: [{ to: synthId }] };
        displayLabels[wId] = `${s.title || s.id} (${who})`;
      }
      nodes[synthId] = { type: "auto_team", edges: spec.edges || [] };
      displayLabels[synthId] = "3. 汇总最终结果";
    }

    const nodeIds = Object.keys(nodes);
    if (!nodeIds.length) {
      stage.innerHTML = "<div class='panel-hint'>暂无流程图节点</div>";
      return;
    }

    const levels = new Map();
    const queue = [];
    const entryKey = origNodes[wf.entry]?.type === "auto_team" ? `${wf.entry}::plan` : wf.entry;
    if (entryKey && nodes[entryKey]) {
      levels.set(entryKey, 0);
      queue.push(entryKey);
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

    const boxW = 188;
    const boxH = 60;
    const gapX = 54;
    const gapY = 20;
    const pad = 16;
    const pos = new Map();
    let maxX = 0;
    let maxY = 0;
    const rows = Math.max(...Array.from(columns.values(), column => column.length));
    [...columns.keys()].sort((a, b) => a - b).forEach((lvl, colIdx) => {
      const offset = (rows - columns.get(lvl).length) / 2;
      columns.get(lvl).forEach((id, rowIdx) => {
        const x = pad + colIdx * (boxW + gapX);
        const y = pad + (rowIdx + offset) * (boxH + gapY);
        pos.set(id, { x, y });
        maxX = Math.max(maxX, x + boxW + pad);
        maxY = Math.max(maxY, y + boxH + pad);
      });
    });

    const statusMap = buildNodeStatusMap(summary);
    const graphKey = JSON.stringify([summary.run.id, nodes, displayLabels, statusMap]);
    if (state.graphKey === graphKey) return;
    state.graphKey = graphKey;
    const focusedNode = stage.contains(document.activeElement) ? document.activeElement.dataset.nodeId : null;
    const dotColors = {
      succeeded: "var(--ok)",
      running: "var(--info)",
      waiting_approval: "var(--warn)",
      interrupted: "var(--warn)",
      failed: "var(--danger)",
      rolled_back: "var(--danger)",
      rolling_back: "var(--warn)",
    };

    const defs = `<defs>
      <marker id="dag-arrow" viewBox="0 0 8 8" refX="7" refY="4" markerWidth="6" markerHeight="6" orient="auto">
        <path d="M0 0 8 4 0 8Z" fill="var(--text-muted)"/>
      </marker>
      <clipPath id="dag-label"><rect x="26" y="6" width="${boxW - 36}" height="48"/></clipPath>
    </defs>`;
    const edgeSvg = edges
      .filter((e) => pos.has(e.from) && pos.has(e.to))
      .map((e) => {
        const a = pos.get(e.from);
        const b = pos.get(e.to);
        const x1 = a.x + boxW;
        const y1 = a.y + boxH / 2;
        const x2 = b.x - 4;
        const y2 = b.y + boxH / 2;
        const mx = (x1 + x2) / 2;
        return `<path d="M ${x1} ${y1} C ${mx} ${y1}, ${mx} ${y2}, ${x2} ${y2}" fill="none" stroke="var(--text-muted)" stroke-opacity=".65" stroke-width="1.25" marker-end="url(#dag-arrow)"/>`;
      })
      .join("");

    const nodeSvg = nodeIds
      .map((id) => {
        const p = pos.get(id);
        const st = statusMap[id] || "pending";
        const color = Object.hasOwn(dotColors, st) ? dotColors[st] : "var(--text-muted)";
        const title = displayLabels[id] || id;
        const shortTitle = title.length > 19 ? title.slice(0, 18) + "…" : title;
        const typeLabel = labelType(nodes[id].type || "node");
        return `
          <g class="dag-node${st === "running" ? " is-running" : ""}" role="button" tabindex="0" data-node-id="${escapeHtml(id)}" transform="translate(${p.x},${p.y})">
            <title>${escapeHtml(title)} / ${escapeHtml(labelStatus(st))}</title>
            <rect width="${boxW}" height="${boxH}" rx="8" fill="var(--bg-surface)" stroke="var(--border-strong)"/>
            ${st === "running" ? '<circle class="dag-halo" cx="14" cy="21" r="7" fill="var(--info)"/>' : ""}
            <circle cx="14" cy="21" r="3.5" fill="${color}"/>
            <g clip-path="url(#dag-label)">
              <text x="26" y="25" fill="var(--text-primary)" font-size="13" font-weight="600">${escapeHtml(shortTitle)}</text>
              <text x="26" y="44" fill="var(--text-secondary)" font-size="11">${escapeHtml(typeLabel)} / ${escapeHtml(labelStatus(st))}</text>
            </g>
          </g>
        `;
      })
      .join("");

    stage.innerHTML = `<svg width="${maxX}" height="${maxY}" role="group" aria-label="任务流程图">${defs}${edgeSvg}${nodeSvg}</svg>`;
    stage.querySelectorAll(".dag-node").forEach((el) => {
      if (focusedNode === el.dataset.nodeId) el.focus({ preventScroll: true });
      el.addEventListener("click", () => inspectNode(el.dataset.nodeId));
      el.addEventListener("keydown", (event) => {
        if (event.key === "Enter" || event.key === " ") {
          event.preventDefault();
          inspectNode(el.dataset.nodeId);
        }
      });
    });
  }

  function summarizeOutput(att) {
    if (!att) return "这一步还没有执行结果。";
    if (att.error) return `执行出错：${att.error}`;
    const out = att.output;
    if (out == null) return "无输出内容。";
    if (typeof out === "string") return out;
    if (typeof out === "object") {
      if (typeof out.final_summary === "string" && out.final_summary.trim()) return out.final_summary.trim();
      if (out.strategy && Array.isArray(out.subtasks)) {
        const lines = [`规划策略：${out.strategy}`, ""];
        for (const s of out.subtasks) {
          lines.push(`- [${s.id}] ${s.title} 分配给 ${s.harness || s.tier || "llm"}${s.agent ? ` / ${s.agent}` : ""}`);
          lines.push(`  指令：${s.prompt}`);
        }
        return lines.join("\n");
      }
      if (typeof out.stdout === "string" && out.stdout.trim()) return out.stdout.trim();
      if (typeof out.content === "string" && out.content.trim()) return out.content.trim();
      for (const key of ["final_result", "final_answer", "answer", "text", "result", "summary"]) {
        if (typeof out[key] === "string" && out[key].trim()) return out[key].trim();
      }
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
    renderMarkdown($("inspector-readable"), summarizeOutput(latest));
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
        $("inspector-title").textContent = `${att.node_id} / 第 ${att.attempt_no} 次${labelKind(att.kind)}`;
        setView("dag", true);
        renderMarkdown($("inspector-readable"), summarizeOutput(att));
        $("inspector-body").textContent = JSON.stringify(att, null, 2);
        $("inspector-panel").hidden = false;
        $("inspector-panel").scrollIntoView({ block: "nearest" });
      });
      tbody.appendChild(tr);
    }
  }

  const views = ["result", "dag", "timeline"];
  const terminal = new Set(["succeeded", "failed", "cancelled", "rolled_back", "interrupted"]);
  const ticking = new Set(["running", "rolling_back"]);

  function setView(view, manual = false) {
    state.activeView = view;
    if (manual) state.manualView = true;
    for (const name of views) {
      const tab = $(`vtab-${name}`);
      tab.setAttribute("aria-selected", String(name === view));
      tab.tabIndex = name === view ? 0 : -1;
      $(`vpane-${name}`).hidden = name !== view;
    }
    const summary = state.selectedSummary;
    if (!summary) return;
    const showFailure = view === "result" && terminal.has(summary.run.status);
    $("detail-error").hidden = !summary.run.error || showFailure;
    $("guide-banner").hidden = !$("guide-banner").textContent || (showFailure && summary.run.status === "rolled_back");
    if (view === "result") renderResult(summary);
    if (view === "timeline") renderAttempts(summary);
    if (view === "dag") {
      renderDag(summary);
      if (state.inspectedNodeId && !$("inspector-panel").hidden) inspectNode(state.inspectedNodeId);
    }
  }

  function latestWorkers(summary) {
    const workers = new Map();
    const nodes = summary.run.workflow_snapshot?.nodes || {};
    for (const attempt of summary.attempts) {
      const [parent, worker] = attempt.node_id.split("::worker::");
      if (worker && nodes[parent]?.type === "auto_team" && attempt.kind !== "compensate") {
        workers.set(attempt.node_id, attempt);
      }
    }
    return [...workers.values()];
  }

  function recoveryMessage(summary) {
    const info = summary.rollback_summary;
    if (!info) return "暂无回滚记录，请核对工作目录和外部工具的改动。";
    const describe = (items) => {
      if (!Array.isArray(items)) return items ?? "未记录";
      if (!items.length) return "无";
      return items.map((item) => typeof item === "string" ? item
        : item.path || item.node_id || JSON.stringify(item)).join("、");
    };
    return [
      `已恢复文件：${describe(info.restored_files)}`,
      `已补偿步骤：${describe(info.compensated_steps)}`,
      `外部步骤（需自行核对）：${describe(info.external_steps)}`,
    ].join("\n");
  }

  function renderResult(summary) {
    const { run, attempts } = summary;
    const unsuccessful = terminal.has(run.status) && run.status !== "succeeded";
    const failure = $("result-failure");
    failure.hidden = !unsuccessful;
    if (unsuccessful) {
      const retry = !$("btn-retry-workers").hidden ? "。可在上方重试失败子任务" : "";
      failure.textContent = `${run.error || labelStatus(run.status)}${retry}\n${recoveryMessage(summary)}`;
    }

    const last = [...attempts].reverse().find((a) =>
      a.kind !== "compensate" && a.status === "succeeded" && a.output != null &&
      !a.node_id.includes("::worker::") && !a.node_id.endsWith("::plan"));
    const output = summary.final_result ?? summary.final_summary ?? run.final_result
      ?? run.context?.final_summary ?? (run.status === "succeeded" ? last?.output : null);
    const ready = run.status === "succeeded" || unsuccessful;
    const content = ready && output != null ? summarizeOutput({ output }) : "";
    $("btn-copy-result").disabled = !content;
    const placeholder = ready ? "暂无可显示的最终结果。" : "任务完成后，最终结果将显示在这里。";
    if (state.resultText !== content || (!content && $("result-markdown").textContent !== placeholder)) {
      state.resultText = content;
      renderMarkdown($("result-markdown"), content || placeholder);
    }
    $("result-json").textContent = JSON.stringify(output ?? last?.output ?? run.context ?? {}, null, 2);
    const container = $("result-workers");
    const opened = new Set([...container.querySelectorAll("details[open]")].map((d) => d.dataset.worker));
    container.replaceChildren();
    for (const worker of latestWorkers(summary)) {
      const details = element("details");
      details.dataset.worker = worker.node_id;
      details.open = opened.has(worker.node_id);
      const title = worker.node_id.split("::worker::").pop();
      const body = element("div", null, "markdown-body");
      renderMarkdown(body, summarizeOutput(worker));
      details.append(element("summary", `子任务 ${title} / ${labelStatus(worker.status)}`), body);
      container.append(details);
    }
  }

  function formatDuration(ms) {
    if (ms < 1000) return `${Math.round(ms)} ms`;
    const seconds = Math.floor(ms / 1000);
    if (seconds < 60) return `${seconds} 秒`;
    const hours = Math.floor(seconds / 3600);
    return `${hours ? hours + " 小时 " : ""}${Math.floor(seconds / 60) % 60} 分 ${seconds % 60} 秒`;
  }

  function updateElapsed() {
    const summary = state.selectedSummary;
    if (!summary) return;
    const { timing = {}, metrics = {}, run } = summary;
    const active = ticking.has(run.status);
    const start = Date.parse(run.started_at || run.created_at);
    const end = active ? state.snapshotTime : Date.parse(run.finished_at || run.updated_at);
    const base = timing.wall_duration_ms ?? (end - start);
    const wall = Math.max(0, base + (active ? Date.now() - state.snapshotTime : 0));
    const cumulative = timing.cumulative_duration_ms ?? metrics.total_duration_ms ?? 0;
    $("metric-duration").textContent = Number.isFinite(wall) ? formatDuration(wall) : "—";
    $("duration-hint").textContent = cumulative > wall * 1.15 ? `并行累计 ${formatDuration(cumulative)}` : "";
  }

  function renderLogs(summary) {
    const logs = summary.live_logs || [];
    const pre = $("live-log-body");
    const follow = pre.scrollHeight - pre.clientHeight - pre.scrollTop < 24;
    const format = (entry) => {
      if (typeof entry === "string") return entry;
      if (Array.isArray(entry)) return entry.map(format).join("\n");
      const message = entry?.text ?? entry?.line ?? entry?.message ?? entry?.content ?? entry?.chunk;
      return message == null ? JSON.stringify(entry) : [entry.node_id, message].filter(Boolean).join("  ");
    };
    const text = typeof logs === "string" || Array.isArray(logs) ? format(logs)
      : Object.entries(logs).map(([step, lines]) => `[${step}]\n${format(lines)}`).join("\n");
    $("live-step").textContent = summary.run.current_node_id || labelStatus(summary.run.status);
    $("btn-copy-log").disabled = !text;
    if (text && !state.logsOpened && ticking.has(summary.run.status)) {
      $("live-console").open = true;
      state.logsOpened = true;
    }
    const visibleText = text || (ticking.has(summary.run.status) ? "等待输出…" : "暂无实时日志输出");
    if (pre.textContent !== visibleText) {
      pre.textContent = visibleText;
      if (follow) pre.scrollTop = pre.scrollHeight;
    }
  }

  function renderDetail(summary) {
    const previous = state.selectedSummary?.run.status;
    state.selectedSummary = summary;
    state.snapshotTime = Date.now();
    $("empty-state").hidden = true;
    $("run-detail").hidden = false;
    const { run, metrics = {}, approvals } = summary;
    const dot = element("span", null, "status-dot");
    dot.setAttribute("aria-hidden", "true");
    $("detail-status").replaceChildren(dot, labelStatus(run.status));
    $("detail-status").className = `badge ${run.status}`;
    $("btn-copy-run-id").title = run.id;
    $("detail-workflow-name").textContent = run.workflow_name;
    const pending = approvals.find((a) => a.status === "pending");
    const waiting = run.status === "waiting_approval" && pending;
    const resumable = run.status === "interrupted" ||
      (["running", "pending", "rolling_back"].includes(run.status) && run.owner_pid == null);
    const guide = $("guide-banner");
    guide.textContent = waiting ? `等待确认 / ${pending.action_summary}`
      : resumable ? "任务已保存断点，可从断点继续跑。"
      : run.status === "rolled_back" ? recoveryMessage(summary) : "";
    guide.hidden = !guide.textContent;
    $("detail-error").hidden = !run.error;
    $("detail-error").textContent = run.error || "";
    if (run.error) $("detail-error").prepend(iconSvg("alert"));

    $("metric-current-node").textContent = run.current_node_id || labelStatus(run.status);
    $("metric-current-node").title = $("metric-current-node").textContent;
    updateElapsed();
    $("metric-tokens").textContent = (metrics.total_tokens || 0).toLocaleString();
    const tiers = Object.keys(metrics.tier_counts || {}).map((t) => t.replace(/^harness:/, ""));
    const models = summary.attempts.map((a) => a.model_name).filter(Boolean);
    const executors = [...new Set([...tiers, ...models])].join(" / ") || "本地沙盒";
    $("metric-tiers").textContent = executors;
    $("metric-tiers").title = executors;
    $("btn-open-approval").hidden = !waiting;
    $("btn-resume").hidden = !resumable;
    $("btn-stop").hidden = !["pending", "running", "waiting_approval"].includes(run.status);
    $("btn-retry-workers").hidden = !["failed", "cancelled"].includes(run.status) ||
      !latestWorkers(summary).some((a) => ["failed", "interrupted"].includes(a.status));
    renderLogs(summary);
    const defaultView = terminal.has(run.status) ? "result" : "dag";
    setView(!state.manualView && previous !== run.status ? defaultView : state.activeView || defaultView);
  }

  function closeEventStream() {
    clearTimeout(state.reconnectTimer);
    state.eventSource?.close();
    state.eventSource = null;
    $("sse-badge").hidden = true;
  }

  function subscribeRunStream(runId, seq, delay = 1000) {
    if (seq !== state.selectSeq || state.selectedRunId !== runId || terminal.has(state.selectedSummary?.run.status)) return;
    if (typeof EventSource === "undefined") return;
    const es = new EventSource(`/api/runs/${encodeURIComponent(runId)}/events`);
    state.eventSource = es;
    const current = () => state.eventSource === es && state.selectSeq === seq;
    const badge = $("sse-badge");
    const reconnect = () => {
      if (!current()) return;
      closeEventStream();
      if (terminal.has(state.selectedSummary?.run.status)) return;
      badge.hidden = false;
      badge.textContent = "重连中…";
      state.reconnectTimer = setTimeout(() => subscribeRunStream(runId, seq, Math.min(delay * 2, 8000)), delay);
    };
    es.onopen = () => {
      if (!current()) return;
      badge.hidden = false;
      badge.textContent = "实时同步中";
    };
    es.addEventListener("snapshot", (event) => {
      if (!current()) return;
      let snapshot;
      try {
        snapshot = JSON.parse(event.data);
      } catch {
        return reconnect();
      }
      if (snapshot.run?.id !== runId) return;
      const previous = state.selectedSummary?.run;
      if (previous?.updated_at !== snapshot.run.updated_at || previous?.status !== snapshot.run.status) delay = 1000;
      renderDetail(snapshot);
      if (terminal.has(snapshot.run.status)) closeEventStream();
      if (previous?.status !== snapshot.run.status || previous?.current_node_id !== snapshot.run.current_node_id) {
        refreshRunListOnly().catch(() => {});
      }
    });
    es.addEventListener("done", reconnect);
    es.onerror = reconnect;
  }

  async function refreshRunListOnly() {
    const seq = ++state.listSeq;
    const params = new URLSearchParams({ limit: "60", q: $("run-search").value.trim(), status: state.filter });
    const data = await api(`/api/runs?${params}`);
    if (seq !== state.listSeq) return;
    state.runs = data.runs || [];
    renderRunList();
  }

  async function refreshRuns() {
    const id = state.selectedRunId;
    await Promise.all([refreshRunListOnly(), id && selectRun(id)]);
  }

  async function selectRun(runId) {
    const seq = ++state.selectSeq;
    closeEventStream();
    if (state.selectedRunId !== runId) {
      state.selectedRunId = runId;
      state.selectedSummary = null;
      state.inspectedNodeId = null;
      state.graphKey = null;
      state.activeView = null;
      state.manualView = false;
      state.logsOpened = false;
      state.resultText = "";
      $("inspector-panel").hidden = true;
      $("run-detail").hidden = true;
      $("empty-state").hidden = Boolean(runId);
      $("result-workers").replaceChildren();
      $("result-raw").open = false;
      $("live-console").open = false;
      $("live-log-body").textContent = "";
      $("workspace").scrollTop = 0;
      renderRunList();
    }
    if (!runId) return;
    try {
      const summary = await api(`/api/runs/${encodeURIComponent(runId)}`);
      if (seq !== state.selectSeq || summary.run.id !== runId) return;
      renderDetail(summary);
      subscribeRunStream(runId, seq);
    } catch (err) {
      if (seq !== state.selectSeq) return;
      $("empty-state").hidden = !!state.selectedSummary;
      showToast(`读取任务失败：${err.message}`);
    }
  }

  async function runAction(action, message, body) {
    const id = state.selectedRunId;
    const seq = state.selectSeq;
    if (!id) return;
    try {
      await api(`/api/runs/${encodeURIComponent(id)}/${action}`, { method: "POST", body: JSON.stringify(body) });
      if (seq !== state.selectSeq) return;
      showToast(message);
      await selectRun(id);
      refreshRunListOnly().catch(() => {});
    } catch (err) {
      showToast(`操作失败：${err.message}`);
    }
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
    $("mode-auto-team").addEventListener("click", () => setDispatchMode("auto_team"));
    $("mode-single").addEventListener("click", () => setDispatchMode("single"));
    $("simple-agent-select").addEventListener("change", () => {
      updateSimpleExecutorHint();
      populateSimpleModels();
    });
    $("simple-model-select").addEventListener("change", () => {
      const isCustom = $("simple-model-select").value === "__custom__";
      $("simple-custom-model-wrap").hidden = !isCustom;
      if (isCustom) $("simple-custom-model").focus();
    });
    $("btn-refresh-models").addEventListener("click", async () => {
      const plat = state.selectedPlatform;
      showToast("正在拉取最新可用模型列表…");
      try {
        if (plat === "llm_local") {
          const res = await api("/api/providers/ollama");
          state.ollamaModels = res.models || [];
          populateSimpleModels();
          showToast(`已刷新本地模型（${state.ollamaModels.length} 个）`);
          return;
        }
        const h = state.harnesses.find((x) => x.id === plat);
        if (h) {
          const res = await api(`/api/harnesses/${encodeURIComponent(plat)}/models?refresh=true`);
          h.model_options = res.model_options || [];
          h.available_models = h.model_options.map((m) => m.id);
          populateSimpleModels();
          showToast(`已刷新 ${PLATFORM_NAMES[plat] || plat} 模型（${h.model_options.length} 个）`);
        }
      } catch (err) {
        showToast(`刷新模型失败：${err.message}`);
      }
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
          rememberWorkspace($("simple-workspace").value.trim() || state.workspaceRoot);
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
      const { run } = state.selectedSummary;
      const workflow = run.workflow_snapshot || {};
      const node = workflow.nodes?.[pending.node_id.split("::")[0]] || {};
      const executor = node.harness || node.planner_harness || node.model || labelType(node.type) || pending.node_id;
      const scope = workflow.rollback_on_failure === false ? "未启用失败自动回滚"
        : workflow.rollback_on_failure === true ? "失败时仅回滚有记录的沙盒操作和可补偿步骤" : "回滚范围以工作流记录为准";
      $("approval-meta-tags").replaceChildren(
        element("span", `目录 / ${workflow.sandbox?.workspace_root || run.workspace_root || "未指定"}`, "badge"),
        element("span", `执行者 / ${executor}`, "badge"),
        element("span", `${scope}，外部 CLI 改动需自行核对`, "badge")
      );
      approvalDialog.dataset.run = run.id;
      approvalDialog.dataset.node = pending.node_id;
      $("approval-node").textContent = pending.node_id;
      $("approval-summary").textContent = pending.action_summary;
      $("approval-comment").value = "";
      approvalDialog.showModal();
    });

    approvalDialog.addEventListener("close", async () => {
      const choice = approvalDialog.returnValue;
      approvalDialog.returnValue = "";
      if (choice !== "approve" && choice !== "reject") return;
      if (approvalDialog.dataset.run !== state.selectedRunId ||
          !state.selectedSummary?.approvals.some((a) => a.status === "pending" && a.node_id === approvalDialog.dataset.node)) {
        return showToast("待确认步骤已变更，请重新查看");
      }
      await runAction(choice, choice === "approve" ? "已同意，任务继续执行中…" : "已拒绝，请查看执行记录和回滚详情", {
        comment: $("approval-comment").value.trim() || null,
        resume: true,
      });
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

    function populateQuickImportAgents() {
      const sel = $("agent-quick-import");
      sel.innerHTML = "";
      const placeholder = document.createElement("option");
      placeholder.value = "";
      placeholder.textContent = "— 点此直接选取本机 agy / codex 里的 Agent 或技能 —";
      sel.appendChild(placeholder);

      for (const h of state.harnesses) {
        if (!h.agents?.length && !h.skills?.length) continue;
        const grp = document.createElement("optgroup");
        grp.label = `${PLATFORM_NAMES[h.id] || h.id}`;
        for (const ag of h.agents || []) {
          const opt = document.createElement("option");
          opt.value = JSON.stringify({
            harness: h.id,
            name: ag.name,
            path: ag.path || "",
            model: ag.model || h.default_model || "",
            description: ag.description || "",
          });
          opt.textContent = `[Agent] ${ag.name}${ag.description ? ` — ${ag.description.slice(0, 32)}` : ""}`;
          grp.appendChild(opt);
        }
        for (const sk of h.skills || []) {
          const opt = document.createElement("option");
          opt.value = JSON.stringify({
            harness: h.id,
            name: sk.name,
            path: sk.path || "",
            model: h.default_model || "",
            description: sk.description || "",
          });
          opt.textContent = `[技能] ${sk.name}${sk.description ? ` — ${sk.description.slice(0, 32)}` : ""}`;
          grp.appendChild(opt);
        }
        sel.appendChild(grp);
      }
    }

    $("agent-quick-import").addEventListener("change", (e) => {
      if (!e.target.value) return;
      try {
        const picked = JSON.parse(e.target.value);
        $("agent-harness").value = picked.harness;
        $("agent-name").value = picked.name;
        $("agent-file-path").value = picked.path || "";
        $("agent-model").value = picked.model || "";
        $("agent-desc").value = picked.description || "";
        showToast(`已载入 ${picked.harness} 的「${picked.name}」，可改名或改模型后保存`);
      } catch {
        // ignore
      }
    });

    function openAddAgentModal() {
      populateAddAgentHarnesses();
      populateQuickImportAgents();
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
      $("harnesses-label").textContent = `本机助手 (${s.installed_harnesses || 0})`;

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
            openSimpleWithPlatform(ag.harness, `custom_llm:${ag.id}`);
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
          ${metaParts.length ? `<div class="harness-meta" title="${escapeHtml(metaParts.join(" / "))}">${escapeHtml(metaParts.join(" / "))}</div>` : ""}
        `;

        if (h.installed) {
          card.querySelector(".btn-use-harness").addEventListener("click", () => {
            openSimpleWithPlatform(h.id, "");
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
                openSimpleWithPlatform(h.id, ag.name);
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

    function openSimpleWithPlatform(platformId, agentValue) {
      harnessesDialog.close();
      state.selectedPlatform = platformId;
      state.dispatchMode = "single";
      if (!$("simple-workspace").value.trim()) {
        $("simple-workspace").value = state.workspaceRoot;
      }
      renderPlatformPills();
      populateSimpleAgents(agentValue);
      populateTeamRoster();
      setDispatchMode("single");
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

  function toggleSidebar() {
    const collapsed = document.querySelector(".app-shell").classList.toggle("sidebar-collapsed");
    $("btn-toggle-sidebar").setAttribute("aria-expanded", String(!collapsed));
    if (collapsed) $("more-tools-menu").hidePopover?.();
  }

  function setupWorkbench() {
    $("btn-toggle-sidebar").addEventListener("click", toggleSidebar);
    let searchTimer;
    $("run-search").addEventListener("input", () => {
      ++state.listSeq;
      clearTimeout(searchTimer);
      searchTimer = setTimeout(() => refreshRunListOnly().catch((err) => showToast(err.message)), 220);
    });
    const filters = $("run-filter-bar").querySelectorAll("button");
    for (const filter of filters) {
      filter.addEventListener("click", () => {
        clearTimeout(searchTimer);
        state.filter = filter.dataset.status;
        for (const button of filters) button.setAttribute("aria-pressed", String(button === filter));
        refreshRunListOnly().catch((err) => showToast(err.message));
      });
    }
    for (const [i, name] of views.entries()) {
      const tab = $(`vtab-${name}`);
      tab.addEventListener("click", () => setView(name, true));
      tab.addEventListener("keydown", (event) => {
        const positions = { ArrowLeft: i + views.length - 1, ArrowRight: i + 1, Home: 0, End: views.length - 1 };
        if (!Object.hasOwn(positions, event.key)) return;
        event.preventDefault();
        const next = views[positions[event.key] % views.length];
        setView(next, true);
        $(`vtab-${next}`).focus();
      });
    }
    $("btn-copy-run-id").addEventListener("click", () => copyText(state.selectedRunId));
    $("btn-copy-result").addEventListener("click", () => copyText(state.resultText));
    $("btn-copy-log").addEventListener("click", (event) => {
      event.preventDefault();
      copyText($("live-log-body").textContent);
    });
    $("btn-stop").addEventListener("click", () => runAction("cancel", "已请求停止任务"));
    $("btn-retry-workers").addEventListener("click", () => runAction("retry-workers", "已请求重试失败子任务"));
    $("btn-resume").addEventListener("click", () => runAction("resume", "已请求从断点继续执行"));
    $("btn-refresh").addEventListener("click", () => refreshRuns().catch((err) => showToast(err.message)));
    $("btn-close-inspector").addEventListener("click", () => { $("inspector-panel").hidden = true; });
    $("btn-sigkill-demo").addEventListener("click", () => {
      $("more-tools-menu").hidePopover?.();
      triggerSigkillDemo();
    });
    $("btn-empty-sigkill").addEventListener("click", triggerSigkillDemo);
    document.addEventListener("keydown", (event) => {
      if (!event.metaKey || event.altKey || event.ctrlKey || event.isComposing) return;
      const key = event.key.toLowerCase();
      const dialogs = document.querySelectorAll("dialog[open]");
      const dialog = dialogs[dialogs.length - 1];
      if (dialog && key === "enter") {
        event.preventDefault();
        if (!event.repeat) dialog.querySelector("form").requestSubmit(dialog.querySelector("button[type=submit].btn-primary"));
      } else if (!dialog && ["n", "k", "\\"].includes(key)) {
        event.preventDefault();
        if (event.repeat) return;
        if (key === "n") $("btn-new-run").click();
        if (key === "\\") toggleSidebar();
        if (key === "k") {
          if ($("btn-toggle-sidebar").getAttribute("aria-expanded") === "false") toggleSidebar();
          $("run-search").focus();
          $("run-search").select();
        }
      }
    });
    setInterval(() => {
      if (ticking.has(state.selectedSummary?.run.status)) updateElapsed();
    }, 1000);
  }

  async function boot() {
    setupDialogs();
    setupWorkspaceAndTeams();
    setupWorkbench();
    refreshTeamPresets().catch((err) => showToast(`无法读取团队预设：${err.message}`));
    const [health, presetsData, harnessesData, providersData, ollamaData, prefs] = await Promise.all([
      api("/api/health"),
      api("/api/presets"),
      api("/api/harnesses").catch(() => ({ harnesses: [], summary: {} })),
      api("/api/providers").catch(() => ({ models: {} })),
      api("/api/providers/ollama").catch(() => ({ models: [] })),
      api("/api/ui-prefs").catch(() => ({})),
    ]);
    state.workspaceRoot = prefs.last_workspace || prefs.prefs?.last_workspace || health.workspace_root || ".";
    state.harnesses = harnessesData.harnesses || [];
    state.customAgents = harnessesData.custom_agents || [];
    state.providers = providersData.models || {};
    state.ollamaModels = ollamaData.models || [];
    $("version-label").textContent = `v${health.version}`;
    $("version-label").hidden = false;
    $("db-path").textContent = health.db_path;
    $("db-path").title = health.db_path;
    if (harnessesData.summary?.installed_harnesses != null) {
      $("harnesses-label").textContent = `本机助手 (${harnessesData.summary.installed_harnesses})`;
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
