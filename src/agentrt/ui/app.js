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
    pipeline: [],
    rosterOpen: false,
    gitPath: null,
    gitCheck: null,
    isGitRepo: false,
    isolationOptOut: false,
    diffSeq: 0,
    resultText: "",
    snapshotTime: 0,
  };

  const $ = (id) => document.getElementById(id);
  const labelStatus = (s) => STATUS_LABELS[s] || s;
  const labelKind = (k) => KIND_LABELS[k] || k;
  const labelType = (t) => NODE_TYPE_LABELS[t] || t;

  async function api(path, options = {}) {
    const controller = new AbortController();
    const timer = path.startsWith("/api/system/pick-") ? null : setTimeout(() => controller.abort(), 30000);
    try {
      const res = await fetch(path, {
        headers: { "Content-Type": "application/json" },
        ...options,
        signal: controller.signal,
      });
      const data = await res.json().catch(() => ({}));
      if (controller.signal.aborted) throw new Error("请求超时");
      if (!res.ok) {
        const error = new Error(data.detail || `HTTP ${res.status}`);
        error.status = res.status;
        throw error;
      }
      return data;
    } catch (err) {
      if (controller.signal.aborted) throw new Error("请求超时");
      throw err;
    } finally {
      clearTimeout(timer);
    }
  }

  function showToast(msg, tone, duration = 4500) {
    const el = $("toast");
    const dialogs = document.querySelectorAll("dialog[open]");
    const host = dialogs[dialogs.length - 1] || document.body;
    if (el.parentElement !== host) host.append(el);
    el.textContent = msg;
    el.dataset.tone = tone || "info";
    el.classList.add("is-visible");
    clearTimeout(el._timer);
    el._timer = setTimeout(() => el.classList.remove("is-visible"), duration);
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

  async function copyText(text, button) {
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
    const use = button?.querySelector("use");
    if (use) {
      use.setAttribute("href", "#ic-check");
      button.classList.add("copied");
      clearTimeout(button.copyTimer);
      button.copyTimer = setTimeout(() => {
        use.setAttribute("href", "#ic-copy");
        button.classList.remove("copied");
      }, 1500);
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
        header.append(element("span", line.slice(3).trim() || "代码"), iconButton("copy", "复制代码", (event) => copyText(code, event.currentTarget)));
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
    const list = state.harnesses.filter((h) => h.installed)
      .map((h) => ({ id: h.id, label: PLATFORM_NAMES[h.id] || h.id }));
    list.push({ id: "llm_local", label: "Ollama" });
    list.push({ id: "llm_cloud", label: "云端" });
    list.push({ id: "agent_auto", label: "自主助手" });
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
      if (sel.selectedIndex === -1) sel.selectedIndex = 0;
    }
    updateSimpleExecutorHint();
    populateSimpleModels();
  }

  function populateSimpleModels() {
    const plat = state.selectedPlatform;
    const chosenAgent = state.dispatchMode === "single" ? $("simple-agent-select").value : "";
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

  function positionIndicator(indicator, active, prefix) {
    if (!active.offsetWidth) return;
    indicator.style.setProperty(`--${prefix}-x`, `${active.offsetLeft}px`);
    indicator.style.setProperty(`--${prefix}-w`, prefix === "tab" ? String(active.offsetWidth) : `${active.offsetWidth}px`);
    indicator.parentElement.classList.add("is-measured");
  }

  function syncIndicators() {
    positionIndicator($("view-tab-indicator"), document.querySelector('.view-tabs [aria-selected="true"]'), "tab");
    positionIndicator(document.querySelector(".seg-thumb"), document.querySelector(".dispatch-pill.active"), "seg");
  }

  function setDispatchMode(mode) {
    const changed = state.dispatchMode !== mode;
    state.dispatchMode = mode;
    const isTeam = mode === "auto_team";
    $("mode-auto-team").classList.toggle("active", isTeam);
    $("mode-auto-team").setAttribute("aria-checked", String(isTeam));
    $("mode-single").classList.toggle("active", !isTeam);
    $("mode-single").setAttribute("aria-checked", String(!isTeam));
    syncIndicators();

    $("simple-agent-select").hidden = isTeam;
    $("btn-toggle-roster").hidden = !isTeam;
    syncIsolation();
    $("simple-model-select").setAttribute("aria-label", isTeam ? "主控模型" : "执行模型");
    $("simple-approval-label").textContent = isTeam ? "拆完先确认" : "执行前确认";
    if (changed) populateSimpleModels();
    syncRoster();
    updateSimpleExecutorHint();
  }

  function syncRoster() {
    const open = state.rosterOpen && state.dispatchMode === "auto_team" && state.activeCreateTab === "simple";
    $("simple-team-roster-wrap").toggleAttribute("inert", !open);
    $("team-roster-drawer").classList.toggle("is-open", open);
    $("btn-toggle-roster").setAttribute("aria-expanded", String(open));
    $("roster-count").textContent = `团队 · ${selectedTeamWorkers().length} 人`;
  }

  function populateTeamRoster() {
    const grid = $("simple-team-roster");
    const previous = new Map([...grid.querySelectorAll("input")].map((cb) => [cb.dataset.key, cb.checked]));
    grid.replaceChildren();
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
      for (const ag of h.agents || []) {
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
      cb.dataset.key = w.key;
      cb.checked = previous.get(w.key) ?? w.checked;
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

  function syncIsolation() {
    const isolate = $("simple-isolate-worktrees");
    isolate.disabled = !state.isGitRepo || state.dispatchMode !== "auto_team";
    isolate.checked = !isolate.disabled && !state.isolationOptOut;
    syncOptionsCount();
  }

  let gitInputTimer;
  function checkWorkspaceGit(path) {
    clearTimeout(gitInputTimer);
    const badge = $("workspace-git-badge");
    state.gitPath = path;
    state.isGitRepo = false;
    syncIsolation();
    badge.textContent = "正在检测 Git…";
    const check = api(`/api/system/git-info?path=${encodeURIComponent(path)}`)
      .then((info) => {
        if (state.gitCheck !== check) return;
        state.isGitRepo = info.is_git_repo === true;
        badge.textContent = state.isGitRepo ? `Git · ${info.branch || "HEAD"}` : "普通目录";
        syncIsolation();
      })
      .catch(() => {
        if (state.gitCheck === check) badge.textContent = "Git 检测失败";
      });
    state.gitCheck = check;
    return check;
  }

  function displayWorkspace(path) {
    $("simple-workspace").value = path;
    if (state.gitPath !== path) checkWorkspaceGit(path);
    $("workspace-name").textContent = path.split(/[\\/]/).filter(Boolean).pop() || path;
    $("btn-pick-workspace").title = path;
  }

  async function rememberWorkspace(path) {
    displayWorkspace(path || state.workspaceRoot);
    if (!path || path === state.workspaceRoot) return;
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
    syncRoster();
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

  function syncOptionsCount() {
    const count = [
      $("simple-need-approval").checked,
      $("simple-isolate-worktrees").checked,
      $("simple-verify-cmd").value.trim(),
      $("simple-budget-tokens").value || $("simple-budget-steps").value,
    ].filter(Boolean).length;
    const badge = $("options-count");
    badge.hidden = !count;
    badge.textContent = String(count);
    $("btn-toggle-options").setAttribute("aria-label", count ? `选项，已配置 ${count} 项` : "选项");
  }

  function setOptionsOpen(open) {
    const drawer = $("composer-options-drawer");
    drawer.toggleAttribute("inert", !open);
    drawer.classList.toggle("is-open", open);
    $("btn-toggle-options").setAttribute("aria-expanded", String(open));
  }

  function setupWorkspaceAndTeams() {
    const drawer = $("composer-options-drawer");
    $("btn-toggle-options").addEventListener("click", () => setOptionsOpen(!drawer.classList.contains("is-open")));
    drawer.addEventListener("invalid", () => setOptionsOpen(true), true);
    drawer.addEventListener("input", syncOptionsCount);
    drawer.addEventListener("change", syncOptionsCount);
    syncOptionsCount();
    $("simple-isolate-worktrees").addEventListener("change", (event) => {
      state.isolationOptOut = !event.target.checked;
    });
    $("btn-toggle-roster").addEventListener("click", () => {
      state.rosterOpen = !state.rosterOpen;
      syncRoster();
    });
    $("simple-team-roster").addEventListener("change", syncRoster);
    const pathField = $("simple-workspace");
    pathField.addEventListener("input", () => {
      clearTimeout(gitInputTimer);
      gitInputTimer = setTimeout(() => checkWorkspaceGit(pathField.value.trim() || state.workspaceRoot), 300);
    });
    pathField.addEventListener("change", () => {
      clearTimeout(gitInputTimer);
      const path = pathField.value.trim() || state.workspaceRoot;
      if (state.gitPath !== path) checkWorkspaceGit(path);
    });
    function editPath(open) {
      $("workspace-editor").hidden = !open;
      $("btn-edit-workspace").setAttribute("aria-expanded", String(open));
      if (open) {
        pathField.focus();
        pathField.select();
      } else {
        rememberWorkspace(pathField.value.trim());
      }
    }
    $("btn-edit-workspace").addEventListener("click", () => editPath($("workspace-editor").hidden));
    $("btn-apply-workspace").addEventListener("click", () => editPath(false));
    pathField.addEventListener("keydown", (event) => {
      if (event.isComposing || event.metaKey || !["Enter", "Escape"].includes(event.key)) return;
      event.preventDefault();
      if (event.key === "Escape") pathField.value = state.workspaceRoot;
      editPath(false);
      $("btn-edit-workspace").focus();
    });
    $("btn-pick-workspace").addEventListener("click", async () => {
      try {
        const data = await api("/api/system/pick-folder", { method: "POST" });
        const path = data.path || data.folder;
        if (data.cancelled || !path) return;
        pathField.value = path;
        checkWorkspaceGit(path);
        editPath(false);
      } catch (err) {
        editPath(true);
        showToast(`请选择或手动输入目录：${err.message}`);
      }
    });
    $("new-run-form").addEventListener("keydown", (event) => {
      if (event.key === "Enter" && !event.isComposing && event.target.matches("input") && !event.metaKey) {
        event.preventDefault();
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
    const chosenAgent = state.dispatchMode === "single" ? $("simple-agent-select").value : "";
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
    ];
    const tokens = $("simple-budget-tokens").value;
    const steps = $("simple-budget-steps").value;
    if (tokens || steps) {
      lines.push("budget:");
      if (tokens) lines.push(`  max_total_tokens: ${Number(tokens)}`);
      if (steps) lines.push(`  max_steps: ${Number(steps)}`);
    }
    lines.push("nodes:", "  main_task:");
    const verify = $("simple-verify-cmd").value.trim();
    if (verify) {
      lines.push(`    verify_command: ${yamlQuote(verify)}`);
      lines.push(`    verify_max_retries: ${Number($("simple-verify-retries").value)}`);
    }

    if (state.dispatchMode === "auto_team") {
      const workers = selectedTeamWorkers();
      if (!workers.length) throw new Error("请至少勾选 1 个参与分工的 Agent");
      const maxSub = Number($("simple-max-subtasks").value || 3);
      lines.push("    type: auto_team");
      if (state.gitPath === ws && state.isGitRepo && $("simple-isolate-worktrees").checked) {
        lines.push("    isolate_worktrees: true");
      }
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
    displayWorkspace($("simple-workspace").value.trim() || state.workspaceRoot);
    const agent = $("simple-agent-select").value;
    const platform = state.selectedPlatform;
    renderPlatformPills();
    populateSimpleAgents(platform === state.selectedPlatform ? agent : null);
    populateTeamRoster();
    setDispatchMode(state.dispatchMode);
  }

  function switchCreateTab(tabName) {
    state.activeCreateTab = tabName;
    $("simple-controls").hidden = tabName !== "simple";
    if (tabName !== "simple") setOptionsOpen(false);
    $("simple-budget-tokens").disabled = $("simple-budget-steps").disabled = tabName !== "simple";
    syncRoster();
    for (const name of ["simple", "preset", "yaml"]) {
      const active = name === tabName;
      $(`tab-${name}`).classList.toggle("active", active);
      $(`tab-${name}`).setAttribute("aria-selected", String(active));
      const panel = $(`pane-${name}`);
      panel.hidden = !active;
      panel.classList.toggle("tab-enter", active);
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
      const path = "/api/runs/" + encodeURIComponent(run.id);
      try {
        await api(path, { method: "DELETE" });
      } catch (err) {
        if (err.status !== 409) throw err;
        if (!confirm("任务仍在运行，确定停止后删除记录？")) return;
        await api(path + "/cancel", { method: "POST" });
        for (let i = 0; i < 20; i++) {
          await new Promise((resolve) => setTimeout(resolve, 250));
          try {
            await api(path, { method: "DELETE" });
            break;
          } catch (retryError) {
            if (retryError.status === 404) break;
            if (retryError.status !== 409 || i === 19) throw retryError;
          }
        }
      }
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
        actions.append(iconButton("copy", "复制任务 ID", (event) => copyText(run.id, event.currentTarget)),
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

  // Share expanded nodes, edges and execution order between the DAG and the rail.
  function executionGraph(summary) {
    const { run, attempts, approvals } = summary;
    const wf = run.workflow_snapshot || {};
    const original = wf.nodes || {};
    const nodes = Object.create(null);
    const displayLabels = Object.create(null);
    const latest = new Map();
    const plans = new Map();
    for (const att of attempts) {
      latest.set(att.node_id, att);
      if (att.status === "succeeded" && Array.isArray(att.output?.subtasks)) {
        plans.set(att.node_id, att.output.subtasks);
      }
    }
    const entry = (id) => original[id]?.type === "auto_team" ? `${id}::plan` : id;
    const exit = (id) => original[id]?.type === "auto_team" ? `${id}::synthesize` : id;
    const branches = new Set();
    const edges = [];
    function add(id, spec, label) {
      nodes[id] = spec;
      displayLabels[id] = label || id;
    }
    function connect(from, to) {
      edges.push({ from, to });
    }
    for (const [id, spec] of Object.entries(original)) {
      if (spec.type === "auto_team") {
        const plan = entry(id);
        const synth = exit(id);
        const subtasks = plans.get(plan) || [];
        const controller = { type: spec.type, harness: spec.planner_harness, model: spec.planner_model, parent: id };
        add(plan, controller, "主控拆解任务");
        if (!subtasks.length) connect(plan, synth);
        for (const task of subtasks) {
          const worker = `${id}::worker::${task.id}`;
          add(worker, { ...task, type: task.harness ? "harness" : "llm", parent: id }, task.title || task.id);
          branches.add(worker);
          connect(plan, worker);
          connect(worker, synth);
        }
        add(synth, controller, "汇总最终结果");
      } else {
        add(id, spec, spec.title || id);
      }
      const parallel = spec.type === "parallel" && Array.isArray(spec.branches) ? spec.branches : [];
      for (const branch of parallel) {
        branches.add(entry(branch));
        connect(id, entry(branch));
      }
      for (const edge of spec.edges || []) {
        if (parallel.length) {
          for (const branch of parallel) connect(exit(branch), entry(edge.to));
        } else {
          connect(exit(id), entry(edge.to));
        }
      }
    }

    const nodeIds = Object.keys(nodes);
    const outgoing = new Map(nodeIds.map((id) => [id, new Set()]));
    const incoming = new Map(nodeIds.map((id) => [id, 0]));
    for (const { from, to } of edges) {
      if (!nodes[from] || !nodes[to] || outgoing.get(from).has(to)) continue;
      outgoing.get(from).add(to);
      incoming.set(to, incoming.get(to) + 1);
    }
    const levels = new Map();
    const queue = nodeIds.filter((id) => !incoming.get(id));
    for (const id of queue) {
      const depth = levels.get(id) || 0;
      levels.set(id, depth);
      for (const next of outgoing.get(id)) {
        levels.set(next, Math.max(depth + 1, levels.get(next) || 0));
        incoming.set(next, incoming.get(next) - 1);
        if (!incoming.get(next)) queue.push(next);
      }
    }
    const columns = new Map();
    const statusMap = Object.create(null);
    const pending = approvals.find((a) => a.status === "pending")?.node_id;
    const current = run.current_node_id;
    for (const id of nodeIds) {
      const depth = levels.get(id) ?? levels.size;
      if (!columns.has(depth)) columns.set(depth, []);
      columns.get(depth).push(id);
      const att = latest.get(id);
      let status = att?.kind === "compensate" && att.status === "succeeded" ? "rolled_back" : att?.status;
      if (run.status === "waiting_approval" && (pending === id || entry(pending) === id)) {
        status = "waiting_approval";
      } else if (run.status === "running" && (id === current || id === entry(current)) && (!status || status === "pending")) {
        status = "running";
      }
      statusMap[id] = status || "pending";
    }
    return { nodes, nodeIds, displayLabels, edges, columns, statusMap, branches, latest };
  }

  function updateStepTimes() {
    const now = Date.now();
    for (const step of state.pipeline) {
      const ms = step.elapsed + (step.active ? now - state.snapshotTime : 0);
      step.time.textContent = Number.isFinite(ms) ? formatDuration(Math.max(0, ms)) : "—";
    }
  }

  function renderPipelineRail(summary) {
    const graph = executionGraph(summary);
    state.graph = graph;
    const { nodes, columns, displayLabels, statusMap, branches, latest } = graph;
    const tree = $("pipeline-tree");
    const prior = new Map(state.pipeline.map((step) => [step.id, step]));
    state.pipeline = [];
    const sorted = [...columns.keys()].sort((a, b) => a - b);
    for (const depth of sorted) {
      for (const id of columns.get(depth)) {
        const spec = nodes[id];
        const att = latest.get(id);
        const status = statusMap[id];
        const executor = spec.agent || att?.model_tier?.replace(/^harness:/, "") || spec.harness || spec.tier || labelType(spec.type);
        const model = att?.model_name || spec.model;
        const agent = [...new Set([executor, model].filter(Boolean))].join(" / ");
        const prev = prior.get(id);
        const active = ticking.has(summary.run.status) && ticking.has(status);
        const started = Date.parse(att?.started_at);
        const fallbackStart = prev?.active ? prev.start : state.snapshotTime - (att?.duration_ms || 0);
        const start = Number.isFinite(started) ? started : fallbackStart;
        const elapsed = active ? state.snapshotTime - start
          : att?.duration_ms ?? (Date.parse(att?.finished_at) - started);
        const key = JSON.stringify([displayLabels[id], status, agent, branches.has(id)]);
        let step = prev;
        if (!step || step.key !== key) {
          const row = element("li", null, branches.has(id) ? "pipeline-step branch" : "pipeline-step");
          const button = actionButton(null, () => inspectNode(id), "step-select");
          button.dataset.nodeId = id;
          button.title = [displayLabels[id], labelStatus(status), agent].filter(Boolean).join(" · ");
          button.setAttribute("aria-label", button.title);
          const time = element("span", "—", "step-time");
          button.append(element("span", null, `status-dot ${status}`), element("span", displayLabels[id], "step-label"), time,
            element("span", agent, "step-agent"));
          row.append(button);
          step = { id, key, row, button, time };
        }
        Object.assign(step, { active, elapsed, start });
        state.pipeline.push(step);
      }
    }
    $("pipeline-title").textContent = `执行拓扑 · ${state.pipeline.length} 步`;
    if (tree.childElementCount !== state.pipeline.length || state.pipeline.some((step, i) => step.row !== tree.children[i])) {
      const focused = tree.contains(document.activeElement) ? document.activeElement.dataset.nodeId : null;
      tree.replaceChildren(...state.pipeline.map((step) => step.row));
      state.pipeline.find((step) => step.id === focused)?.button.focus({ preventScroll: true });
    }
    markInspectedStep();
    updateStepTimes();
  }

  function markInspectedStep() {
    for (const { id, button } of state.pipeline) {
      button.setAttribute("aria-current", id === state.inspectedNodeId && !$("inspector-panel").hidden ? "step" : "false");
    }
  }

  function renderDag(summary) {
    const stage = $("dag-stage");
    const { nodes, nodeIds, displayLabels, edges, columns, statusMap } = state.graph;
    if (!nodeIds.length) {
      stage.replaceChildren(element("div", "暂无流程图节点", "panel-hint"));
      return;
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

    const graphKey = JSON.stringify([summary.run.id, nodeIds, edges, displayLabels, statusMap]);
    if (state.graphKey === graphKey) return;
    state.graphKey = graphKey;
    const focusedNode = stage.contains(document.activeElement) ? document.activeElement.dataset.nodeId : null;
    const dotColors = {
      succeeded: "var(--ok)",
      running: "var(--primary)",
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
        const active = statusMap[e.to] === "running";
        return `<path class="dag-edge${active ? " is-active" : ""}" d="M ${x1} ${y1} C ${mx} ${y1}, ${mx} ${y2}, ${x2} ${y2}" fill="none" stroke="var(--text-muted)" stroke-opacity=".65" stroke-width="1.25" marker-end="url(#dag-arrow)"/>`;
      })
      .join("");

    const nodeSvg = nodeIds
      .map((id) => {
        const p = pos.get(id);
        const st = statusMap[id] || "pending";
        const color = Object.hasOwn(dotColors, st) ? dotColors[st] : "var(--text-muted)";
        const title = String(displayLabels[id] || id);
        const shortTitle = title.length > 19 ? title.slice(0, 18) + "…" : title;
        const typeLabel = labelType(nodes[id].type || "node");
        return `
          <g class="dag-node${st === "running" ? " is-running" : ""}" role="button" tabindex="0" data-node-id="${escapeHtml(id)}" transform="translate(${p.x},${p.y})">
            <title>${escapeHtml(title)} / ${escapeHtml(labelStatus(st))}</title>
            <rect width="${boxW}" height="${boxH}" rx="8" fill="var(--bg-elevated)" stroke="var(--border-strong)"/>
            ${st === "running" ? '<circle class="dag-halo" cx="14" cy="21" r="7" fill="var(--primary)"/>' : ""}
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

  function forkTarget(nodeId) {
    const nodes = state.selectedSummary?.run.workflow_snapshot?.nodes;
    return nodes?.[nodeId] ? nodeId : state.graph?.nodes[nodeId]?.parent;
  }

  function inspectNode(nodeId, reveal = true) {
    const summary = state.selectedSummary;
    if (!summary) return;
    if (reveal) {
      if (compactInspector.matches) setInspector(false);
      if (state.activeView !== "dag") setView("dag", true);
      state.manualView = true;
    }
    state.inspectedNodeId = nodeId;
    const nodeAttempts = summary.attempts.filter(
      (a) => a.node_id === nodeId || a.node_id.startsWith(`${nodeId}::turn_`)
    );
    const nodeSpec = state.graph.nodes[nodeId] || {};
    const latest = nodeAttempts[nodeAttempts.length - 1];
    $("inspector-title").textContent = state.graph.displayLabels[nodeId] || nodeId;
    renderMarkdown($("inspector-readable"), summarizeOutput(latest));
    $("inspector-body").textContent = JSON.stringify({ spec: nodeSpec, attempts: nodeAttempts }, null, 2);
    const target = forkTarget(nodeId);
    $("btn-fork-node").hidden = !target;
    $("btn-fork-node").title = target === nodeId ? "从本步骤重跑" : `从所属团队节点 ${target} 重新规划和执行`;
    $("inspector-panel").hidden = false;
    markInspectedStep();
    if (reveal) {
      $("inspector-panel").focus({ preventScroll: true });
      $("inspector-panel").scrollIntoView({ block: "start" });
    }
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

  const views = ["result", "diffs", "dag", "timeline"];
  const terminal = new Set(["succeeded", "failed", "cancelled", "rolled_back", "interrupted"]);
  const ticking = new Set(["running", "rolling_back"]);

  function setView(view, manual = false) {
    if (view !== "dag" && state.inspectedNodeId) {
      state.inspectedNodeId = null;
      $("inspector-panel").hidden = true;
      markInspectedStep();
    }
    state.activeView = view;
    if (manual) state.manualView = true;
    for (const name of views) {
      const tab = $(`vtab-${name}`);
      tab.setAttribute("aria-selected", String(name === view));
      tab.tabIndex = name === view ? 0 : -1;
      const panel = $(`vpane-${name}`);
      panel.hidden = name !== view;
      panel.classList.toggle("tab-enter", name === view);
    }
    syncIndicators();
    const summary = state.selectedSummary;
    if (!summary) return;
    const showFailure = view === "result" && terminal.has(summary.run.status);
    $("detail-error").hidden = !summary.run.error || showFailure;
    $("guide-banner").hidden = !$("guide-banner").textContent || (showFailure && summary.run.status === "rolled_back");
    if (view === "result") renderResult(summary);
    if (view === "diffs" && manual) loadRunDiffs();
    if (view === "timeline") renderAttempts(summary);
    if (view === "dag") {
      renderDag(summary);
      if (state.inspectedNodeId && !$("inspector-panel").hidden) inspectNode(state.inspectedNodeId, false);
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

  function updateDiffCount(count) {
    const badge = $("diff-count-badge");
    badge.textContent = String(count);
    badge.hidden = !count;
  }

  async function loadRunDiffs() {
    const id = state.selectedRunId;
    if (!id) return;
    const seq = state.selectSeq;
    const request = ++state.diffSeq;
    const current = () => seq === state.selectSeq && request === state.diffSeq;
    const container = $("diffs-container");
    if (!container.childElementCount) container.textContent = "正在读取改动…";
    container.setAttribute("aria-busy", "true");
    try {
      const data = await api(`/api/runs/${encodeURIComponent(id)}/diffs`);
      if (current() && data.run_id === id) renderDiffs(data.diffs || []);
    } catch (err) {
      if (!current()) return;
      updateDiffCount(0);
      container.replaceChildren(element("p", `读取改动失败：${err.message}`, "alert-banner"));
    } finally {
      if (current()) container.removeAttribute("aria-busy");
    }
  }

  async function changeWorktree(workerId, action, controls) {
    const id = state.selectedRunId;
    const seq = state.selectSeq;
    if (action === "discard" && !window.confirm(`确定丢弃 ${workerId} 的改动？此操作无法撤销。`)) return;
    const buttons = controls.querySelectorAll("button");
    for (const button of buttons) button.disabled = true;
    try {
      await api(`/api/runs/${encodeURIComponent(id)}/diffs/${encodeURIComponent(workerId)}/${action}`, { method: "POST" });
      if (seq !== state.selectSeq) return;
      showToast(action === "apply" ? "改动已合并" : "改动已丢弃", "check");
      await loadRunDiffs();
    } catch (err) {
      if (seq !== state.selectSeq) return;
      const conflict = action === "apply" && err.status === 409;
      showToast(`${conflict ? "合并冲突，请先解决冲突" : "操作失败"}：${err.message}`, "alert", 7500);
    } finally {
      for (const button of buttons) button.disabled = false;
    }
  }

  function appendDiffStats(parent, added, deleted) {
    parent.append(element("span", `+${added || 0}`, "diff-added"), element("span", `-${deleted || 0}`, "diff-deleted"));
  }

  function renderDiffs(diffs) {
    const container = $("diffs-container");
    container.replaceChildren();
    updateDiffCount(diffs.reduce((total, worker) => total + (worker.files?.length || 0), 0));
    if (!diffs.length) container.append(element("p", "暂无文件改动", "field-hint"));
    for (const worker of diffs) {
      const card = element("section", null, "diff-worker-card");
      const header = element("header");
      const merged = ["merged", "applied"].includes(worker.status);
      const discarded = worker.status === "discarded";
      const status = !worker.is_worktree ? "工作目录" : merged ? "已合并" : discarded ? "已丢弃" : "待合并";
      header.append(element("strong", worker.worker_id), element("span", status, merged ? "badge succeeded" : "badge"));
      appendDiffStats(header, worker.total_additions, worker.total_deletions);
      if (worker.is_worktree && !merged && !discarded && !worker.error) {
        const controls = element("div", null, "diff-actions");
        const apply = element("button", "采纳并合并", "btn btn-primary btn-sm");
        const discard = element("button", "丢弃改动", "btn btn-danger btn-sm");
        apply.prepend(iconSvg("git-merge"));
        apply.addEventListener("click", () => changeWorktree(worker.worker_id, "apply", controls));
        discard.addEventListener("click", () => changeWorktree(worker.worker_id, "discard", controls));
        controls.append(apply, discard);
        header.append(controls);
      }
      card.append(header);
      if (worker.error) card.append(element("p", worker.error, "alert-banner"));
      if (!worker.files?.length && !worker.error) card.append(element("p", "暂无文件改动", "field-hint"));
      for (const file of worker.files || []) {
        const details = element("details");
        const title = element("summary", file.path);
        title.append(element("span", file.status, "field-hint"));
        appendDiffStats(title, file.additions, file.deletions);
        details.append(title);
        details.addEventListener("toggle", () => {
          const code = element("pre", null, "diff-code");
          for (const line of (file.diff || "无可预览的文本差异").split(/\r?\n/)) {
            const kind = line.startsWith("@@") ? "hunk" : line.startsWith("+") ? "add" : line.startsWith("-") ? "del" : "";
            code.append(element("span", line, `diff-line ${kind}`));
          }
          details.append(code);
        }, { once: true });
        card.append(details);
      }
      if (worker.truncated) card.append(element("p", "改动内容过长，仅显示部分差异。", "field-hint"));
      container.append(card);
    }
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
    const active = state.pipeline.filter((step) => step.active).map((step) => step.id);
    $("live-step").textContent = active.join(" · ") || summary.run.current_node_id || labelStatus(summary.run.status);
    $("live-step").title = $("live-step").textContent;
    $("btn-copy-log").disabled = !text;
    const visibleText = text || (ticking.has(summary.run.status) ? "等待输出…" : "暂无实时日志输出");
    if (pre.textContent !== visibleText) {
      pre.textContent = visibleText;
      if (follow) pre.scrollTop = pre.scrollHeight;
    }
  }

  function renderDetail(summary, refreshed = false) {
    const previous = state.selectedSummary?.run.status;
    state.selectedSummary = summary;
    syncRails();
    state.snapshotTime = Date.now();
    $("home-composer").hidden = true;
    $("run-detail").hidden = false;
    const { run, metrics = {}, approvals } = summary;
    const dot = element("span", null, "status-dot");
    dot.setAttribute("aria-hidden", "true");
    $("detail-status").replaceChildren(dot, labelStatus(run.status));
    $("detail-status").className = `badge ${run.status}`;
    $("btn-copy-run-id").title = run.id;
    const parentId = run.context?._parent_run_id;
    $("parent-run-link").hidden = !parentId;
    $("parent-run-link").querySelector("span").textContent = parentId ? `续接自 ${parentId}` : "";
    $("followup-bar").hidden = !["succeeded", "failed", "cancelled", "rolled_back"].includes(run.status);
    if ((terminal.has(run.status) && (refreshed || previous !== run.status)) ||
        (refreshed && state.activeView === "diffs")) loadRunDiffs();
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
    renderPipelineRail(summary);
    renderLogs(summary);
    const defaultView = terminal.has(run.status) ? "result" : "dag";
    setView(!state.manualView && previous !== run.status ? defaultView : state.activeView || defaultView);
  }

  function closeEventStream() {
    clearTimeout(state.reconnectTimer);
    state.reconnectTimer = null;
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
    es.addEventListener("deleted", () => {
      if (!current()) return;
      selectRun(null);
      refreshRunListOnly().catch((err) => showToast(err.message));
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
    if (compactSidebar.matches) setSidebar(false);
    if (compactInspector.matches && state.selectedRunId !== runId) setInspector(false);
    closeEventStream();
    if (state.selectedRunId !== runId) {
      state.selectedRunId = runId;
      state.selectedSummary = null;
      state.inspectedNodeId = null;
      state.graphKey = null;
      state.activeView = null;
      state.manualView = false;
      state.pipeline = [];
      state.graph = null;
      $("pipeline-tree").replaceChildren();
      state.resultText = "";
      $("inspector-panel").hidden = true;
      $("run-detail").hidden = true;
      $("home-composer").hidden = Boolean(runId);
      $("result-workers").replaceChildren();
      $("result-raw").open = false;
      $("diffs-container").replaceChildren();
      $("diffs-container").removeAttribute("aria-busy");
      updateDiffCount(0);
      $("followup-input").value = "";
      $("followup-mode").selectedIndex = 0;
      syncRails();
      $("live-log-body").textContent = "";
      $("workspace").scrollTop = 0;
      renderRunList();
    }
    if (!runId) return;
    try {
      const summary = await api(`/api/runs/${encodeURIComponent(runId)}`);
      if (seq !== state.selectSeq || summary.run.id !== runId) return;
      renderDetail(summary, true);
      subscribeRunStream(runId, seq);
    } catch (err) {
      if (seq !== state.selectSeq) return;
      if (!state.selectedSummary || err.status === 404) selectRun(null);
      showToast(`读取任务失败：${err.message}`);
    }
  }

  async function sendFollowup() {
    const run = state.selectedSummary?.run;
    const input = $("followup-input");
    const prompt = input.value.trim();
    const button = $("btn-send-followup");
    if (!run || button.disabled || $("followup-bar").hidden) return;
    if (!prompt) {
      input.focus();
      return showToast("请先输入追问内容");
    }
    const seq = state.selectSeq;
    const mode = $("followup-mode").value;
    button.disabled = true;
    input.readOnly = true;
    try {
      const resp = await api(`/api/runs/${encodeURIComponent(run.id)}/followup`, {
        method: "POST", body: JSON.stringify({ prompt, mode }),
      });
      if (seq === state.selectSeq) {
        input.value = "";
        await selectRun(resp.run_id);
      }
      refreshRunListOnly().catch((err) => showToast(err.message));
    } catch (err) {
      if (seq === state.selectSeq) showToast(`续接失败：${err.message}`, "alert");
    } finally {
      button.disabled = false;
      input.readOnly = false;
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

  function addPlanSubtask(task) {
    const list = $("plan-edit-list");
    if (!task) {
      const used = new Set([...list.children].map((row) => row.dataset.id));
      let n = 1;
      while (used.has(`task_${n}`)) n++;
      task = { id: `task_${n}` };
    }
    const row = element("div", null, "field plan-edit-row");
    row.dataset.id = task.id;
    const title = element("input");
    const worker = element("select");
    const model = element("input");
    const prompt = element("textarea");
    const remove = element("button", "×", "btn-ghost");
    for (const [field, label] of [[title, "子任务标题"], [worker, "执行者"], [model, "模型（可选）"], [prompt, "执行指令"]]) {
      field.setAttribute("aria-label", label);
      if (field !== worker) field.placeholder = label;
    }
    title.value = task.title || "";
    prompt.value = task.prompt || "";
    title.required = prompt.required = true;
    prompt.rows = 2;
    model.value = task.model || "";
    remove.type = "button";
    remove.setAttribute("aria-label", "移除子任务");
    remove.addEventListener("click", () => row.remove());

    const workers = [];
    function addWorker(harness, agent, label) {
      const index = workers.length;
      workers.push({ harness, agent });
      worker.add(new Option(label, String(index)));
      if (task.harness === harness && (task.agent || "") === agent) worker.selectedIndex = index;
    }
    if (!task.harness && task.prompt != null) addWorker(undefined, task.agent || "", task.agent || task.tier || "默认助手");
    for (const h of state.harnesses) {
      if (h.installed === false && h.id !== task.harness) continue;
      const name = PLATFORM_NAMES[h.id] || h.id;
      addWorker(h.id, "", name);
      for (const agent of h.agents || []) addWorker(h.id, agent.name, `${name} / ${agent.name}`);
    }
    for (const [id, name] of [["llm_local", "本地模型"], ["llm_cloud", "云端模型"]]) {
      if (!workers.some((w) => w.harness === id)) addWorker(id, "", name);
    }
    if (task.harness && !workers.some((w) => w.harness === task.harness && w.agent === (task.agent || ""))) {
      addWorker(task.harness, task.agent || "", [task.harness, task.agent].filter(Boolean).join(" / "));
    }
    const models = element("datalist");
    models.id = `plan-models-${task.id}`;
    model.setAttribute("list", models.id);
    function updateModels() {
      const selected = workers[worker.selectedIndex];
      const h = state.harnesses.find((item) => item.id === selected.harness);
      const agent = h?.agents?.find((item) => item.name === selected.agent);
      const values = new Set([agent?.model, h?.default_model, ...(h?.available_models || [])]);
      for (const option of h?.model_options || []) values.add(option.id);
      if (selected.harness === "llm_local") for (const id of state.ollamaModels) values.add(id);
      models.replaceChildren();
      for (const value of values) if (value) models.append(new Option(value, value));
    }
    worker.addEventListener("change", () => {
      model.value = "";
      updateModels();
    });
    updateModels();
    row.readTask = () => {
      const selected = workers[worker.selectedIndex];
      const edited = { ...task, title: title.value.trim(), prompt: prompt.value.trim() };
      if (selected.harness) edited.harness = selected.harness;
      if (selected.harness !== task.harness) delete edited.tier;
      edited.agent = selected.agent || undefined;
      edited.model = model.value.trim() || undefined;
      return edited;
    };
    row.append(title, worker, model, remove, prompt, models);
    list.append(row);
    return title;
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
    const seq = state.selectSeq;
    try {
      const resp = await api("/api/runs", {
        method: "POST",
        body: JSON.stringify({ workflow_yaml: found.yaml }),
      });
      showToast(`已启动演示：${found.title}`);
      if (seq === state.selectSeq) await selectRun(resp.run_id);
      await refreshRunListOnly();
    } catch (err) {
      showToast(`启动失败：${err.message}`);
    }
  }

  function setupDialogs() {
    installDialogClosedByFallback();


    $("tab-simple").addEventListener("click", () => switchCreateTab("simple"));
    $("tab-preset").addEventListener("click", () => switchCreateTab("preset"));
    $("tab-yaml").addEventListener("click", () => {
      // If user already typed in simple mode, preview generated YAML automatically
      if (state.activeCreateTab === "simple" && $("simple-prompt").value.trim()) {
        try {
          $("workflow-yaml").value = buildSimpleWorkflowYaml();
        } catch {
          // keep existing YAML
        }
      }
      switchCreateTab("yaml");
    });

    const openNewRun = () => {
      selectRun(null);
      switchCreateTab("simple");
      $("simple-prompt").focus();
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
        } else {
          state.providers = (await api("/api/providers")).models || {};
          populateSimpleModels();
          showToast("已刷新模型设置");
        }
      } catch (err) {
        showToast(`刷新模型失败：${err.message}`);
      }
    });
    $("btn-new-run").addEventListener("click", openNewRun);
    $("btn-empty-new").addEventListener("click", () => {
      $("simple-prompt").value = "审查当前目录代码并列改进清单";
      openNewRun();
    });
    $("btn-empty-hitl").addEventListener("click", () => startPresetDirectly("hitl_gate"));
    $("preset-select").addEventListener("change", (e) => applyPreset(e.target.value));

    $("new-run-form").addEventListener("submit", async (event) => {
      event.preventDefault();
      const submit = $("btn-start-task");
      if (submit.disabled || $("home-composer").hidden || event.submitter !== submit) return;
      const seq = state.selectSeq;
      submit.disabled = true;
      try {
        let yamlText = "";
        let ctx = {};
        let customId = null;
        if (state.activeCreateTab === "simple") {
          const path = $("simple-workspace").value.trim() || state.workspaceRoot;
          if (state.dispatchMode === "auto_team") {
            clearTimeout(gitInputTimer);
            const check = state.gitPath === path ? state.gitCheck : checkWorkspaceGit(path);
            await check;
            if (seq !== state.selectSeq || state.activeCreateTab !== "simple") return;
            if (check !== state.gitCheck || path !== ($("simple-workspace").value.trim() || state.workspaceRoot)) {
              throw new Error("工作目录已变更，请重新执行");
            }
          }
          yamlText = buildSimpleWorkflowYaml();
          rememberWorkspace(path);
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
        if (seq === state.selectSeq) {
          $("custom-run-id").value = "";
          if (state.activeCreateTab === "simple") $("simple-prompt").value = "";
          showToast(`任务已启动：${resp.run_id}`);
          await selectRun(resp.run_id);
        }
        refreshRunListOnly().catch((err) => showToast(err.message));
      } catch (err) {
        showToast(`启动失败：${err.message}`);
      } finally {
        submit.disabled = false;
      }
    });

    // HITL Approval modal
    const approvalDialog = $("approval-dialog");
    const approve = approvalDialog.querySelector('button[value="approve"]');
    let plan = null;
    let editedPlan = null;
    $("btn-add-plan-subtask").addEventListener("click", () => addPlanSubtask().focus());
    approvalDialog.querySelector("form").addEventListener("submit", (event) => {
      if (event.submitter !== approve || !plan) return;
      const subtasks = [...$("plan-edit-list").children].map((row) => row.readTask());
      if (!subtasks.length || subtasks.some((task) => !task.title || !task.prompt)) {
        event.preventDefault();
        return showToast("请至少保留一个子任务，并填写标题和执行指令");
      }
      editedPlan = { ...plan, strategy: $("plan-edit-strategy").value.trim(), subtasks };
    });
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
        element("span", `目录：${workflow.sandbox?.workspace_root || run.workspace_root || "未指定"}`, "badge"),
        element("span", `执行者：${executor}`, "badge"),
        element("span", `${scope}，外部 CLI 改动需自行核对`, "badge")
      );
      approvalDialog.dataset.run = run.id;
      approvalDialog.dataset.node = pending.node_id;
      $("approval-node").textContent = pending.node_id;
      $("approval-summary").textContent = pending.action_summary;
      plan = pending.node_id.endsWith("::plan") ? [...state.selectedSummary.attempts].reverse().find((attempt) =>
        attempt.node_id === pending.node_id && attempt.status === "succeeded" && Array.isArray(attempt.output?.subtasks)
      )?.output : null;
      editedPlan = null;
      $("approval-plan-editor").hidden = !plan;
      $("approval-summary").hidden = Boolean(plan);
      approvalDialog.classList.toggle("is-plan-edit", Boolean(plan));
      approve.textContent = plan ? "按此方案继续执行" : "同意并继续执行";
      $("plan-edit-list").replaceChildren();
      if (plan) {
        $("plan-edit-strategy").value = plan.strategy || "";
        for (const task of plan.subtasks) addPlanSubtask(task);
      }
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
        ...(choice === "approve" && editedPlan ? { edited_plan: editedPlan } : {}),
        resume: true,
      });
    });

    // Fork modal
    const forkDialog = $("fork-dialog");
    $("btn-fork-node").addEventListener("click", () => {
      const nodeId = forkTarget(state.inspectedNodeId);
      const summary = state.selectedSummary;
      if (!nodeId || !summary) return;
      const spec = summary.run.workflow_snapshot?.nodes?.[nodeId] || {};
      $("fork-source-run").textContent = summary.run.id;
      $("fork-node-id").textContent = nodeId;
      const hasPrompt = ["llm", "agent", "harness", "auto_team"].includes(spec.type);
      $("fork-scope").textContent = nodeId === state.inspectedNodeId
        ? "这一步之前已经完成的结果会自动复用。"
        : "此步骤由团队动态生成。重跑会从所属团队的规划开始，重新执行整个团队任务。";
      const hasArgs = spec.type === "tool";
      $("fork-model-wrap").hidden = !hasPrompt;
      $("fork-prompt-wrap").hidden = !hasPrompt;
      $("fork-args-wrap").hidden = !hasArgs;
      if (hasPrompt) {
        populateForkModelDatalist();
        $("fork-model").value = (spec.type === "auto_team" ? spec.planner_model : spec.model) || "";
      }
      $("fork-prompt").value = hasPrompt ? (spec.prompt || "") : "";
      $("fork-args").value = hasArgs ? JSON.stringify(spec.args || {}, null, 2) : "";
      forkDialog.showModal();
    });

    forkDialog.addEventListener("close", async () => {
      const choice = forkDialog.returnValue;
      forkDialog.returnValue = "";
      if (choice !== "fork") return;
      const nodeId = forkTarget(state.inspectedNodeId);
      const sourceRunId = state.selectedRunId;
      if (!nodeId || !sourceRunId) return;
      try {
        const override = {};
        if (!$("fork-model-wrap").hidden && $("fork-model").value.trim()) {
          const team = state.selectedSummary.run.workflow_snapshot.nodes[nodeId].type === "auto_team";
          override[team ? "planner_model" : "model"] = $("fork-model").value.trim();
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
    $("btn-simple-add-agent").addEventListener("click", openAddAgentModal);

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
      renderPlatformPills();
      setDispatchMode("single");
      populateSimpleAgents(agentValue);
      openNewRun();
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
    const seq = state.selectSeq;
    try {
      showToast("正在模拟任务中途崩溃，请稍候 1 秒…");
      const resp = await api("/api/demo/sigkill", { method: "POST" });
      showToast("模拟崩溃完成！现在点右上角「继续跑」，看看前面步骤是否被跳过。");
      if (seq === state.selectSeq) await selectRun(resp.run_id);
      await refreshRunListOnly();
    } catch (err) {
      showToast(`演示失败：${err.message}`);
    }
  }

  const compactSidebar = matchMedia("(max-width: 719px)");
  const compactInspector = matchMedia("(max-width: 1079px)");
  const shell = document.querySelector(".app-shell");
  let inspectorOpen = !compactInspector.matches;

  function syncRails() {
    const show = Boolean(state.selectedSummary && inspectorOpen);
    const opening = show && $("inspector-rail").hidden;
    $("inspector-rail").hidden = !show;
    shell.classList.toggle("with-inspector", show);
    $("btn-toggle-inspector").setAttribute("aria-expanded", String(show));
    const sidebarOverlay = compactSidebar.matches && !shell.classList.contains("sidebar-collapsed");
    $("rail-backdrop").hidden = !sidebarOverlay && !(compactInspector.matches && show);
    if (opening) {
      const log = $("live-log-body");
      log.scrollTop = log.scrollHeight;
    }
  }

  function setSidebar(open) {
    shell.classList.toggle("sidebar-collapsed", !open);
    $("btn-toggle-sidebar").setAttribute("aria-expanded", String(open));
    if (!open) $("more-tools-menu").hidePopover?.();
    if (open && compactSidebar.matches) inspectorOpen = false;
    syncRails();
  }

  function toggleSidebar() {
    setSidebar(shell.classList.contains("sidebar-collapsed"));
  }

  function setInspector(open) {
    inspectorOpen = open;
    if (open && compactSidebar.matches) setSidebar(false);
    syncRails();
  }

  function closeOverlay() {
    if (compactSidebar.matches) setSidebar(false);
    if (compactInspector.matches) setInspector(false);
  }

  function setupWorkbench() {
    setSidebar(!compactSidebar.matches);
    compactSidebar.addEventListener("change", () => setSidebar(!compactSidebar.matches));
    compactInspector.addEventListener("change", () => setInspector(!compactInspector.matches));
    $("btn-toggle-sidebar").addEventListener("click", toggleSidebar);
    $("btn-toggle-inspector").addEventListener("click", () => setInspector(!inspectorOpen));
    $("btn-close-rail").addEventListener("click", () => {
      setInspector(false);
      $("btn-toggle-inspector").focus();
    });
    $("rail-backdrop").addEventListener("click", closeOverlay);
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
    $("btn-refresh-diffs").addEventListener("click", loadRunDiffs);
    $("parent-run-link").addEventListener("click", () => {
      const parentId = state.selectedSummary?.run.context?._parent_run_id;
      if (parentId) selectRun(parentId);
    });
    $("btn-send-followup").addEventListener("click", sendFollowup);
    $("btn-copy-run-id").addEventListener("click", (event) => copyText(state.selectedRunId, event.currentTarget));
    $("btn-copy-result").addEventListener("click", (event) => copyText(state.resultText, event.currentTarget));
    $("btn-copy-log").addEventListener("click", (event) => {
      event.preventDefault();
      copyText($("live-log-body").textContent, event.currentTarget);
    });
    $("btn-stop").addEventListener("click", () => runAction("cancel", "已请求停止任务"));
    $("btn-retry-workers").addEventListener("click", () => runAction("retry-workers", "已请求重试失败子任务"));
    $("btn-resume").addEventListener("click", () => runAction("resume", "已请求从断点继续执行"));
    $("btn-refresh").addEventListener("click", () => refreshRuns().catch((err) => showToast(err.message)));
    $("btn-close-inspector").addEventListener("click", () => {
      state.inspectedNodeId = null;
      $("inspector-panel").hidden = true;
      markInspectedStep();
    });
    $("btn-sigkill-demo").addEventListener("click", () => {
      $("more-tools-menu").hidePopover?.();
      triggerSigkillDemo();
    });
    $("btn-empty-sigkill").addEventListener("click", triggerSigkillDemo);
    document.addEventListener("keydown", (event) => {
      if (event.key === "Escape" && !event.isComposing && !document.querySelector("dialog[open]") && !$("rail-backdrop").hidden) {
        closeOverlay();
        return;
      }
      if (!event.metaKey || event.altKey || event.ctrlKey || event.isComposing) return;
      const key = event.key.toLowerCase();
      const dialogs = document.querySelectorAll("dialog[open]");
      const dialog = dialogs[dialogs.length - 1];
      if (dialog && key === "enter") {
        event.preventDefault();
        if (!event.repeat) dialog.querySelector("form").requestSubmit(dialog.querySelector("button[type=submit].btn-primary"));
      } else if (!dialog && key === "enter" && event.target === $("followup-input")) {
        event.preventDefault();
        if (!event.repeat) $("btn-send-followup").click();
      } else if (!dialog && key === "enter" && !$("home-composer").hidden) {
        event.preventDefault();
        if (!event.repeat) $("btn-start-task").click();
      } else if (!dialog && ["n", "k", "i", "\\"].includes(key)) {
        event.preventDefault();
        if (event.repeat) return;
        if (key === "n") $("btn-new-run").click();
        if (key === "i" && state.selectedSummary) setInspector(!inspectorOpen);
        if (key === "\\") toggleSidebar();
        if (key === "k") {
          if ($("btn-toggle-sidebar").getAttribute("aria-expanded") === "false") toggleSidebar();
          $("run-search").focus();
          $("run-search").select();
        }
      }
    });
    setInterval(() => {
      if (ticking.has(state.selectedSummary?.run.status)) {
        updateElapsed();
        updateStepTimes();
      }
    }, 1000);
  }

  async function boot() {
    setupDialogs();
    setupWorkspaceAndTeams();
    setupWorkbench();
    const indicatorObserver = new ResizeObserver(syncIndicators);
    for (const el of document.querySelectorAll('.view-tabs, .view-tabs [role="tab"], .dispatch-mode-bar, .dispatch-pill')) {
      indicatorObserver.observe(el);
    }
    window.addEventListener("resize", syncIndicators);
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
    $("btn-start-task").disabled = false;
    $("btn-empty-hitl").disabled = !state.presets.some((p) => p.id === "hitl_gate");

    await refreshRuns();
    state.listTimer = setInterval(() => {
      refreshRunListOnly().catch(() => {});
    }, 4000);
  }

  boot().catch((err) => showToast(`初始化失败：${err.message}`));
})();
