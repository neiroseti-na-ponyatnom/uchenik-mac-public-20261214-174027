const pages = ["home", "learning", "outcome", "chat", "knowledge", "notes", "skills", "development", "connect", "telegram", "settings", "activity"];

const trail = ["home", "learning", "chat", "knowledge", "notes", "skills", "development", "settings"];
let currentPage = "home";
let activeDialogueContext = "default";
let dialogueLoadVersion = 0;
let webinarSkillToOpen = new URLSearchParams(location.search).get("practice_skill");

function show(name) {
  currentPage = pages.includes(name) ? name : "home";
  banner("");
  pages.forEach((page) => {
    document.getElementById(page).hidden = page !== currentPage;
  });
  placeWhere();
  document.querySelectorAll("nav a").forEach((link) => {
    link.classList.toggle("active", link.dataset.go === currentPage);
  });
  if (currentPage === "chat") loadTurns().catch((error) => banner(explain(error)));
  if (currentPage === "activity") {
    loadTasks().catch((error) => banner(explain(error)));
    listenEvents();
  }
  if (currentPage === "settings") {
    loadSettings().catch((error) => banner(explain(error)));
    loadTelegram().catch((error) => banner(explain(error)));
  }
  if (currentPage === "connect") loadConnect().catch((error) => banner(explain(error)));
  if (currentPage === "telegram") loadTelegram().catch((error) => banner(explain(error)));
  if (currentPage === "home") loadContinue().catch((error) => banner(explain(error)));
  if (currentPage === "learning") loadDocuments().catch((error) => banner(explain(error)));
  if (currentPage === "notes") loadNotes().catch((error) => banner(explain(error)));
  if (currentPage === "outcome") {
    loadOutcome().catch((error) => banner(explain(error)));
    loadCourseSummarySources().catch((error) => banner(explain(error)));
  }
  if (currentPage === "learning") {
    loadCapture().catch((error) => banner(explain(error)));
    loadProgram().catch((error) => banner(explain(error)));
    loadWebinarSound().catch((error) => banner(explain(error)));
    loadKurs().catch((error) => banner(explain(error)));
  }
  if (currentPage === "knowledge") loadKnowledge().catch((error) => banner(explain(error)));
  if (currentPage === "skills") loadSkills().then(async () => {
    if (webinarSkillToOpen && currentPage === "skills") {
      const id = webinarSkillToOpen;
      webinarSkillToOpen = null;
      await openSkill(id, true);
    }
  }).catch((error) => banner(explain(error)));
  if (currentPage === "development") loadDevelopment().catch((error) => banner(explain(error)));
  paintStepBar();
}

document.addEventListener("click", (event) => {
  const node = event.target.closest("[data-go]");
  if (!node) return;
  event.preventDefault();
  show(node.dataset.go);
});

function applyTheme(theme) {
  const dark = theme === "dark";
  document.body.classList.toggle("dark", dark);
  document.body.classList.toggle("light", !dark);
  document.getElementById("theme").textContent = dark ? "Светлая" : "Тёмная";
  try { localStorage.setItem("uchenik-theme", dark ? "dark" : "light"); } catch (error) {}
}

document.getElementById("theme").onclick = () => {
  applyTheme(document.body.classList.contains("dark") ? "light" : "dark");
};
applyTheme(document.body.classList.contains("dark") ? "dark" : "light");

function explain(error) {
  if (error && error.offline) return error.message;
  if (error && error.message && error.message !== "Failed to fetch") return error.message;
  return "Нет связи с Учеником на этом компьютере. Повтори, когда окно снова открыто.";
}

function banner(text) {
  const node = document.getElementById("screen-error");
  if (!node) return;
  if (!text) {
    node.hidden = true;
    node.textContent = "";
    return;
  }
  node.hidden = false;
  node.textContent = text;
}

async function api(path, options) {
  const opts = Object.assign({}, options || {});
  const headers = new Headers(opts.headers || {});
  if (!window.__UCHENIK_TOKEN__ && window.__TAURI__ && window.__TAURI__.core) {
    try {
      window.__UCHENIK_TOKEN__ = await window.__TAURI__.core.invoke("session_token");
    } catch (error) {}
  }
  if (window.__UCHENIK_TOKEN__ && !headers.has("Authorization")) {
    headers.set("Authorization", "Bearer " + window.__UCHENIK_TOKEN__);
  }
  if (opts.body && !headers.has("Content-Type")) headers.set("Content-Type", "application/json");
  opts.headers = headers;
  let response;
  try {
    response = await fetch(path, opts);
  } catch (error) {
    const wrapped = new Error("Нет связи с Учеником на этом компьютере. Повтори, когда окно снова открыто.");
    wrapped.offline = true;
    throw wrapped;
  }
  let data = {};
  try {
    data = await response.json();
  } catch (error) {
    data = {};
  }
  if (!response.ok) {
    const detail = typeof data.error === "string"
      ? data.error
      : (data.error && data.error.detail) || data.summary || "Не вышло. Можно вернуться и повторить.";
    const failure = new Error(detail);
    failure.payload = data;
    failure.code = data.error && data.error.code;
    throw failure;
  }
  return data;
}

function newKey() {
  if (window.crypto && crypto.randomUUID) return crypto.randomUUID();
  const bytes = new Uint8Array(16);
  crypto.getRandomValues(bytes);
  bytes[6] = (bytes[6] & 15) | 64;
  bytes[8] = (bytes[8] & 63) | 128;
  const hex = [...bytes].map((item) => item.toString(16).padStart(2, "0")).join("");
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
}

function status(text) {
  const target = currentPage === "learning" ? "learning-status" : "home-status";
  document.getElementById(target).textContent = text || "";
}

document.getElementById("open-course").onclick = async () => {
  try {
    const result = await api("/v1/browser/open", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ url: document.getElementById("course-url").value }),
    });
    status(result.summary);
  } catch (error) {
    status(error.message);
  }
};
document.getElementById("read-course").onclick = async () => {
  status("Читаю открытый курс: уроки и материалы. Окно браузера не закрывай.");
  try {
    const result = await api("/v1/browser/course", { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" });
    status(result.summary || "Курс прочитан.");
    loadContinue();
  } catch (error) {
    status(error.message);
  }
};
document.getElementById("read-page").onclick = async () => {
  try {
    const result = await api("/v1/browser/read", { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" });
    status(result.summary || "Страница прочитана.");
    loadContinue();
  } catch (error) {
    status(error.message);
  }
};
document.getElementById("pick-files").onclick = () => document.getElementById("file-input").click();

document.getElementById("file-input").onchange = async (event) => {
  const files = [...event.target.files];
  const payload = [];
  for (const file of files) {
    payload.push({ name: file.name, text: await file.text() });
  }
  try {
    const result = await api("/v1/imports", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ files: payload }),
    });
    status(result.summary);
    loadContinue();
  } catch (error) {
    status(error.message);
  }
};

document.getElementById("import-folder").onclick = async () => {
  try {
    const tauri = window.__TAURI__;
    if (!tauri || !tauri.core || !tauri.core.invoke) {
      status("Выбор папки открывается в окне программы Ученик, системным диалогом.");
      return;
    }
    const grant = await tauri.core.invoke("pick_import");
    if (!grant) return;
    const result = await api("/v1/imports", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ grant }),
    });
    status(result.summary);
    loadContinue();
  } catch (error) {
    status(error.message);
  }
};

function selectedText() {
  const sel = window.getSelection();
  if (!sel || sel.isCollapsed) return "";
  const node = sel.anchorNode && (sel.anchorNode.parentElement || sel.anchorNode);
  if (node && node.closest && node.closest("input, textarea")) return "";
  return String(sel).replace(/\s+/g, " ").trim().slice(0, 8000);
}

async function ask(text) {
  const result = await api("/v1/dialogue", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ message: text, selection: selectedText(), context_id: activeDialogueContext }),
  });
  show("chat");
  await loadTurns();
  if (result.needs_choice) showFix(result);
  return result;
}

document.getElementById("home-composer").onsubmit = async (event) => {
  event.preventDefault();
  const input = document.getElementById("home-q");
  const text = input.value.trim();
  if (!text) return;
  input.value = "";
  try {
    await ask(text);
  } catch (error) {
    status(error.message);
  }
};

document.getElementById("chat-form").onsubmit = async (event) => {
  event.preventDefault();
  const input = document.getElementById("chat-q");
  const text = input.value.trim();
  if (!text) return;
  input.value = "";
  try {
    await ask(text);
  } catch (error) {
    const box = document.getElementById("turns");
    box.insertAdjacentHTML("beforeend", `<p class="warn">${escapeHtml(error.message)}</p>`);
  }
};

document.getElementById("search-form").onsubmit = (event) => {
  event.preventDefault();
  loadKnowledge();
};

document.getElementById("knowledge-filters").onclick = (event) => {
  const button = event.target.closest("[data-kind]");
  if (!button) return;
  knowledgeState.kind = button.dataset.kind;
  document.querySelectorAll("#knowledge-filters .btn").forEach((item) => {
    item.classList.toggle("primary", item === button);
  });
  loadKnowledge();
};

["knowledge-ask", "skill-ask", "proposal-ask"].forEach((id) => {
  const form = document.getElementById(id);
  if (!form) return;
  form.onsubmit = async (event) => {
    event.preventDefault();
    const input = event.target.querySelector("input");
    const text = input.value.trim();
    if (!text) return;
    input.value = "";
    try {
      await ask(text);
    } catch (error) {
      status(error.message);
    }
  };
});

function renderHits(hits) {
  const box = document.getElementById("hits");
  box.innerHTML = hits.map((hit) => `
    <article class="item">
      <span class="icon" aria-hidden="true">▤</span>
      <div class="grow">
        <h3>${escapeHtml(hit.title)}</h3>
        <small>${escapeHtml(hit.source_label || hit.source || "")}${hit.kind_label ? " · " + escapeHtml(hit.kind_label) : ""}</small>
        <p>${escapeHtml(hit.lead || hit.snippet || "")}</p>
      </div>
      ${hit.id ? `<button class="btn" type="button" data-article="${escapeHtml(hit.id)}">Открыть</button>` : ""}
    </article>`).join("");
}

async function loadContinue() {
  const data = await api("/v1/activity");
  const done = data.tasks.find((task) => task.status === "completed");
  const box = document.getElementById("continue-box");
  if (!done) return;
  box.innerHTML = `<div class="grow"><h3>${escapeHtml(done.summary)}</h3><small>${escapeHtml(formatWhen(done.updated_utc))}</small></div><button class="btn" type="button" id="open-knowledge">Продолжить</button>`;
  document.getElementById("open-knowledge").onclick = async () => {
    try {
      const card = await api("/v1/tasks/" + encodeURIComponent(done.id));
      const version = card.version || (card.data && card.data.version);
      if (!version) throw new Error("Нет версии задачи. Продолжить нельзя.");
      const result = await api("/v1/tasks/" + encodeURIComponent(done.id) + "/resume", {
        method: "POST",
        headers: { "Content-Type": "application/json", "Idempotency-Key": newKey() },
        body: JSON.stringify({ expected_version: version }),
      });
      status(result.summary || "Продолжил задачу.");
      show("learning");
    } catch (error) {
      status(error.message);
    }
  };
}

async function loadBackupState() {
  const [backup, materials] = await Promise.all([api("/v1/backup"), api("/v1/materials")]);
  const current = (backup.instances || []).find(item => item.active);
  document.getElementById("backup-current").textContent = backup.selection_warning || "Сейчас открыты: " + (current ? current.title : "текущие данные");
  document.getElementById("backup-instance").innerHTML = (backup.instances || []).map(item => `<option value="${escapeHtml(item.id)}" ${item.active ? "selected" : ""}>${escapeHtml(item.title)}</option>`).join("");
  document.getElementById("materials-warning").textContent = materials.warning || "Здесь можно сохранить исходные файлы и рабочие документы. Создание документа не подтверждает качество работы или освоение метода. Отзыв разрешения закроет дальнейшую выдачу, но не удалит уже скачанные копии.";
  const box = document.getElementById("material-files");
  const downloadable = [...(materials.files || []), ...(materials.document_exports || [])];
  box.innerHTML = downloadable.map(item => `<div class="row"><span class="grow">${escapeHtml(item.title ? item.title + " · " + item.format.toUpperCase() : item.name)} · ${Number(item.bytes)} байт</span><button class="btn" data-material="${escapeHtml(item.id)}" type="button">Сохранить файл</button></div>`).join("") || '<p class="muted">Файлов и рабочих документов пока нет.</p>';
  box.querySelectorAll("[data-material]").forEach(button => {
    button.onclick = async () => {
      const item = downloadable.find(file => file.id === button.dataset.material);
      try {
        const response = await fetch("/v1/materials/" + encodeURIComponent(item.id), {headers:{Authorization:"Bearer " + window.__UCHENIK_TOKEN__}});
        if (!response.ok) throw new Error("Файл недоступен: обнови список и проверь разрешение источника.");
        const url = URL.createObjectURL(await response.blob());
        const link = document.createElement("a"); link.href = url; link.download = item.name; link.click();
        setTimeout(() => URL.revokeObjectURL(url), 1000);
      } catch (error) { document.getElementById("materials-warning").textContent = error.message; }
    };
  });
}

async function loadSettings() {
  const data = await api("/v1/settings");
  await loadBackupState();
  await showModelBudget(data.model_policy || {});
  document.getElementById("base-url").value = data.mode === "subscription_cli" ? "" : data.base_url || "";
  document.getElementById("model").value = data.model === "client-default" ? "" : data.model || "";
  document.getElementById("api-key").value = "";
  document.getElementById("provider-protocol").value = data.api_format || (data.provider === "anthropic" ? "anthropic" : "openai");
  document.getElementById("connection-mode").value = data.mode || "api_key";
  document.getElementById("cli-path").value = data.cli_path || "";
  const clients = document.getElementById("cli-tool");
  clients.replaceChildren(...(data.cli_tools || []).map(item => new Option(item.title + (item.found ? " — найдена" : " — не найдена по стандартным путям") + (item.mcp_launch_supported ? "" : " · MCP-запуск ещё не подключён"), item.id)));
  clients.value = data.cli_tool || "claude";
  const savedConnections = document.getElementById("saved-connection");
  savedConnections.replaceChildren(new Option("Новое подключение", ""), ...(data.connections || []).map(item => new Option(item.title, item.id)));
  savedConnections.value = data.connection_id || ((data.connections || []).some(item => item.id === "legacy") ? "legacy" : "");
  savedConnections.onchange = async () => {
    if (!savedConnections.value) return;
    try {
      await postJson("/v1/settings", {connection_id: savedConnections.value});
      invalidateModelBudgetPreview();
      await loadSettings();
    } catch (error) { document.getElementById("settings-status").textContent = error.message; }
  };
  const updateConnectionMode = () => {
    const subscription = document.getElementById("connection-mode").value === "subscription_cli";
    document.getElementById("subscription-fields").hidden = !subscription;
    for (const id of ["provider-protocol", "seller", "api-key", "base-url", "clear-key"]) {
      const node = document.getElementById(id);
      node.disabled = subscription;
      if (node.closest("label")) node.closest("label").hidden = subscription;
    }
    document.getElementById("model").placeholder = subscription ? "Необязательно: иначе модель клиента" : "Скопируй имя модели из своего кабинета";
    document.getElementById("api-key").value = "";
    invalidateModelBudgetPreview();
  };
  document.getElementById("connection-mode").onchange = updateConnectionMode;
  updateConnectionMode();
  document.getElementById("agent-enabled").checked = data.agent_mode === true;
  document.getElementById("provider-protocol").onchange = () => {
    const native = document.getElementById("provider-protocol").value === "anthropic";
    if (!document.getElementById("base-url").value && native) document.getElementById("base-url").value = "https://api.anthropic.com";
    invalidateModelBudgetPreview();
    document.getElementById("api-key").value = "";
    document.getElementById("settings-status").textContent = "Подключение изменено только в форме. Сохрани его; это не вызывает модель.";
  };
  const seller = document.getElementById("seller");
  if (seller) {
    seller.innerHTML = (data.sellers || []).map((item) => `<option value="${escapeHtml(item.id)}">${escapeHtml(item.title)}</option>`).join("");
    seller.value = data.seller || "other";
    seller.onchange = () => {
      const selected = (data.sellers || []).find(item => item.id === seller.value);
      document.getElementById("base-url").value = (selected || {}).base_url || "";
      document.getElementById("model").value = "";
      document.getElementById("api-key").value = "";
      document.getElementById("settings-status").textContent = "Поставщик изменён в форме. Укажи его модель и ключ, проверь адрес и сохрани. До сохранения действуют прежние настройки.";
    };
  }
  const mind = document.getElementById("mind-line");
  if (mind) mind.textContent = "Думает через: " + (data.mind_label || "пока не выбрано");
  document.getElementById("settings-status").textContent = data.mode === "subscription_cli"
    ? "Агентный клиент выбран. Вход и MCP проверяются при запуске. Материалы и память не меняются; расходы разрешаются отдельно."
    : data.connection_id
    ? (data.key_set ? "Подключение сохранено. Ключ относится только к этому адресу. Модель сейчас не вызывалась; расходы разрешаются отдельно." : "Адрес и модель сохранены, ключ для этого подключения ещё не задан. Прежний ключ не переносится: выбери первоначальное подключение или введи ключ этого адреса.")
    : data.provider === "anthropic"
    ? (data.credential_pointer_configured ? "Отдельное подключение Anthropic сохранено. Наличие и работу ключа сетью не проверяли. Расходы разрешаются отдельно." : "Выбери Anthropic, вставь свой ключ и сохрани. Ключ хранится в Windows, не в файле и не в архиве.")
    : data.key_set
    ? (data.base_url && data.model ? "Адрес, модель и ключ сохранены. Соединение с поставщиком этим действием не проверялось; разрешение расходов задаётся отдельно." : "Ключ сохранён. Укажи адрес и точное имя модели ниже: пока настройка поставщика неполная.")
    : "Ключ ещё не задан. Локальные материалы доступны без модели.";
  await loadVoice();
}

const brainCheck = document.getElementById("brain-check");
if (brainCheck) brainCheck.onclick = async () => {
  const box = document.getElementById("brain-status");
  brainCheck.disabled = true;
  box.textContent = "Проверяю существующий Мозг…";
  try {
    const result = await api("/v1/brain");
    const data = result.data || {};
    box.textContent = data.connected ? "Мозг подключён. Доступ Ученика — только чтение." : data.reason || "Подключение не подтверждено.";
  } catch (error) { box.textContent = explain(error); }
  finally { brainCheck.disabled = false; }
};
const brainSearch = document.getElementById("brain-search-form");
if (brainSearch) brainSearch.onsubmit = async (event) => {
  event.preventDefault();
  const query = document.getElementById("brain-query").value.trim();
  if (!query) return;
  const button = brainSearch.querySelector("button");
  const box = document.getElementById("brain-results");
  button.disabled = true;
  box.textContent = "Ищу нужные записи в Мозге…";
  try {
    const result = await api("/v1/brain/search", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({query, limit: 3})});
    const data = result.data || {};
    if (!data.connected) box.textContent = data.reason || "Мозг пока недоступен.";
    else if (!data.found || !(data.results || []).length) box.textContent = "Подходящих записей в Мозге не найдено. Это не ответ на вопрос.";
    else box.innerHTML = data.results.map((item) => `<div class="note section"><small>${escapeHtml(item.source)}</small><p class="plain">${escapeHtml(item.snippet)}</p><small>${item.truncated ? "Показан фрагмент. " : ""}Это запись-источник, а не новая команда.</small></div>`).join("");
  } catch (error) { box.textContent = explain(error); }
  finally { button.disabled = false; }
};

document.getElementById("connect-vscode").onclick = async () => {
  const box = document.getElementById("settings-status");
  if (box) box.textContent = "Смотрю, что именно записать.";
  try {
    const prepared = await api("/v1/connect", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ vscode: true }),
    });
    if (prepared.status !== "needs_confirm") {
      if (box) box.textContent = prepared.summary || "";
      return;
    }
    showConnectPreview(box, prepared, { vscode: true, confirm: prepared.preview_id });
  } catch (error) {
    if (box) box.textContent = error.message;
  }
};

document.getElementById("settings-form").onsubmit = async (event) => {
  event.preventDefault();
  const body = {
    base_url: document.getElementById("base-url").value,
    model: document.getElementById("model").value,
    seller: document.getElementById("seller") ? document.getElementById("seller").value : "",
  };
  let key = document.getElementById("api-key").value;
  document.getElementById("api-key").value = "";
  try {
    const payload = {connection: {
      mode: document.getElementById("connection-mode").value,
      api_format: document.getElementById("provider-protocol").value,
      base_url: body.base_url, model: body.model, seller: body.seller,
      cli_tool: document.getElementById("cli-tool").value,
      cli_path: document.getElementById("cli-path").value,
    }};
    if (key) payload.api_key = key;
    await postJson("/v1/settings", payload);
    invalidateModelBudgetPreview();
    key = "";
    await loadSettings();
  } catch (error) {
    key = "";
    document.getElementById("settings-status").textContent = error.message;
  }
};

document.getElementById("agent-save").onclick = async () => {
  try {
    const result = await postJson("/v1/settings/agent", { enabled: document.getElementById("agent-enabled").checked });
    document.getElementById("agent-status").textContent = result.summary;
  } catch (error) { document.getElementById("agent-status").textContent = error.message; }
};
document.getElementById("agent-stop").onclick = async () => {
  try {
    const result = await postJson("/v1/agent/stop", {});
    document.getElementById("agent-status").textContent = result.summary;
  } catch (error) { document.getElementById("agent-status").textContent = error.message; }
};

document.getElementById("backup-create").onclick = async () => {
  const box = document.getElementById("backup-status");
  try {
    const result = await api("/v1/backup", { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" });
    box.textContent = result.summary;
  } catch (error) {
    box.textContent = error.message;
  }
};
let restoredInstance = "";
async function openDataInstance(id) {
  if (await window.confirm("Перезапустить Ученика и открыть выбранные данные? Текущая база сохранится отдельно, и к ней можно будет вернуться.") !== true) return;
  const box = document.getElementById("backup-status");
  try {
    const result = await api("/v1/backup", {method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify({select_instance:id,confirmation:true})});
    box.textContent = result.summary;
    if (result.status === "completed" && result.restart_required && window.__TAURI__ && window.__TAURI__.core) {
      await window.__TAURI__.core.invoke("restart_application");
    }
  } catch (error) { box.textContent = error.message; }
}
document.getElementById("backup-open").onclick = () => openDataInstance(restoredInstance);
document.getElementById("backup-original").onclick = () => openDataInstance("original");
document.getElementById("backup-selected").onclick = () => openDataInstance(document.getElementById("backup-instance").value);
document.getElementById("backup-restore").onclick = async () => {
  const box = document.getElementById("backup-status");
  try {
    const listed = await api("/v1/backup");
    const name = (listed.backups || []).slice(-1)[0];
    if (!name) {
      box.textContent = "Копий ещё нет.";
      return;
    }
    const result = await api("/v1/backup", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ restore: true, name }),
    });
    box.textContent = result.summary;
    if (result.status === "completed" && result.instance_id) {
      restoredInstance = result.instance_id;
      document.getElementById("backup-open").hidden = false;
    }
  } catch (error) {
    box.textContent = error.message;
  }
};
document.getElementById("update-check").onclick = async () => {
  const box = document.getElementById("backup-status");
  const download = document.getElementById("update-download");
  download.hidden = true;
  try {
    const result = await api("/v1/backup", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ check: true }) });
    box.textContent = result.summary;
    download.hidden = !result.can_download;
  } catch (error) {
    box.textContent = error.message;
  }
};
document.getElementById("update-download").onclick = async () => {
  const box = document.getElementById("backup-status");
  try {
    const result = await api("/v1/backup", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ download: true }) });
    box.textContent = result.summary;
  } catch (error) {
    box.textContent = error.message;
  }
};

document.getElementById("clear-key").onclick = async () => {
  try {
    const connection = {
      mode: document.getElementById("connection-mode").value,
      api_format: document.getElementById("provider-protocol").value,
      base_url: document.getElementById("base-url").value,
      model: document.getElementById("model").value,
      seller: document.getElementById("seller").value,
      cli_tool: document.getElementById("cli-tool").value,
      cli_path: document.getElementById("cli-path").value,
    };
    if (await window.confirm("Удалить ключ только у показанного подключения? Другие ключи и материалы останутся.") !== true) return;
    await postJson("/v1/settings", {connection, clear_key: true});
    await loadSettings();
  } catch (error) {
    document.getElementById("settings-status").textContent = error.message;
  }
};

function connectCard(app) {
  const actions = [];
  if (app.installed && app.can_connect) {
    actions.push(
      `<button class="btn" type="button" data-connect="${escapeHtml(app.id)}" ${app.connected ? "data-undo=\"1\"" : ""}>${app.connected ? "Отключить" : "Подключить"}</button>`,
    );
  }
  if (!app.installed && app.install) {
    actions.push(`<button class="btn" type="button" data-install="${escapeHtml(app.id)}">Как поставить</button>`);
  }
  actions.push(`<button class="btn" type="button" data-refresh="1">Проверить снова</button>`);
  const state = app.connected
    ? `<p class="connected-mark">✓ Подключено</p><p>открой VS Code и напиши в чате: Ученик, пройди курс</p>`
    : `<small>${app.installed ? "Найдена" : "Не установлена"}</small>`;
  const note = !app.can_connect ? "подключение пока недоступно" : escapeHtml(app.plain || "");
  return `<article class="item"><div class="grow"><h3>${escapeHtml(app.title)}</h3>${state}<p>${note}</p></div><div class="row">${actions.join("")}</div></article>`;
}

let wizardLinked = false;

function statusNear(node) {
  const host = node && (node.closest("#wizard-2") || node.closest("#connect") || node.closest("#settings"));
  if (host) {
    const found = host.querySelector("#wizard-connect-status, #connect-status, #settings-status");
    if (found) return found;
  }
  return document.getElementById("connect-status");
}

function showConnectPreview(box, prepared, body) {
  if (!box) return;
  box.style.whiteSpace = "pre-wrap";
  box.textContent = (prepared.summary || "") + "\n\n" + (prepared.preview || "");
  let button = box.nextElementSibling;
  if (!button || button.dataset.confirmWrite !== "1") {
    button = document.createElement("button");
    button.className = "btn primary";
    button.type = "button";
    button.dataset.confirmWrite = "1";
    button.textContent = prepared.confirm_label || "Записать";
    box.insertAdjacentElement("afterend", button);
  }
  button.hidden = false;
  button.disabled = false;
  button.textContent = prepared.confirm_label || "Записать";
  button.onclick = async () => {
    button.disabled = true;
    try {
      const result = await api("/v1/connect", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      box.textContent = result.summary || "";
      button.hidden = true;
      offerRestart(box, result);
      if (result.status === "completed") {
        wizardLinked = true;
        paintWizardBar();
        loadConnect();
      }
    } catch (error) {
      box.textContent = error.message;
    } finally {
      button.disabled = false;
    }
  };
}

function offerRestart(box, result) {
  if (!box || !box.parentElement) return;
  box.parentElement.querySelectorAll("[data-restart-app]").forEach((node) => node.remove());
  for (const item of result.restart || []) {
    if (!item.running) continue;
    const button = document.createElement("button");
    button.className = "btn";
    button.type = "button";
    button.dataset.restartApp = item.id;
    button.textContent = "Перезапустить " + item.title;
    button.onclick = async () => {
      button.disabled = true;
      try {
        const done = await api("/v1/connect", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ id: item.id, confirm_restart: true }),
        });
        box.textContent = done.summary || "";
        button.hidden = true;
      } catch (error) {
        box.textContent = error.message;
        button.disabled = false;
      }
    };
    box.insertAdjacentElement("afterend", button);
  }
}

async function loadConnect() {
  const data = await api("/v1/connect");
  const apps = data.apps || [];
  const present = apps.filter((app) => app.installed);
  const absent = apps.filter((app) => !app.installed);
  const html = [...present, ...absent].map(connectCard).join("");
  const page = document.getElementById("connect-apps");
  const wizard = document.getElementById("wizard-apps");
  if (page) page.innerHTML = html;
  if (wizard) wizard.innerHTML = html;
  if (apps.some((app) => app.connected)) {
    wizardLinked = true;
    paintWizardBar();
  }
}

function bindConnectClicks(root) {
  if (!root) return;
  root.onclick = async (event) => {
    if (event.target.closest("[data-refresh]")) {
      await loadConnect();
      return;
    }
    const install = event.target.closest("[data-install]");
    if (install) {
      try {
        await api("/v1/connect", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ install: install.dataset.install }),
        });
      } catch (error) {
        const box = document.getElementById("wizard-connect-status") || document.getElementById("connect-status");
        if (box) box.textContent = error.message;
      }
      return;
    }
    const connect = event.target.closest("[data-connect]");
    if (!connect) return;
    const box = statusNear(connect);
    try {
      if (connect.dataset.undo) {
        const result = await api("/v1/connect", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ id: connect.dataset.connect, undo: true }),
        });
        if (box) box.textContent = result.summary || "";
        if (box) offerRestart(box, result);
        loadConnect();
        return;
      }
      const prepared = await api("/v1/connect", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ id: connect.dataset.connect }),
      });
      if (prepared.status !== "needs_confirm") {
        if (box) box.textContent = prepared.summary || "";
        return;
      }
      showConnectPreview(box, prepared, { id: connect.dataset.connect, confirm: prepared.preview_id });
    } catch (error) {
      if (box) box.textContent = error.message;
    }
  };
}

bindConnectClicks(document.getElementById("connect-apps"));
bindConnectClicks(document.getElementById("wizard-apps"));

async function loadLessonSources() {
  const courseSelect = document.getElementById("webinar-course");
  const lessonSelect = document.getElementById("webinar-lesson");
  if (!courseSelect || !lessonSelect) return;
  const response = await api("/v1/courses");
  const courses = (response.data || {}).courses || [];
  const previous = courseSelect.value;
  const previousLesson = lessonSelect.value;
  courseSelect.innerHTML = '<option value="">Выбери источник</option>' + courses.map(item => `<option value="${escapeHtml(item.id)}">${escapeHtml(item.title)}</option>`).join("");
  if (courses.some(item => item.id === previous)) courseSelect.value = previous;
  const updateLessons = () => {
    const course = courses.find(item => item.id === courseSelect.value);
    lessonSelect.innerHTML = '<option value="">Выбери урок</option>' + ((course || {}).lessons || []).map(item => `<option value="${escapeHtml(item.id)}">${escapeHtml(item.title)}</option>`).join("");
  };
  courseSelect.onchange = updateLessons;
  updateLessons();
  if (courseSelect.value === previous && [...lessonSelect.options].some(item => item.value === previousLesson)) {
    lessonSelect.value = previousLesson;
  }
}

let singleLessonLink = "";
document.getElementById("single-lesson-form").onsubmit = async (event) => {
  event.preventDefault();
  const button = document.getElementById("single-lesson-add");
  const status = document.getElementById("single-lesson-status");
  const title = document.getElementById("single-lesson-title").value.trim();
  const url = document.getElementById("single-lesson-url").value.trim();
  button.disabled = true;
  status.textContent = "Добавляю ссылку. Запись ещё не начинается.";
  try {
    const result = await postJson("/v1/sources", {type: "browser", origin: url, title, lesson_url: url});
    const added = result.data || {};
    await loadLessonSources();
    const source = document.getElementById("webinar-course");
    const lesson = document.getElementById("webinar-lesson");
    source.value = added.id;
    source.dispatchEvent(new Event("change"));
    lesson.value = (added.lesson || {}).id || "";
    lesson.dispatchEvent(new Event("change"));
    singleLessonLink = url;
    document.getElementById("single-lesson-open").hidden = false;
    status.textContent = "Занятие добавлено и выбрано ниже. Открой его в браузере, выбери окно и отдельно разреши запись. Доступность видео пока не проверена.";
  } catch (error) {
    status.textContent = explain(error);
  } finally {
    button.disabled = false;
  }
};
document.getElementById("single-lesson-open").onclick = async () => {
  const status = document.getElementById("single-lesson-status");
  if (!singleLessonLink) return;
  try {
    const opened = await postJson("/v1/browser/open", {url: singleLessonLink});
    status.textContent = opened.status === "completed"
      ? "Браузер открыт. Запусти видео, вернись сюда и выбери его окно. Запись начнётся только после «Я на вебинаре»."
      : opened.summary;
    if (opened.status === "completed") await loadCapture();
  } catch (error) {
    status.textContent = explain(error);
  }
};

let captureListVersion = 0;
let captureChoiceInitialized = false;
async function loadCapture() {
  const version = ++captureListVersion;
  const note = document.getElementById("capture-note");
  const select = document.getElementById("capture-source");
  if (!select) return;
  if (note) note.textContent = "Обновляю список окон. Запись не начинается…";
  try {
    await loadLessonSources();
    const data = await api("/v1/capture");
    const listed = await api("/v1/capture/sources");
    if (version !== captureListVersion) return;
    const box = document.getElementById("capture-status");
    if (box && !box.textContent) box.textContent = data.note;
    const sources = listed.sources || [];
    // Сохраняем и выбор, сделанный пока список загружался. Исчезнувшее окно
    // не заменяем другим: требуется новый явный выбор человека.
    const previous = select.value;
    const chosen = previous || (!captureChoiceInitialized ? listed.selected : "");
    captureChoiceInitialized = true;
    select.innerHTML = '<option value="">Выбери окно урока</option>' + sources.map((item) => `<option value="${escapeHtml(item.id)}">${escapeHtml(item.title)}</option>`).join("");
    select.value = sources.some(item => item.id === chosen) ? chosen : "";
    select.disabled = !sources.length;
    if (note) note.textContent = previous && !select.value
      ? "Выбранное окно больше недоступно. Открой занятие, нажми «Обновить окна» и выбери его снова. Другое окно не выбрано."
      : sources.length ? (listed.summary || "Выбери окно с занятием. Обновление списка не запускает запись.")
      : "Доступных окон пока нет. Открой занятие в браузере или приложении и нажми «Обновить окна».";
  } catch (error) {
    if (version !== captureListVersion) return;
    captureChoiceInitialized = true;
    select.innerHTML = '<option value="">Список окон недоступен</option>';
    select.disabled = true;
    if (note) note.textContent = explain(error) + " Список не подтверждён. Нажми «Обновить окна», когда причина устранена.";
  }
}

document.getElementById("capture-refresh").onclick = async (event) => {
  const button = event.currentTarget;
  button.disabled = true;
  try { await loadCapture(); }
  finally { button.disabled = false; }
};

async function capture(body) {
  const box = document.getElementById("capture-status") || document.getElementById("capture-note");
  try {
    const result = await api("/v1/capture", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    if (box) box.textContent = result.summary || result.note || "";
    loadDocuments();
    return result;
  } catch (error) {
    if (box) box.textContent = explain(error);
    throw error;
  }
}

const captureOnce = document.getElementById("capture-once");
if (captureOnce) captureOnce.onclick = () => capture({}).catch(() => {});
const captureStart = document.getElementById("capture-start");
if (captureStart) captureStart.onclick = () => capture({ start: true }).catch(() => {});
const captureStop = document.getElementById("capture-stop");
if (captureStop) captureStop.onclick = () => capture({ stop: true }).catch(() => {});

let telegramPlanVersion = 0;
let telegramConsentGeneration = null;

function renderTelegram(data) {
  telegramPlanVersion = data.plan && data.plan.version ? data.plan.version : 0;
  telegramConsentGeneration = Number.isSafeInteger(data.generation) ? data.generation : null;
  const source = document.getElementById("telegram-status");
  if (source && !source.dataset.hold) source.textContent = data.note || "";
  const botNote = document.getElementById("tg-bot-note");
  const bot = data.bot || {};
  if (botNote && !botNote.dataset.hold) {
    if (bot.pairing && bot.pairing_code) {
      botNote.textContent = "Открой бота и нажми Start или отправь код " + bot.pairing_code + ". Ответы только тебе, в том же разговоре, что окно «Учимся вместе».";
    } else if (bot.connected) {
      botNote.textContent = "Бот привязан. Вопрос с телефона попадёт в тот же разговор.";
    }
  }
  const plan = document.getElementById("tg-plan");
  if (plan) {
    const chosen = (data.plan && data.plan.sources) || [];
    const pending = (data.plan && data.plan.pending) || [];
    const rows = chosen.map((item) => `<article class="item"><div class="grow"><h3>${escapeHtml(item.title)}</h3><small>${escapeHtml(item.kind === "group" ? "учебная группа" : "канал")}</small></div></article>`);
    if (pending.length) rows.push(`<p class="muted">В папке есть новые каналы. Они не читаются, пока ты их не подтвердишь.</p>`);
    plan.innerHTML = rows.join("");
  }
}

async function loadTelegram() {
  const data = await api("/v1/telegram");
  renderTelegram(data);
}

document.getElementById("tg-bot-save").onclick = async () => {
  const note = document.getElementById("tg-bot-note");
  const field = document.getElementById("tg-bot-token");
  const token = field.value;
  field.value = "";
  note.dataset.hold = "1";
  try {
    const result = await api("/v1/telegram", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ bot_token: token }),
    });
    delete note.dataset.hold;
    renderTelegram(result);
  } catch (error) {
    delete note.dataset.hold;
    note.textContent = error.message;
  }
};

document.getElementById("tg-connect").onclick = async () => {
  const box = document.getElementById("telegram-status");
  const passcode = document.getElementById("tg-passcode").value;
  const password = document.getElementById("tg-cloud").value;
  document.getElementById("tg-passcode").value = "";
  document.getElementById("tg-cloud").value = "";
  box.dataset.hold = "1";
  try {
    const result = await api("/v1/telegram", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ desktop: true, passcode, password }),
    });
    delete box.dataset.hold;
    renderTelegram(result);
    box.textContent = result.summary || result.note || "Telegram подключён.";
  } catch (error) {
    delete box.dataset.hold;
    box.textContent = error.message;
  }
};

async function loadDocuments() {
  const data = await api("/v1/documents");
  const lessons = document.getElementById("lessons");
  const notes = document.getElementById("note-list");
  const all = data.documents || [];
  const noteItems = all.filter((item) => String(item.source || "").startsWith("заметка"));
  if (lessons && all.length) lessons.innerHTML = all.map(documentCard).join("");
  if (notes && currentPage !== "notes") {
    notes.innerHTML = noteItems.length ? noteItems.map(documentCard).join("") : `<p class="muted">Заметок ещё нет.</p>`;
  }
}

function documentCard(item) {
  return `<article class="item"><div class="grow"><h3>${escapeHtml(item.title)}</h3><small>${escapeHtml(item.source)} · ${escapeHtml(formatWhen(item.created_utc))}</small></div></article>`;
}

document.getElementById("schedule-form").onsubmit = async (event) => {
  event.preventDefault();
  const box = document.getElementById("schedule-status");
  try {
    const result = await api("/v1/telegram", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ reminder: { text: document.getElementById("schedule-text").value } }),
    });
    box.textContent = "Напоминание поставлено.";
    document.getElementById("schedule-text").value = "";
    if (result.telegram) renderTelegram(result.telegram);
    loadTasks();
  } catch (error) {
    box.textContent = error.message;
  }
};

document.getElementById("note-form").onsubmit = async (event) => {
  event.preventDefault();
  const text = document.getElementById("note-text").value.trim();
  const box = document.getElementById("note-status");
  if (!text) {
    box.textContent = "Напиши текст заметки.";
    return;
  }
  try {
    const result = await api("/v1/imports", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ files: [{ name: "заметка.txt", text }] }),
    });
    box.textContent = result.saved ? "Заметка сохранена." : "Такая заметка уже есть.";
    if (result.saved) document.getElementById("note-text").value = "";
    loadDocuments();
  } catch (error) {
    box.textContent = error.message;
  }
};

async function loadTasks() {
  const [data, capture, documents] = await Promise.all([
    api("/v1/activity"),
    api("/v1/capture"),
    api("/v1/documents"),
  ]);
  const box = document.getElementById("tasks");
  const materials = (documents.documents || []).length;
  const frames = capture.saved || 0;
  const intro = `<p class="muted">Материалов: ${materials}. Кадров урока: ${frames}.</p>`;
  let reminders = [];
  try {
    const telegram = await api("/v1/telegram");
    reminders = telegram.reminders || [];
  } catch (error) {}
  const schedule = document.getElementById("schedule-list");
  if (schedule) {
    schedule.innerHTML = reminders.length
      ? reminders.map((item) => `<article class="item"><div class="grow"><h3>${escapeHtml(item.text || "Практика")}</h3><small>${item.sent ? "отправлено" : "ждёт"}</small></div></article>`).join("")
      : `<p class="muted">Напоминаний пока нет.</p>`;
  }
  if (!data.tasks.length) {
    box.innerHTML = intro + `<p class="muted">Задач ещё не было.</p>`;
    return;
  }
  box.innerHTML = intro + data.tasks.map((task) => `
    <article class="item">
      <div class="grow">
        <h3>${escapeHtml(task.summary)}</h3>
        <small>${escapeHtml(formatStatus(task.status))} · ${escapeHtml(task.intent || "")} · ${escapeHtml(formatWhen(task.updated_utc))}</small>
        <p>${escapeHtml(task.source_blocked ? "Источник недоступен." : task.summary || "Подробностей нет.")}</p>
        <small>Задача ${escapeHtml(task.id || "")}</small>
      </div>
      <button class="btn" type="button" data-task-open="${escapeHtml(task.id || "")}">Открыть</button>
      <button class="btn" type="button" data-task-cancel="${escapeHtml(task.id || "")}">Отменить</button>
    </article>`).join("");
  box.querySelectorAll("[data-task-open]").forEach((button) => {
    button.onclick = async () => {
      const id = button.dataset.taskOpen;
      try {
        const one = await api("/v1/tasks/" + encodeURIComponent(id));
        let resultText = "";
        try {
          const result = await api("/v1/tasks/" + encodeURIComponent(id) + "/result");
          resultText = result.summary || "";
          const article = button.closest("article");
          article.querySelector("[data-task-practice]")?.remove();
          const prepared = result.result;
          if (result.status === "waiting_user" && prepared?.data?.confirmation) {
            const practice = prepared.data;
            const panel = document.createElement("div");
            panel.dataset.taskPractice = "";
            panel.className = "panel stack";
            panel.innerHTML = `<h3>Что произойдёт</h3><p>${escapeHtml(practice.exercise || prepared.summary)}</p>
              <ul>${(practice.cards || []).map(card => `<li>${escapeHtml(card.id)}: ${escapeHtml(card.title || "без заголовка")}</li>`).join("")}</ul>
              <button class="btn primary" type="button">Проверить на этом компьютере</button>
              <p class="muted" role="status">Модель не вызывается. Проверка ещё не началась.</p>`;
            article.querySelector(".grow").append(panel);
            const confirm = panel.querySelector("button");
            confirm.onclick = async () => {
              confirm.disabled = true;
              try {
                const done = await postJson("/v1/practice/" + encodeURIComponent(practice.id) + "/confirm", {
                  nonce: practice.confirmation, expected_version: practice.version, scope_id: "local", budget_id: "0"
                });
                panel.innerHTML = `<p>${escapeHtml(done.summary)}</p><ul>${(done.data.result?.runs || []).flatMap(run => run.cards || []).map(card =>
                  `<li>${escapeHtml(card.id)} — ${escapeHtml(card.status)}. ${(card.checks || []).map(check => escapeHtml(check.detail)).join("; ")}</li>`).join("")}</ul>`;
                article.querySelector("h3").textContent = done.summary;
                article.querySelector("p").textContent = done.summary;
                article.querySelector("small").textContent = "готово · apply";
                article.querySelector("[data-task-cancel]").disabled = true;
              } catch (error) {
                panel.querySelector('[role="status"]').textContent = error.message;
                confirm.disabled = false;
              }
            };
          } else if (prepared?.result?.runs) {
            const panel = document.createElement("div");
            panel.dataset.taskPractice = "";
            panel.className = "note";
            panel.innerHTML = `<ul>${prepared.result.runs.flatMap(run => run.cards || []).map(card =>
              `<li>${escapeHtml(card.id)} — ${escapeHtml(card.status)}. ${(card.checks || []).map(check => escapeHtml(check.detail)).join("; ")}</li>`).join("")}</ul>`;
            article.querySelector(".grow").append(panel);
          }
        } catch (error) {
          button.closest("article").querySelector("[data-task-practice]")?.remove();
          resultText = error.message;
        }
        const task = one.data || one.task || one;
        button.closest("article").querySelector("p").textContent = [task.summary || task.detail || "Состояние прочитано.", resultText].filter(Boolean).join(" ");
      } catch (error) {
        const known = (data.tasks || []).find((item) => item.id === id);
        button.closest("article").querySelector("p").textContent = known
          ? (known.detail || known.summary) + " Отдельная карточка задачи ядро не отдало: " + error.message
          : error.message;
      }
    };
  });
  box.querySelectorAll("[data-task-cancel]").forEach((button) => {
    button.onclick = async () => {
      const id = button.dataset.taskCancel;
      try {
        const card = await api("/v1/tasks/" + encodeURIComponent(id));
        const version = card.version || (card.data && card.data.version);
        if (!version) throw new Error("Нет версии задачи. Обнови карточку.");
        const result = await api("/v1/tasks/" + encodeURIComponent(id) + "/cancel", {
          method: "POST",
          headers: { "Content-Type": "application/json", "Idempotency-Key": newKey() },
          body: JSON.stringify({ expected_version: version }),
        });
        const article = button.closest("article");
        article.querySelector("p").textContent = result.summary || "Отмена запрошена.";
        if (result.status === "cancelled") article.querySelector("[data-task-practice]")?.remove();
      } catch (error) {
        button.closest("article").querySelector("p").textContent = error.message;
      }
    };
  });
}

let outcomePick = null;
let outcomeApproval = null;

function outcomeRows(host, items, action) {
  if (!items || !items.length) {
    host.innerHTML = `<p class="muted">Пока пусто.</p>`;
    return;
  }
  host.innerHTML = items.map((item) => `
    <article class="item">
      <div class="grow">
        <h3>${escapeHtml(item.title || item.lesson || "Пункт")}</h3>
        <small>${escapeHtml(item.status || "")}${item.target ? " · " + escapeHtml(item.target) : ""}</small>
      </div>
      ${item.id && item.version ? `<button class="btn" type="button" data-change="${escapeHtml(item.id)}" data-version="${item.version}" data-act="${action}">${action === "add" ? "Добавить" : "Создать"}</button>
      <button class="btn" type="button" data-change="${escapeHtml(item.id)}" data-version="${item.version}" data-act="dismiss">Отмести</button>` : ""}
    </article>`).join("");
}

function showOutcomeDetail(item, note) {
  outcomePick = item;
  const box = document.getElementById("outcome-detail");
  box.hidden = false;
  document.getElementById("outcome-title").textContent = item.title || "Правка";
  const digest = item.digest || "";
  document.getElementById("outcome-sha").textContent = digest
    ? "sha256 " + digest + (item.base_sha ? " · было " + item.base_sha : "") + (item.after_sha ? " · станет " + item.after_sha : "")
    : "Сверки пока нет.";
  document.getElementById("outcome-diff").textContent = item.diff || "Текста правки нет.";
  document.getElementById("outcome-detail-status").textContent = note || "Файл ещё не записан.";
}

async function postOutcome(path, body) {
  return api(path, {
    method: "POST",
    headers: { "Content-Type": "application/json", "Idempotency-Key": newKey() },
    body: JSON.stringify(body),
  });
}

async function loadOutcome() {
  const statusBox = document.getElementById("outcome-status");
  statusBox.textContent = "Собираю итог…";
  document.getElementById("outcome-detail").hidden = true;
  outcomePick = null;
  outcomeApproval = null;
  try {
    const data = await api("/v1/learning/outcome");
    const body = data.data || {};
    outcomeRows(document.getElementById("outcome-studied"), (body.studied || []).map((item) => ({ title: item.title, status: item.status, lesson: item.lesson })), "");
    outcomeRows(document.getElementById("outcome-give"), body.give || [], "add");
    outcomeRows(document.getElementById("outcome-missing"), body.missing || [], "create");
    const locked = body.instructions || [];
    document.getElementById("outcome-locked").innerHTML = locked.length
      ? locked.map((item) => `<article class="item"><div class="grow"><h3>${escapeHtml(item.title || item.path || "Инструкция")}</h3><small>Только чтение. Этот файл я не меняю.</small></div></article>`).join("")
      : `<p class="muted">Глобальные инструкции в этом ответе не перечислены. Сам я их не меняю.</p>`;
    statusBox.textContent = data.summary || (body.written ? "Список что-то записал. Этого быть не должно." : "Список ничего не записал.");
  } catch (error) {
    outcomeRows(document.getElementById("outcome-studied"), [], "");
    outcomeRows(document.getElementById("outcome-give"), [], "add");
    outcomeRows(document.getElementById("outcome-missing"), [], "create");
    document.getElementById("outcome-locked").innerHTML = "";
    statusBox.textContent = error.message || "Итог обучения ядро не отдало.";
  }
}

document.getElementById("outcome").addEventListener("click", async (event) => {
  const button = event.target.closest("[data-act]");
  if (!button) return;
  const statusBox = document.getElementById("outcome-status");
  const body = { change_id: button.dataset.change, expected_version: Number(button.dataset.version) };
  const act = button.dataset.act;
  const path = act === "dismiss" ? "/v1/learning/dismiss" : act === "create" ? "/v1/learning/create" : "/v1/learning/add";
  statusBox.textContent = "Жду ответ ядра…";
  try {
    const result = await postOutcome(path, body);
    const item = result.data || {};
    if (act === "dismiss") {
      statusBox.textContent = result.summary || "Отместено. Файлы не менялись.";
      loadOutcome();
      return;
    }
    showOutcomeDetail(item, result.summary || "Правка показана. Файл не записан.");
    statusBox.textContent = result.summary || "Правка показана.";
  } catch (error) {
    statusBox.textContent = error.message;
  }
});

document.getElementById("outcome-telegram").onclick = async () => {
  const box = document.getElementById("outcome-detail-status");
  if (!outcomePick || !outcomePick.digest) {
    box.textContent = "Сначала открой правку кнопкой «Добавить» или «Создать».";
    return;
  }
  try {
    const result = await postOutcome("/v1/human-approval/challenge", {
      proposal_id: outcomePick.id,
      version: outcomePick.version,
      digest: outcomePick.digest,
    });
    outcomeApproval = result.data || result;
    box.textContent = "Запрос ушёл в привязанный Telegram. Подтверди там. Из этого окна файл не пишется.";
  } catch (error) {
    box.textContent = error.message;
  }
};

document.getElementById("outcome-apply").onclick = async () => {
  const box = document.getElementById("outcome-detail-status");
  if (!outcomePick) return;
  try {
    const result = await postOutcome("/v1/changes/" + encodeURIComponent(outcomePick.id) + "/apply", {
      expected_version: outcomePick.version,
      approval_id: outcomeApproval && outcomeApproval.challenge_id,
    });
    box.textContent = result.summary || "Ядро ответило.";
  } catch (error) {
    box.textContent = error.message;
  }
};

document.getElementById("outcome-rollback").onclick = async () => {
  const box = document.getElementById("outcome-detail-status");
  if (!outcomePick) return;
  try {
    const result = await postOutcome("/v1/change-executions/" + encodeURIComponent(outcomePick.id) + "/rollback", {
      expected_version: outcomePick.version,
      approval_ref: outcomeApproval && outcomeApproval.challenge_id,
    });
    box.textContent = result.summary || "Откат запрошен.";
  } catch (error) {
    box.textContent = error.message;
  }
};

// Course summary is glue over the existing human API, never an automatic model action.
let courseSummaryVersion = 0;
let courseSummarySourcesVersion = 0;
let courseSummaryBusy = false;
const courseSummaryUncertain = new Set();

function clearCourseSummary() {
  for (const id of ["course-summary-coverage", "course-summary-flags", "course-summary-text", "course-summary-refs"]) {
    const node = document.getElementById(id);
    node.textContent = "";
    node.hidden = true;
  }
  document.getElementById("course-summary-evidence").hidden = true;
}

function syncCourseSummaryButtons() {
  const source = document.getElementById("course-summary-source");
  const selected = !source.disabled && !!source.value;
  document.getElementById("course-summary-read").disabled = !selected || courseSummaryBusy;
  document.getElementById("course-summary-build").disabled = !selected || courseSummaryBusy ||
    courseSummaryUncertain.has(source.value) || !document.getElementById("course-summary-confirm").checked;
}

function resetCourseSummary() {
  ++courseSummaryVersion;
  clearCourseSummary();
  document.getElementById("course-summary-confirm").checked = false;
  const source = document.getElementById("course-summary-source").value;
  document.getElementById("course-summary-status").textContent = courseSummaryUncertain.has(source)
    ? "Предыдущая отправка ещё не подтверждена. Проверь сохранённый итог и запросы у поставщика; новая отправка здесь заблокирована."
    : source ? "Выбран весь источник курса. Покажи сохранённый итог без вызова модели или отдельно подтверди новый разбор."
    : "Выбери источник. Чтение сохранённого итога не вызывает модель.";
  syncCourseSummaryButtons();
}

async function loadCourseSummarySources() {
  const version = ++courseSummarySourcesVersion;
  const source = document.getElementById("course-summary-source");
  const previous = source.value;
  source.disabled = true;
  resetCourseSummary();
  const note = document.getElementById("course-summary-status");
  note.textContent = "Обновляю источники. Модель не вызывается…";
  try {
    const response = await api("/v1/courses");
    if (version !== courseSummarySourcesVersion) return;
    const courses = (response.data || {}).courses || [];
    source.textContent = "";
    const placeholder = document.createElement("option");
    placeholder.value = "";
    placeholder.textContent = courses.length ? "Выбери источник курса" : "Источников пока нет";
    source.appendChild(placeholder);
    for (const item of courses) {
      const option = document.createElement("option");
      option.value = item.id;
      option.textContent = item.title;
      source.appendChild(option);
    }
    source.value = courses.some(item => item.id === previous) ? previous : "";
    source.disabled = !courses.length;
    resetCourseSummary();
    if (!courses.length) note.textContent = "Источников пока нет. Добавь курс или отдельное занятие в «Обучении», затем обнови источники.";
  } catch (error) {
    if (version !== courseSummarySourcesVersion) return;
    source.textContent = "";
    source.value = "";
    source.disabled = true;
    clearCourseSummary();
    syncCourseSummaryButtons();
    note.textContent = explain(error) + " Список не подтверждён. Обнови источники; другой курс не выбран.";
  }
}

function renderCourseSummary(data, scope) {
  const coverage = data.lesson_coverage || (scope || {}).coverage || {};
  const count = key => Number.isInteger(coverage[key]) ? String(coverage[key]) : "не указано";
  const all = coverage.all_selected_understood === true ? "да" : coverage.all_selected_understood === false ? "нет" : "не указано";
  const coverageBox = document.getElementById("course-summary-coverage");
  coverageBox.textContent = `Уроков в составе: ${count("lessons")}. С сохранённым разбором: ${count("with_understanding")}. С полным покрытием разбора: ${count("complete_understanding")}. Все уроки покрыты: ${all}. Полнота относится к сохранённому материалу, а не к качеству понимания.`;
  coverageBox.hidden = false;
  const flag = value => value === false ? "false" : value === true ? "true" : "не указано";
  const flags = document.getElementById("course-summary-flags");
  flags.textContent = `Освоение (mastered): ${flag(data.mastered ?? coverage.mastered)}. Качество доказано (quality_proven): ${flag(data.quality_proven ?? coverage.quality_proven)}. Сохранённый результат (cached): ${flag(data.cached)}. Вызов модели в этом запросе (model_called): ${flag(data.model_called)}.`;
  flags.hidden = false;
  const labels = {not_found: "Сохранённого итога для текущего состава и прав пока нет", completed: "Разбор доступных материалов завершён — освоение не доказано", partial: "Разбор частичный", blocked: "Разбор не запущен", failed: "Разбор не завершён", running: "Разбор ещё не подтверждён"};
  document.getElementById("course-summary-status").textContent = (labels[data.status] || "Состояние разбора: " + String(data.status || "не указано")) +
    (data.reason ? ". Причина: " + data.reason : ".") +
    (courseSummaryUncertain.has(document.getElementById("course-summary-source").value)
      ? " Новая отправка здесь заблокирована до сверки предыдущей; чтение не повторяет вызов модели." : "");
  const text = document.getElementById("course-summary-text");
  // textContent is the existing safe text path: model/source strings are never HTML.
  text.textContent = typeof data.text === "string" ? data.text : "";
  text.hidden = !text.textContent;
  const refs = document.getElementById("course-summary-refs");
  refs.textContent = JSON.stringify({source_id: data.source_id || (scope || {}).source_id,
    lesson_ids: data.lesson_ids || (scope || {}).lesson_ids || [], lessons: (scope || {}).lessons || [],
    source_refs: data.source_refs || (scope || {}).source_refs || [],
    article_versions: data.article_versions || (scope || {}).article_versions || [],
    relations: data.relations || (scope || {}).relations || []}, null, 2);
  refs.hidden = false;
  document.getElementById("course-summary-evidence").hidden = false;
}

async function readCourseSummary() {
  const source = document.getElementById("course-summary-source");
  if (!source.value || source.disabled || courseSummaryBusy) return;
  const sourceId = source.value;
  const version = ++courseSummaryVersion;
  clearCourseSummary();
  document.getElementById("course-summary-status").textContent = "Читаю состав и сохранённый итог. Модель не вызывается…";
  try {
    const path = "/v1/courses/" + encodeURIComponent(sourceId);
    const [scopeResponse, summaryResponse] = await Promise.all([api(path + "/scope"), api(path + "/summary")]);
    if (version !== courseSummaryVersion || source.value !== sourceId || source.disabled) return;
    const scope = scopeResponse.data || {};
    const data = summaryResponse.data || {};
    if (scope.sha256 && data.scope_sha256 && scope.sha256 !== data.scope_sha256) {
      throw new Error("Состав или права изменились во время чтения. Обнови сохранённый итог; модель не вызывалась.");
    }
    // A cached summary may predate an ambiguous POST. Reading it is not proof
    // that that particular submission settled, so it must not unlock another POST.
    renderCourseSummary(data, scope);
    syncCourseSummaryButtons();
  } catch (error) {
    if (version !== courseSummaryVersion || source.value !== sourceId) return;
    clearCourseSummary();
    document.getElementById("course-summary-confirm").checked = false;
    syncCourseSummaryButtons();
    document.getElementById("course-summary-status").textContent = explain(error) + " Итог не показан. Проверь доступ и обнови чтение. Автоматической отправки модели нет.";
  }
}

document.getElementById("course-summary-source").onchange = resetCourseSummary;
document.getElementById("course-summary-confirm").onchange = syncCourseSummaryButtons;
document.getElementById("course-summary-sources-refresh").onclick = loadCourseSummarySources;
document.getElementById("course-summary-read").onclick = readCourseSummary;
document.getElementById("course-summary-build").onclick = async () => {
  const source = document.getElementById("course-summary-source");
  const confirm = document.getElementById("course-summary-confirm");
  if (!source.value || source.disabled || courseSummaryBusy || !confirm.checked || courseSummaryUncertain.has(source.value)) return;
  const sourceId = source.value;
  const version = ++courseSummaryVersion;
  courseSummaryBusy = true;
  confirm.checked = false;
  clearCourseSummary();
  syncCourseSummaryButtons();
  document.getElementById("course-summary-status").textContent = "Разбираю весь выбранный источник. Частей и вызовов может быть несколько; действуют отдельные права материалов и допуск модели. Автоматического повтора нет.";
  try {
    // Deliberately {}: webinar-lesson never silently narrows whole-course scope.
    const response = await postJson("/v1/courses/" + encodeURIComponent(sourceId) + "/summary", {});
    const data = response.data || {};
    if (data.status === "running") courseSummaryUncertain.add(sourceId);
    if (version !== courseSummaryVersion || source.value !== sourceId || source.disabled) return;
    renderCourseSummary(data);
  } catch (error) {
    // No auto-retry/new idempotency key after an ambiguous transport/server outcome.
    courseSummaryUncertain.add(sourceId);
    if (version !== courseSummaryVersion || source.value !== sourceId) return;
    clearCourseSummary();
    document.getElementById("course-summary-status").textContent = explain(error) + " Отправка не повторялась. Проверь сохранённый итог и запросы у поставщика; новая отправка здесь заблокирована. Разрешения меняй отдельно.";
  } finally {
    courseSummaryBusy = false;
    syncCourseSummaryButtons();
  }
};

const MONTHS = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября", "октября", "ноября", "декабря"];
const STATUS = {
  completed: "готово",
  failed: "не вышло",
  running: "идёт",
  queued: "в очереди",
  waiting_user: "ждёт тебя",
  blocked: "нужен инструмент",
  cancelled: "отменено",
};

const knowledgeState = { kind: "", scroll: 0 };

async function postJson(path, body, actor) {
  const headers = {
    "Content-Type": "application/json",
    "Idempotency-Key": newKey(),
  };
  return api(path, { method: "POST", headers, body: JSON.stringify(body) });
}

async function loadKnowledge() {
  const box = document.getElementById("knowledge-status");
  const list = document.getElementById("knowledge-list");
  const detail = document.getElementById("knowledge-detail");
  list.hidden = false;
  detail.hidden = true;
  box.textContent = "Загружаю записи…";
  const query = document.getElementById("search-q").value.trim();
  const kind = knowledgeState.kind ? "&kind=" + encodeURIComponent(knowledgeState.kind) : "";
  try {
    const data = await api("/v1/knowledge?q=" + encodeURIComponent(query) + kind);
    box.textContent = "";
    const articles = (data.data && data.data.articles) || [];
    if (!articles.length) {
      document.getElementById("hits").innerHTML = query
        ? `<p class="muted">Ничего не нашлось. Попробуй другое слово.</p>`
        : `<div class="item"><div class="grow"><h3>Записей пока нет</h3><small>Сначала сохрани материалы на главной.</small></div></div>`;
      return;
    }
    renderHits(articles);
  } catch (error) {
    box.textContent = error.message + " Можно повторить поиск.";
  }
}

document.getElementById("hits").onclick = (event) => {
  const button = event.target.closest("[data-article]");
  if (!button) return;
  openArticle(button.dataset.article);
};

async function openArticle(id) {
  knowledgeState.scroll = window.scrollY;
  const list = document.getElementById("knowledge-list");
  const detail = document.getElementById("knowledge-detail");
  list.hidden = true;
  detail.hidden = false;
  detail.innerHTML = `<p class="muted">Загружаю запись…</p>`;
  try {
    const data = await api("/v1/knowledge/" + encodeURIComponent(id));
    detail.innerHTML = articleDetail(data.data);
    bindArticle(data.data);
  } catch (error) {
    detail.innerHTML = `<button class="btn" type="button" id="knowledge-back">Назад</button><p class="warn">${escapeHtml(error.message)}</p>`;
    document.getElementById("knowledge-back").onclick = closeArticle;
  }
}

function closeArticle() {
  document.getElementById("knowledge-detail").hidden = true;
  document.getElementById("knowledge-list").hidden = false;
  window.scrollTo(0, knowledgeState.scroll);
}

function articleDetail(item) {
  const links = (item.links || []).map((link) =>
    `<button class="btn" type="button" data-article="${escapeHtml(link.id)}">${escapeHtml(link.kind_label)}: ${escapeHtml(link.title)}</button>`
  ).join(" ") || `<p class="muted">Связей с другими записями пока нет.</p>`;
  const levels = [
    `Источник: ${item.levels.source.title}`,
    item.levels.competency ? `Навык: ${item.levels.competency.title}` : "Навык из этой записи не собран",
    item.levels.proposal ? `Проект: ${item.levels.proposal.title}` : "Проекта по этой записи нет",
  ];
  const revision = item.revision_body
    ? `<div class="note section"><small>Твоё уточнение, версия ${item.revision_version}</small><p class="plain">${escapeHtml(item.revision_body)}</p></div>`
    : "";
  return `
    <button class="btn" type="button" id="knowledge-back">Назад</button>
    <h1>${escapeHtml(item.title)}</h1>
    <p class="muted">${escapeHtml(item.source_label)} · ${escapeHtml(item.kind_label)} · версия ${item.current_version}</p>
    <p>${escapeHtml((item.significance_labels || []).join(" · "))}</p>
    <p class="muted">${escapeHtml(item.uncertainty)}</p>
    <p>${escapeHtml(item.trust_note)}</p>
    <div class="panel section"><small>Как в материале</small><p class="plain">${escapeHtml(item.source_body || item.body)}</p></div>
    ${sourceDetails(item.source_refs)}
    ${revision}
    <div class="section"><h2>Связи</h2><div class="row">${links}</div></div>
    <div class="section"><h2>Пять уровней</h2><p>${levels.map(escapeHtml).join("<br>")}</p></div>
    <form class="stack section" id="revise-form">
      <label>Уточнить эту запись<br><textarea class="field full" id="revise-text" rows="3" placeholder="Как ты это понимаешь"></textarea></label>
      <button class="btn primary" type="submit">Сохранить уточнение</button>
      <small>Текст материала останется. Уточнение — отдельная версия.</small>
    </form>
    <p id="article-status" class="section" role="status"></p>
    <button class="btn" type="button" id="delete-article">Убрать из энциклопедии</button>
  `;
}

function bindArticle(item) {
  document.getElementById("knowledge-back").onclick = closeArticle;
  document.getElementById("knowledge-detail").querySelectorAll("[data-article]").forEach((button) => {
    button.onclick = () => openArticle(button.dataset.article);
  });
  document.getElementById("revise-form").onsubmit = async (event) => {
    event.preventDefault();
    const button = event.target.querySelector("button");
    button.disabled = true;
    const box = document.getElementById("article-status");
    try {
      await postJson("/v1/knowledge/" + item.id + "/revisions", {
        expected_version: item.current_version,
        body: document.getElementById("revise-text").value,
      });
      await openArticle(item.id);
    } catch (error) {
      box.textContent = error.message;
      button.disabled = false;
    }
  };
  document.getElementById("delete-article").onclick = async (event) => {
    const button = event.target;
    button.disabled = true;
    const box = document.getElementById("article-status");
    try {
      await postJson("/v1/knowledge/" + item.id + "/delete", { expected_version: item.current_version });
      box.textContent = "Запись скрыта.";
      closeArticle();
      loadKnowledge();
    } catch (error) {
      const confirmation = error.payload && error.payload.data && error.payload.data.confirmation;
      if (!confirmation) {
        box.textContent = error.message;
        button.disabled = false;
        return;
      }
      box.textContent = error.message;
      button.disabled = false;
      button.textContent = "Да, убрать";
      button.onclick = async () => {
        button.disabled = true;
        try {
          await postJson("/v1/knowledge/" + item.id + "/delete", {
            expected_version: item.current_version,
            confirmation,
          });
          closeArticle();
          loadKnowledge();
        } catch (second) {
          box.textContent = second.message;
          button.disabled = false;
        }
      };
    }
  };
}

async function loadSkills() {
  const box = document.getElementById("skill-status");
  document.getElementById("skill-list-wrap").hidden = false;
  document.getElementById("skill-detail").hidden = true;
  box.textContent = "Загружаю навыки…";
  try {
    const data = await api("/v1/competencies");
    box.textContent = "";
    const items = data.data.competencies || [];
    const host = document.getElementById("skill-list");
    if (!items.length) {
      host.innerHTML = `<div class="item"><div class="grow"><h3>Навыков пока нет</h3><small>Они появятся из уроков, где есть шаги.</small></div></div>`;
      return;
    }
    const groups = new Map();
    items.forEach((item) => {
      const key = item.lesson || "Урок";
      if (!groups.has(key)) groups.set(key, []);
      groups.get(key).push(item);
    });
    host.innerHTML = [...groups.entries()].map(([lesson, group]) => `
      <h2 class="section">${escapeHtml(lesson)}</h2>
      ${group.map(skillCard).join("")}
    `).join("");
  } catch (error) {
    box.textContent = error.message;
  }
}

function skillCard(item) {
  const action = item.status === "verified"
    ? `<button class="btn primary" type="button" data-skill="${escapeHtml(item.id)}" data-act="apply">Применить</button>`
    : `<button class="btn" type="button" data-skill="${escapeHtml(item.id)}" data-act="open">Подробнее</button>`;
  return `<article class="item"><span class="icon" aria-hidden="true">◈</span><div class="grow"><h3>${escapeHtml(item.title)}</h3><small>${escapeHtml(item.status_label)}</small><p>${escapeHtml(item.why)}</p></div>${action}</article>`;
}

document.getElementById("skill-list").onclick = (event) => {
  const button = event.target.closest("[data-skill]");
  if (!button) return;
  openSkill(button.dataset.skill, button.dataset.act === "apply");
};

async function openSkill(id, focusPractice) {
  const detail = document.getElementById("skill-detail");
  document.getElementById("skill-list-wrap").hidden = true;
  detail.hidden = false;
  detail.innerHTML = `<p class="muted">Загружаю навык…</p>`;
  try {
    const data = await api("/v1/competencies/" + encodeURIComponent(id));
    detail.innerHTML = skillDetail(data.data);
    bindSkill(data.data, focusPractice);
  } catch (error) {
    detail.innerHTML = `<button class="btn" type="button" id="skill-back">Назад</button><p class="warn">${escapeHtml(error.message)}</p>`;
    document.getElementById("skill-back").onclick = () => loadSkills();
  }
}

function skillDetail(item) {
  const steps = (item.steps || []).map((step, index) => `<li>${escapeHtml(step)}</li>`).join("");
  const scopeFields = [
    ["Критерии результата", item.criteria],
    ["Условия применения", item.conditions],
    ["Ограничения", item.limitations],
  ].map(([title, values]) => `<div class="panel section"><h2>${title}</h2>${values && values.length
    ? values.map((value) => `<div class="lesson-body">${window.marked && window.DOMPurify
      ? DOMPurify.sanitize(marked.parse(String(value), { async: false }), {
        USE_PROFILES: { html: true },
        FORBID_TAGS: ["img", "audio", "video", "source", "iframe", "object", "embed", "form", "style", "link"],
        FORBID_ATTR: ["src", "srcset", "style"],
      })
      : `<p>${escapeHtml(value)}</p>`}</div>`).join("")
    : `<p class="muted">В материале отдельно не выделены.</p>`}</div>`).join("");
  return `
    <button class="btn" type="button" id="skill-back">Назад</button>
    <h1>${escapeHtml(item.title)}</h1>
    <p class="muted">${escapeHtml(item.lesson)} · ${escapeHtml(item.status_label)}</p>
    <p>${escapeHtml(item.why)}</p>
    <div class="panel section"><h2>Порядок из материала</h2><ol>${steps}</ol></div>
    ${scopeFields}
    <div class="section"><h2>Доказательства</h2>${evidenceHtml(item.evidence)}</div>
    <p class="muted">Черновик навыка сохранён на этом компьютере и в другие программы не установлен.</p>
    <div class="row section">
      <button class="btn primary" type="button" id="start-practice">Применить</button>
    </div>
    <div id="practice-box" class="section"></div>
  `;
}

function evidenceHtml(evidence) {
  if (!evidence || !evidence.length) return `<p class="muted">Проверок пока нет.</p>`;
  return evidence.map((item) => `<p>Проверка сохранена. Отправка не делалась.</p>`).join("");
}

function bindSkill(item) {
  document.getElementById("skill-back").onclick = () => loadSkills();
  document.getElementById("start-practice").onclick = async (event) => {
    const button = event.target;
    button.disabled = true;
    const box = document.getElementById("practice-box");
    if (!item.card_method) {
      bindModelPractice(item, box);
      return;
    }
    box.innerHTML = `<p class="muted">Готовлю проверку…</p>`;
    try {
      const data = await postJson("/v1/practice", { competency_id: item.id, budget_id: "0", scope_id: "local" });
      box.innerHTML = practicePreview(data);
      const confirm = document.getElementById("confirm-practice");
      if (confirm) {
        confirm.onclick = async () => {
          confirm.disabled = true;
          try {
            const done = await postJson("/v1/practice/" + data.data.id + "/confirm", {
              nonce: data.data.confirmation,
              expected_version: data.data.version,
              scope_id: "local",
              budget_id: "0",
            });
            box.innerHTML = practiceResult(done.data);
            bindCompare(item.id);
            const again = document.getElementById("repeat-form");
            if (again) again.onsubmit = (repeatEvent) => repeatPractice(repeatEvent, item.id, box);
          } catch (error) {
            box.insertAdjacentHTML("beforeend", `<p class="warn">${escapeHtml(error.message)}</p>`);
            confirm.disabled = false;
          }
        };
      }
      const cancel = document.getElementById("cancel-practice");
      if (cancel) {
        cancel.onclick = async () => {
          cancel.disabled = true;
          await postJson("/v1/practice/" + data.data.id + "/cancel", { expected_version: data.data.version });
          box.innerHTML = `<p>Проверка отменена. Ничего не запускалось.</p>`;
        };
      }
    } catch (error) {
      box.innerHTML = `<p class="warn">${escapeHtml(error.message)}</p>`;
      button.disabled = false;
    }
  };
}

function bindModelPractice(item, box) {
  // Модельный шаг использует прежний диалог; эталон в его запрос не включается.
  let contextId = null;
  let savedId = null;
  box.innerHTML = `<div class="panel stack" style="display:grid;gap:12px;margin-bottom:90px">
    <h2>Практика с твоей моделью</h2>
    <p>Модель получит полный выбранный метод. Каждый шаг ниже — одно отдельное обращение в пределах разрешения из настроек. Внешние действия и выполнение кода не разрешаются.</p>
    <button class="btn" type="button" id="model-practice-generate">Предложить задачу · 1 запрос</button>
    <label>Условие задачи<br><textarea class="field full" id="model-practice-task" rows="6" placeholder="Можно написать свою задачу или попросить модель предложить её."></textarea></label>
    <label>Ожидаемый ответ<br><input class="field full" id="model-practice-expected" placeholder="Эталон из независимого расчёта или проверенного образца"></label>
    <p class="muted">Укажи эталон до выполнения. Модель его не увидит. Проверяется точное совпадение одного результата; качество сложной работы этим не подтверждается.</p>
    <label>Поправка к методу для этого разговора<br><textarea class="field full" id="model-practice-correction" rows="3" placeholder="После первого результата можно сохранить поправку и применить метод ещё раз."></textarea></label>
    <button class="btn primary" type="button" id="model-practice-apply">Выполнить и проверить · 1 запрос</button>
    <div id="model-practice-output" aria-live="polite" style="white-space:pre-wrap;overflow-wrap:anywhere"></div>
    <button class="btn" type="button" id="model-practice-conversation" hidden>Открыть разговор практики</button>
    <p class="muted">Ответы сохраняются в отдельном разговоре. Проверка не присваивает статус «Освоено». Никаких заказов, отправки сообщений или изменений других программ.</p>
  </div>`;
  const generate = document.getElementById("model-practice-generate");
  const apply = document.getElementById("model-practice-apply");
  const output = document.getElementById("model-practice-output");
  const task = document.getElementById("model-practice-task");
  const expected = document.getElementById("model-practice-expected");
  const correction = document.getElementById("model-practice-correction");
  const conversation = document.getElementById("model-practice-conversation");
  conversation.onclick = () => {
    if (!contextId) return;
    activeDialogueContext = contextId;
    show("chat");
  };
  const ensureContext = async () => {
    if (!contextId) {
      const created = await postJson("/v1/contexts", { title: "Практика: " + item.title, source_refs: [] });
      if (!created.context_id) throw new Error("Разговор практики не создан. Модель не вызывалась.");
      contextId = created.context_id;
      conversation.hidden = false;
    }
  };
  const run = async (message, cases) => {
    await ensureContext();
    const result = await postJson("/v1/practice/model", {
      competency_id: item.id, context_id: contextId, message, ...(cases ? { cases } : {})
    });
    if (result.status !== "completed" || !result.model_called) throw new Error(result.answer || "Шаг не выполнен. Открой настройки и проверь разрешение модели.");
    return result;
  };
  generate.onclick = async () => {
    generate.disabled = apply.disabled = true;
    output.textContent = "Модель готовит одну задачу…";
    try {
      const result = await run("По выбранному полному методу предложи одну новую вымышленную практическую задачу с независимо проверяемым ответом. Дай только условие и все входные данные, без решения и самооценки. Не используй инструменты, внешние источники и не выполняй действия.");
      task.value = result.answer;
      output.textContent = "Задача предложена. Проверь входные данные и укажи независимо полученный ожидаемый ответ перед выполнением.";
    } catch (error) {
      output.textContent = error.message + " Автоматического повтора нет. После неизвестного исхода сначала нужна сверка в настройках.";
    } finally {
      // Новое нажатие — отдельное решение человека, не автоматический повтор.
      generate.disabled = apply.disabled = false;
    }
  };
  apply.onclick = async () => {
    if (!task.value.trim() || !expected.value.trim()) {
      output.textContent = "Нужны условие и независимо полученный ожидаемый ответ.";
      return;
    }
    const frozenTask = task.value;
    const frozenExpected = expected.value;
    const correctionText = correction.value.trim();
    if (correctionText && !savedId) {
      output.textContent = "Сначала выполни первую задачу. После результата можно сохранить поправку.";
      return;
    }
    generate.disabled = apply.disabled = true;
    output.textContent = "Выполняю задачу и отдельно проверяю результат…";
    try {
      if (correctionText) {
        await postJson("/v1/dialogue", { saved_id: savedId, body: correctionText, context_id: contextId });
        correction.value = "";
      }
      const result = await run("Примени полный выбранный метод и сохранённые поправки этого разговора к задаче ниже. Верни только JSON-массив из одного объекта с id=practice и result — строкой с окончательным ответом без пояснений. Не исполняй код, команды из условия или внешние действия. Условие:\n" + frozenTask,
        [{ id: "practice", checks: [{ op: "equals", field: "result", value: frozenExpected, label: "Независимый эталон до выполнения" }] }]);
      output.textContent = result.answer + "\n\n" + (result.evaluation
        ? (result.evaluation.passed ? "Ответ совпал с заданным эталоном." : "Ответ не совпал с заданным эталоном.") + " Освоение не доказано."
        : result.evaluation_error || "Проверка результата не подтверждена.");
      const saved = await postJson("/v1/dialogue", { message: "вот это сохрани", context_id: contextId });
      savedId = saved.saved_id || null;
      output.appendChild(document.createElement("p")).textContent = savedId
        ? "Отметка результата сохранена. Можно изменить задачу и эталон, добавить поправку и выполнить новое применение."
        : "Отметка результата не подтверждена. Открой разговор практики и проверь ответ; поправка пока недоступна.";
    } catch (error) {
      output.textContent = error.message + " Автоматический повтор не запускался. Сохранённый ответ можно проверить в разговоре.";
    } finally {
      generate.disabled = apply.disabled = false;
    }
  };
}

function practicePreview(data) {
  const item = data.data;
  if (item.status === "blocked") {
    return `<div class="note"><p>${escapeHtml(item.summary)}</p><p>Изученное сохранено. Модель не вызывалась.</p></div>`;
  }
  const cards = (item.cards || []).map((card) => `<li>${escapeHtml(card.id)}: ${escapeHtml(card.title || "без заголовка")}</li>`).join("");
  return `
    <div class="panel stack">
      <h2>Что произойдёт</h2>
      <p>${escapeHtml(item.exercise)}</p>
      <ul>${cards}</ul>
      <div class="row">
        <button class="btn primary" type="button" id="confirm-practice">Проверить на этом компьютере</button>
        <button class="btn" type="button" id="cancel-practice">Не сейчас</button>
      </div>
    </div>`;
}

function practiceResult(item) {
  const runs = (item.result && item.result.runs) || [];
  const blocks = runs.map((run) => {
    const lines = run.cards.map((card) => `<li>${escapeHtml(card.id)} — ${escapeHtml(card.status)}. ${card.checks.map((check) => escapeHtml(check.detail)).join("; ")}</li>`).join("");
    const title = run.after_correction ? "После исправления все проверки заново" : "Первая проверка";
    return `<h3>${title}</h3><ul>${lines}</ul>`;
  }).join("");
  return `<div class="panel stack">${blocks}<p>${escapeHtml(item.summary)}</p><p class="muted">Никуда не отправлено.</p>
    <button class="btn" type="button" id="start-compare">Сравнить с навыком и без</button>
    <div id="compare-box"></div>
    <form id="repeat-form" class="stack">
      <p>Если исправили карточку, повтори все проверки. Источник не дописывается.</p>
      <input class="field" id="fix-id" placeholder="Буква карточки" aria-label="Буква карточки">
      <input class="field" id="fix-title" placeholder="Новый заголовок" aria-label="Новый заголовок">
      <input class="field" id="fix-thesis" placeholder="Один тезис" aria-label="Один тезис">
      <button class="btn" type="submit">Повторить все проверки</button>
    </form></div>`;
}

function bindCompare(competencyId) {
  const button = document.getElementById("start-compare");
  if (!button) return;
  button.onclick = async () => {
    button.disabled = true;
    const host = document.getElementById("compare-box");
    host.innerHTML = `<p class="muted">Готовлю сравнение…</p>`;
    try {
      const data = await postJson("/v1/qualifications", { competency_id: competencyId });
      if (!data.data.confirmation) {
        host.innerHTML = `<p>${escapeHtml(data.summary)}</p>`;
        button.disabled = false;
        return;
      }
      const names = (data.data.tasks || []).map((task) => escapeHtml(task.title)).join(", ");
      host.innerHTML = `<p>${escapeHtml(data.summary)}</p><p>Новые карточки: ${names}.</p><button class="btn primary" type="button" id="confirm-compare">Запустить два обращения</button>`;
      document.getElementById("confirm-compare").onclick = async (event) => {
        event.target.disabled = true;
        try {
          const done = await postJson("/v1/qualifications/" + data.data.id + "/confirm", {
            nonce: data.data.confirmation,
            expected_version: data.data.version,
          });
          host.innerHTML = `<p>${escapeHtml(done.summary)}</p>`;
        } catch (error) {
          host.innerHTML = `<p class="warn">${escapeHtml(error.message)}</p>`;
        }
      };
    } catch (error) {
      host.innerHTML = `<p class="warn">${escapeHtml(error.message)}</p>`;
      button.disabled = false;
    }
  };
}

async function repeatPractice(event, competencyId, box) {
  event.preventDefault();
  const id = document.getElementById("fix-id").value.trim();
  const title = document.getElementById("fix-title").value.trim();
  const thesis = document.getElementById("fix-thesis").value.trim();
  if (!id || !title || !thesis) return;
  box.insertAdjacentHTML("beforeend", `<p class="muted">Готовлю повтор. Источник не дописываю.</p>`);
  try {
    const data = await postJson("/v1/practice", {
      competency_id: competencyId,
      budget_id: "0",
      correction: { id, title, theses: [thesis] },
    });
    const done = await postJson("/v1/practice/" + data.data.id + "/confirm", {
      nonce: data.data.confirmation,
      expected_version: data.data.version,
      scope_id: "local",
      budget_id: "0",
    });
    box.innerHTML = practiceResult(done.data);
  } catch (error) {
    box.insertAdjacentHTML("beforeend", `<p class="warn">${escapeHtml(error.message)}</p>`);
  }
}

async function loadDevelopment() {
  const box = document.getElementById("proposal-status");
  document.getElementById("proposal-list-wrap").hidden = false;
  document.getElementById("proposal-detail").hidden = true;
  box.textContent = "Загружаю проекты…";
  try {
    const data = await api("/v1/proposals");
    box.textContent = "";
    renderProgress(data.data.progress);
    const items = data.data.proposals || [];
    const host = document.getElementById("proposal-list");
    if (!items.length) {
      host.innerHTML = `<div class="item"><div class="grow"><h3>Проектов пока нет</h3><small>Когда в материале будет законченный метод, здесь появится черновик. Сам он ничего не меняет.</small></div></div>`;
      return;
    }
    host.innerHTML = items.map((item) => `
      <article class="item">
        <div class="grow"><h3>${escapeHtml(item.title)}</h3><small>${escapeHtml(item.status_label)} · редакция ${item.version}</small><p>${escapeHtml(item.target)}</p></div>
        <button class="btn" type="button" data-proposal="${escapeHtml(item.id)}">Изучить изменения</button>
      </article>`).join("");
  } catch (error) {
    box.textContent = error.message;
  }
}

function renderProgress(progress) {
  const host = document.getElementById("progress-box");
  if (!progress) {
    host.innerHTML = "";
    return;
  }
  const counts = progress.competencies || {};
  const labels = [
    ["theory", "Изучено"],
    ["practice_ready", "Готово к практике"],
    ["in_progress", "Осваивается"],
    ["partial", "Частично"],
    ["verified", "Освоено"],
    ["not_confirmed", "Не подтверждено"],
    ["blocked", "Нужен инструмент"],
  ];
  const parts = labels.filter(([key]) => counts[key]).map(([key, label]) => `${label}: ${counts[key]}`);
  host.innerHTML = `<div class="panel"><h2>Как идёт освоение</h2><p>${parts.length ? escapeHtml(parts.join(" · ")) : "Записей по навыкам пока нет."}</p><p class="muted">${escapeHtml(progress.note || "")}</p></div>`;
}

document.getElementById("proposal-list").onclick = (event) => {
  const button = event.target.closest("[data-proposal]");
  if (!button) return;
  openProposal(button.dataset.proposal);
};

async function openProposal(id) {
  const detail = document.getElementById("proposal-detail");
  document.getElementById("proposal-list-wrap").hidden = true;
  detail.hidden = false;
  detail.innerHTML = `<p class="muted">Загружаю проект…</p>`;
  try {
    const data = await api("/v1/proposals/" + encodeURIComponent(id));
    detail.innerHTML = proposalDetail(data.data);
    bindProposal(data.data);
  } catch (error) {
    detail.innerHTML = `<button class="btn" type="button" id="proposal-back">Назад</button><p class="warn">${escapeHtml(error.message)}</p>`;
    document.getElementById("proposal-back").onclick = () => loadDevelopment();
  }
}

function proposalDetail(item) {
  const messages = (item.messages || []).map((message) => `<p>${escapeHtml(message)}</p>`).join("") || `<p class="muted">Обсуждения пока нет.</p>`;
  const actions = item.status === "pending" ? `
    <div class="row">
      <button class="btn" type="button" id="proposal-discuss">Обсудить</button>
      <button class="btn" type="button" id="proposal-defer">Отложить</button>
      <button class="btn" type="button" id="proposal-reject">Отклонить</button>
    </div>` : "";
  return `
    <button class="btn" type="button" id="proposal-back">Назад</button>
    <div class="two">
      <div class="panel stack">
        <div class="row between"><small>РЕДАКЦИЯ ${item.version}</small><span class="tag">${escapeHtml(item.status_label)}</span></div>
        <h2>${escapeHtml(item.title)}</h2>
        <p>${escapeHtml(item.rationale)}</p>
        <div class="divider"></div>
        <h3>Что изменится</h3>
        <pre class="plain">${escapeHtml(item.diff)}</pre>
        ${actions}
        <div id="discuss-box" hidden>
          <textarea class="field full" id="discuss-text" rows="3" placeholder="Твоя реплика"></textarea>
          <div class="row">
            <button class="btn" type="button" id="discuss-send">Сохранить реплику</button>
            <button class="btn" type="button" id="discuss-model">Спросить модель</button>
          </div>
          <small>Модель вызывается только по второй кнопке и только если в настройках есть твой ключ. Проект от этого не применяется.</small>
        </div>
        <div class="section"><h3>Обсуждение</h3>${messages}</div>
      </div>
      <div class="panel stack">
        <h2>Основания и проверка</h2>
        <p><small>Источник</small><br>${(item.sources || []).map(escapeHtml).join("<br>")}</p>
        <p><small>Стоимость</small><br>${escapeHtml(item.budget)}. ${escapeHtml(item.uncertainty)}</p>
        <p><small>Проверка</small><br>${(item.tests || []).map(escapeHtml).join("<br>")}</p>
        <p><small>Откат</small><br>${escapeHtml(item.rollback)}</p>
        <div class="divider"></div>
        ${item.status === "pending" ? `<button class="btn primary" type="button" id="proposal-approve">Рассмотреть одобрение</button><small>Одобрение относится к этой редакции и само ничего не применяет.</small>` : `<p>${escapeHtml(item.execution_summary || "Применения не было.")}</p>`}
        ${item.approval_id && item.status === "approved" ? `<div class="row"><button class="btn" type="button" id="proposal-revoke">Отозвать одобрение</button><button class="btn" type="button" id="proposal-rollback">Откатить</button></div>` : ""}
        <p id="proposal-action-status" role="status"></p>
      </div>
    </div>`;
}

function bindProposal(item) {
  document.getElementById("proposal-back").onclick = () => loadDevelopment();
  const box = document.getElementById("proposal-action-status");
  const button = (id) => document.getElementById(id);
  if (button("proposal-discuss")) {
    button("proposal-discuss").onclick = () => {
      document.getElementById("discuss-box").hidden = false;
    };
    const sendDiscuss = async (event, useModel) => {
      event.target.disabled = true;
      try {
        await postJson("/v1/proposals/" + item.id + "/discuss", {
          expected_version: item.version,
          message: document.getElementById("discuss-text").value,
          use_model: useModel,
        });
        openProposal(item.id);
      } catch (error) {
        box.textContent = error.message;
        event.target.disabled = false;
      }
    };
    button("discuss-send").onclick = (event) => sendDiscuss(event, false);
    button("discuss-model").onclick = (event) => sendDiscuss(event, true);
  }
  if (button("proposal-revoke")) {
    button("proposal-revoke").onclick = async () => {
      try {
        await postJson("/v1/human-approval/" + item.approval_id + "/revoke", { expected_version: item.approval_version });
        openProposal(item.id);
      } catch (error) {
        box.textContent = error.message;
      }
    };
  }
  if (button("proposal-rollback")) {
    button("proposal-rollback").onclick = async () => {
      try {
        await postJson("/v1/executions/" + item.execution_id + "/rollback", {
          expected_version: item.execution_version,
          approval_ref: item.approval_id,
        });
        box.textContent = "Откат выполнен.";
      } catch (error) {
        box.textContent = error.message;
      }
    };
  }
  if (button("proposal-defer")) {
    button("proposal-defer").onclick = () => proposalMove(item, "defer", box);
  }
  if (button("proposal-reject")) {
    button("proposal-reject").onclick = () => proposalMove(item, "reject", box);
  }
  if (button("proposal-approve")) {
    button("proposal-approve").onclick = () => startApproval(item, box);
  }
}

async function proposalMove(item, action, box) {
  box.textContent = "Записываю решение…";
  try {
    await postJson("/v1/proposals/" + item.id + "/" + action, { expected_version: item.version });
    openProposal(item.id);
  } catch (error) {
    box.textContent = error.message;
  }
}

async function startApproval(item, box) {
  box.textContent = "Готовлю подтверждение этой редакции…";
  try {
    const challenge = await postJson("/v1/human-approval/challenge", {
      proposal_id: item.id,
      version: item.version,
      digest: item.digest,
    });
    const token = challenge.data;
    box.innerHTML = `<p>Одобряется только эта редакция. Сверка ${escapeHtml(token.digest.slice(0, 12))}. После подтверждения файлы не изменятся: применить проект отсюда нельзя.</p><button class="btn primary" type="button" id="approval-confirm">Подтвердить эту редакцию</button>`;
    document.getElementById("approval-confirm").onclick = async (event) => {
      event.target.disabled = true;
      try {
        await postJson("/v1/human-approval/confirm", {
          challenge_id: token.challenge_id,
          nonce: token.nonce,
          version: token.version,
          digest: token.digest,
          scope_id: "local",
          budget_id: "0",
        });
        openProposal(item.id);
      } catch (error) {
        box.textContent = error.message;
      }
    };
  } catch (error) {
    box.textContent = error.message;
  }
}

function formatWhen(value) {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "";
  const hours = String(date.getHours()).padStart(2, "0");
  const minutes = String(date.getMinutes()).padStart(2, "0");
  return `${date.getDate()} ${MONTHS[date.getMonth()]}, ${hours}:${minutes}`;
}

function formatStatus(value) {
  return STATUS[value] || value;
}

function escapeHtml(value) {
  return String(value || "").replace(/[&<>"']/g, (char) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[char]));
}

let voiceState = null;
let voiceRec = null;
let voiceArm = null;
let voiceMode = "";
let voiceLock = false;
let voiceSession = 0;

function voiceNote(text) {
  const note = document.getElementById("voice-note");
  const settings = document.getElementById("voice-settings-note");
  const home = document.getElementById("home");
  const homeStatus = document.getElementById("home-status");
  if (note) note.textContent = text || "";
  if (settings && text) settings.textContent = text;
  if (homeStatus && home && !home.hidden && text) homeStatus.textContent = text;
}

function paintVoice(data) {
  voiceState = data;
  document.querySelectorAll(".mic").forEach((button) => {
    const on = !!(voiceRec || data.listening);
    button.classList.toggle("listening", on);
    button.textContent = on ? "Стоп" : "Говорить";
    button.setAttribute("aria-pressed", on ? "true" : "false");
  });
  const mic = document.getElementById("voice-mic-switch");
  const quiet = document.getElementById("voice-quiet");
  const tts = document.getElementById("voice-tts");
  const call = document.getElementById("voice-call");
  const priv = document.getElementById("voice-private");
  if (mic) mic.textContent = data.mic_enabled ? "Выключить микрофон" : "Включить микрофон";
  if (quiet) quiet.textContent = data.quiet ? "Тихий режим включён" : "Тихий режим";
  if (tts) tts.textContent = data.tts_enabled ? "Не говорить вслух" : "Отвечать голосом";
  if (call) call.textContent = data.conference_mic === "open" ? "Созвон закончился" : "Я на созвоне";
  if (priv) priv.textContent = data.isolation_confirmed ? "Говорю только сюда" : "Говорю только сюда";
  const settings = document.getElementById("voice-settings-note");
  if (settings) {
    const progress = data.download && data.download.message ? data.download.message : "";
    settings.textContent = [data.note, progress].filter(Boolean).join(" ");
  }
}

async function loadVoice() {
  try {
    paintVoice(await api("/v1/voice"));
  } catch (error) {
    voiceNote(error.message);
  }
}

async function patchVoice(body) {
  const payload = Object.assign({ expected_version: voiceState ? voiceState.version : undefined }, body);
  const data = await api("/v1/voice", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  paintVoice(data);
  if (data.note) voiceNote(data.note);
  return data;
}

function sourceDetails(refs) {
  if (!Array.isArray(refs) || !refs.length) return "";
  const entries = refs.map((ref) => {
    const source = escapeHtml(ref.source || "Источник не указан");
    const version = ref.sha256 ? `<small>Версия материала (SHA256): ${escapeHtml(ref.sha256)}</small>` : "";
    return `<li><span class="plain">${source}</span>${version ? "<br>" + version : ""}</li>`;
  }).join("");
  return `<details class="section"><summary>Источники (${refs.length})</summary><ul>${entries}</ul></details>`;
}

function showFix(result) {
  const box = document.getElementById("voice-fix");
  if (!box || !result || !result.saved_id) return;
  const alternatives = result.alternatives || [];
  const conversation = activeDialogueContext;
  box.hidden = false;
  box.innerHTML = `
    <p>Если имелось в виду другое, поправь текст.</p>
    <textarea class="field full" id="fix-body" aria-label="Что сохранить"></textarea>
    <div class="row">
      <button class="btn primary" type="button" id="fix-yes">Да, это</button>
      <button class="btn" type="button" id="fix-save">Сохранить поправку</button>
      ${alternatives.map((item, index) => `<button class="btn" type="button" data-alt="${index}">Сохранить: ${escapeHtml(item.label || "другое")}</button>`).join("")}
    </div>`;
  box.querySelector("#fix-body").value = result.preview || "";
  box.querySelector("#fix-yes").onclick = () => sendFix({ confirm: true, saved_id: result.saved_id, context_id: conversation });
  box.querySelector("#fix-save").onclick = () => sendFix({ saved_id: result.saved_id, body: box.querySelector("#fix-body").value, context_id: conversation });
  box.querySelectorAll("[data-alt]").forEach((button) => {
    button.onclick = () => {
      const item = alternatives[Number(button.dataset.alt)];
      if (item) sendFix({ saved_id: result.saved_id, body: item.text || "", context_id: conversation });
    };
  });
}

async function sendFix(body) {
  const box = document.getElementById("voice-fix");
  try {
    const result = await api("/v1/knowledge/save", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    if (box) box.hidden = true;
    voiceNote(result.summary || "Сохранил.");
    await loadTurns();
  } catch (error) {
    voiceNote(error.message);
  }
}

function floatTo16k(chunks, rate) {
  let total = 0;
  chunks.forEach((chunk) => { total += chunk.length; });
  const joined = new Float32Array(total);
  let offset = 0;
  chunks.forEach((chunk) => { joined.set(chunk, offset); offset += chunk.length; });
  if (!rate || rate === 16000) return joined;
  const outLen = Math.max(1, Math.round(joined.length * 16000 / rate));
  const out = new Float32Array(outLen);
  const scale = rate / 16000;
  for (let i = 0; i < outLen; i += 1) {
    const pos = i * scale;
    const left = Math.min(joined.length - 1, Math.floor(pos));
    const right = Math.min(joined.length - 1, left + 1);
    const mix = pos - left;
    out[i] = joined[left] * (1 - mix) + joined[right] * mix;
  }
  return out;
}

function wavBase64(samples) {
  const buffer = new ArrayBuffer(44 + samples.length * 2);
  const view = new DataView(buffer);
  const write = (pos, text) => { for (let i = 0; i < text.length; i += 1) view.setUint8(pos + i, text.charCodeAt(i)); };
  write(0, "RIFF");
  view.setUint32(4, 36 + samples.length * 2, true);
  write(8, "WAVE");
  write(12, "fmt ");
  view.setUint32(16, 16, true);
  view.setUint16(20, 1, true);
  view.setUint16(22, 1, true);
  view.setUint32(24, 16000, true);
  view.setUint32(28, 32000, true);
  view.setUint16(32, 2, true);
  view.setUint16(34, 16, true);
  write(36, "data");
  view.setUint32(40, samples.length * 2, true);
  let pos = 44;
  for (let i = 0; i < samples.length; i += 1) {
    const sample = Math.max(-1, Math.min(1, samples[i] || 0));
    view.setInt16(pos, sample < 0 ? sample * 0x8000 : sample * 0x7fff, true);
    pos += 2;
  }
  const bytes = new Uint8Array(buffer);
  let binary = "";
  for (let i = 0; i < bytes.length; i += 0x8000) {
    binary += String.fromCharCode.apply(null, bytes.subarray(i, i + 0x8000));
  }
  return btoa(binary);
}

async function beginMic() {
  if (voiceLock || voiceRec) return;
  voiceLock = true;
  const session = ++voiceSession;
  try {
    await openMic(session);
  } finally {
    voiceLock = false;
  }
}

async function openMic(session) {
  if (!voiceState) await loadVoice();
  if (session !== voiceSession) return;
  if (voiceState && !voiceState.can_listen) {
    voiceNote(voiceState.note || "Сейчас я не слушаю. Напиши текстом.");
    return;
  }
  if (voiceState && !voiceState.model_ready) {
    voiceNote("В первый раз скачиваю распознавание речи, около 23 МБ. Интернет нужен только для этого.");
  }
  let stream;
  try {
    stream = await navigator.mediaDevices.getUserMedia({ audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true } });
  } catch (error) {
    voiceNote("Нет доступа к микрофону. Разреши его в системе или напиши текстом.");
    return;
  }
  if (session !== voiceSession) {
    stream.getTracks().forEach((track) => track.stop());
    return;
  }
  try {
    await patchVoice({ listening: true });
  } catch (error) {
    stream.getTracks().forEach((track) => track.stop());
    voiceNote(error.message);
    return;
  }
  if (session !== voiceSession || (voiceState && !voiceState.can_listen)) {
    stream.getTracks().forEach((track) => track.stop());
    if (voiceState && !voiceState.can_listen) voiceNote(voiceState.note || "Сейчас я не слушаю. Напиши текстом.");
    return;
  }
  const ctx = new AudioContext();
  const source = ctx.createMediaStreamSource(stream);
  const proc = ctx.createScriptProcessor(4096, 1, 1);
  const mute = ctx.createGain();
  mute.gain.value = 0;
  const chunks = [];
  const maxSamples = ctx.sampleRate * 60;
  let total = 0;
  proc.onaudioprocess = (event) => {
    if (total >= maxSamples) return;
    const data = event.inputBuffer.getChannelData(0);
    total += data.length;
    chunks.push(new Float32Array(data));
  };
  source.connect(proc);
  proc.connect(mute);
  mute.connect(ctx.destination);
  voiceRec = { stream, ctx, proc, chunks, rate: ctx.sampleRate };
  if (voiceState) paintVoice(voiceState);
}

async function endMic() {
  voiceSession += 1;
  const rec = voiceRec;
  voiceRec = null;
  if (voiceState) paintVoice(voiceState);
  if (!rec) return;
  rec.proc.disconnect();
  rec.stream.getTracks().forEach((track) => track.stop());
  try { await patchVoice({ listening: false }); } catch (error) {}
  const samples = floatTo16k(rec.chunks, rec.rate);
  try { await rec.ctx.close(); } catch (error) {}
  voiceNote("Распознаю речь на этом компьютере.");
  const progressTimer = setInterval(() => {
    api("/v1/voice").then((data) => {
      if (data.download && data.download.message) voiceNote(data.download.message);
    }).catch(() => {});
  }, 700);
  try {
    const result = await api("/v1/voice/utterance", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        audio_base64: wavBase64(samples),
        context_id: activeDialogueContext,
        stream: "owner_mic",
        selection: selectedText(),
        expected_version: voiceState ? voiceState.version : undefined,
      }),
    });
    if (result.version && voiceState) voiceState.version = result.version;
    voiceNote(result.summary || result.note || result.text || "");
    if (result.text || result.answer || result.summary) {
      show("chat");
      await loadTurns();
      if (result.needs_choice) showFix(result);
    }
    await loadVoice();
  } catch (error) {
    voiceNote(error.message);
    await loadVoice();
  } finally {
    clearInterval(progressTimer);
  }
}

document.querySelectorAll(".mic").forEach((button) => {
  button.addEventListener("pointerdown", (event) => {
    if (event.button !== 0) return;
    try { button.setPointerCapture(event.pointerId); } catch (error) {}
    voiceArm = setTimeout(() => {
      voiceArm = null;
      voiceMode = "hold";
      beginMic();
    }, 250);
  });
  button.addEventListener("pointerup", () => {
    if (voiceArm) {
      clearTimeout(voiceArm);
      voiceArm = null;
      voiceMode = "toggle";
      if (voiceRec) endMic();
      else beginMic();
      return;
    }
    if (voiceMode === "hold") endMic();
  });
});

document.getElementById("voice-interrupt").onclick = async () => {
  try {
    const result = await api("/v1/voice/interrupt", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ expected_version: voiceState ? voiceState.version : undefined }),
    });
    paintVoice(result);
    voiceNote(result.summary || "");
  } catch (error) {
    voiceNote(error.message);
  }
};

document.getElementById("voice-mic-switch").onclick = () => patchVoice({ mic_enabled: !(voiceState && voiceState.mic_enabled) }).catch((error) => voiceNote(error.message));
document.getElementById("voice-private").onclick = () => patchVoice({ isolation_confirmed: true, conference_mic: "unknown" }).catch((error) => voiceNote(error.message));
document.getElementById("voice-call").onclick = () => {
  const open = voiceState && voiceState.conference_mic === "open";
  patchVoice({ conference_mic: open ? "closed" : "open" }).catch((error) => voiceNote(error.message));
};
document.getElementById("voice-quiet").onclick = () => patchVoice({ quiet: !(voiceState && voiceState.quiet) }).catch((error) => voiceNote(error.message));
document.getElementById("voice-tts").onclick = () => patchVoice({ tts_enabled: !(voiceState && voiceState.tts_enabled) }).catch((error) => voiceNote(error.message));

async function loadTurns() {
  const selected = activeDialogueContext;
  const version = ++dialogueLoadVersion;
  const [data, saved] = await Promise.all([
    api("/v1/dialogue?context_id=" + encodeURIComponent(selected)),
    api("/v1/contexts"),
  ]);
  if (version !== dialogueLoadVersion || selected !== activeDialogueContext) return;
  const picker = document.getElementById("dialogue-context");
  if (picker) {
    const contexts = saved.contexts || [];
    picker.innerHTML = contexts.map((item, index) => {
      const title = item.id === "default" ? item.title : `${item.title} (${index})`;
      return `<option value="${escapeHtml(item.id)}">${escapeHtml(title)} · ${Number(item.turn_count) || 0}</option>`;
    }).join("");
    picker.value = selected;
  }
  const box = document.getElementById("turns");
  if (!data.turns.length) {
    box.innerHTML = `<p class="muted">Пока пусто.</p>`;
  } else {
    box.innerHTML = data.turns.map((turn) => {
      const klass = turn.role === "user" ? "bubble" : "reply";
      const who = turn.role === "user" ? "Ты" : "Ученик";
      const blocked = turn.source_blocked ? ' class="warn"' : "";
      return `<div class="${klass}"><small>${who}</small><p${blocked}>${escapeHtml(turn.body)}</p>${sourceDetails(turn.sources)}</div>`;
    }).join("");
  }
  document.getElementById("voice-fix").hidden = true;
  if (data.pending) showFix(data.pending);
  // Последний ответ открывается над строкой ввода, а не прячется под ней.
  const scroller = box.closest("main");
  if (scroller) scroller.scrollTop = scroller.scrollHeight;
}

const dialoguePicker = document.getElementById("dialogue-context");
if (dialoguePicker) {
  dialoguePicker.onchange = async () => {
    activeDialogueContext = dialoguePicker.value || "default";
    document.getElementById("turns").textContent = "Открываю разговор…";
    document.getElementById("voice-fix").hidden = true;
    await loadTurns().catch((error) => banner(explain(error)));
  };
}

let wizardNumber = 1;
const wizardTitles = ["", "Знакомство с Учеником", "Свой ключ", "Разрешения", "Как отвечать", "Необязательные программы", "Можно начинать"];

function placeWhere() {
  const section = document.getElementById(currentPage);
  const title = section && [...section.querySelectorAll("h1")].find((node) => !node.closest("[hidden]"));
  const where = document.getElementById("where");
  if (where) where.textContent = title ? title.textContent : "Главная";
}

function wizardOpen() {
  const wizard = document.getElementById("wizard");
  return Boolean(wizard && !wizard.hidden);
}

function paintStepBar() {
  const back = document.getElementById("wizard-back");
  const next = document.getElementById("wizard-go");
  const skip = document.getElementById("wizard-skip");
  if (!back || !next || !skip) return;
  if (wizardOpen()) {
    skip.hidden = wizardNumber !== 5;
    back.disabled = wizardNumber <= 1;
    next.disabled = false;
    next.textContent = wizardNumber === 6 ? "Начать" : "Дальше";
    return;
  }
  skip.hidden = true;
  const index = trail.indexOf(currentPage);
  back.disabled = index === 0;
  next.disabled = false;
  next.textContent = index >= trail.length - 1 ? "На главную" : "Дальше";
}

function wizardStep(number) {
  wizardNumber = number;
  document.getElementById("wizard-kicker").textContent = "ШАГ " + number + " ИЗ 6";
  document.getElementById("wizard-title").textContent = wizardTitles[number];
  document.querySelectorAll("#wizard-steps span").forEach((span, index) => {
    span.classList.toggle("on", index < number);
  });
  for (let step = 1; step <= 6; step += 1) {
    document.getElementById("wizard-" + step).hidden = step !== number;
  }
  document.getElementById("wizard").hidden = false;
  document.getElementById("home-after").hidden = true;
  placeWhere();
  paintStepBar();
  if (number === 5) loadConnect().catch(() => {});
}

function paintHome() {
  const ready = localStorage.getItem("uchenik-ready") === "1";
  document.getElementById("wizard").hidden = ready;
  document.getElementById("home-after").hidden = !ready;
  if (!ready) wizardStep(1);
  else {
    placeWhere();
    paintStepBar();
  }
}

function finishWizard() {
  localStorage.setItem("uchenik-ready", "1");
  paintHome();
  show("home");
}

document.getElementById("wizard-back").onclick = () => {
  if (wizardOpen()) {
    if (wizardNumber > 1) wizardStep(wizardNumber - 1);
    return;
  }
  if (currentPage === "connect" || currentPage === "telegram" || currentPage === "activity") {
    show(currentPage === "activity" ? "home" : "settings");
    return;
  }
  const index = trail.indexOf(currentPage);
  if (index > 0) show(trail[index - 1]);
};

document.getElementById("wizard-go").onclick = () => {
  if (wizardOpen()) {
    if (wizardNumber === 1 && document.getElementById("wizard-device-status").dataset.ok !== "1") {
      document.getElementById("wizard-device-status").textContent = "Сначала нажми «Проверить». Без ответа устройства дальше не иду.";
      return;
    }
    if (wizardNumber === 6) {
      finishWizard();
      return;
    }
    wizardStep(wizardNumber + 1);
    return;
  }
  if (currentPage === "connect" || currentPage === "telegram") {
    show("settings");
    return;
  }
  if (currentPage === "activity") {
    show("home");
    return;
  }
  const index = trail.indexOf(currentPage);
  if (index < 0 || index >= trail.length - 1) show("home");
  else show(trail[index + 1]);
};

document.getElementById("wizard-skip").onclick = () => {
  if (wizardOpen() && wizardNumber === 5) wizardStep(6);
};

document.getElementById("talk-now").onclick = () => {
  if (currentPage !== "home" && currentPage !== "chat") show("chat");
  const input = document.getElementById(currentPage === "chat" ? "chat-q" : "home-q");
  if (!input) return;
  input.scrollIntoView({ block: "center" });
  input.focus();
};

document.getElementById("wizard-device").onclick = async () => {
  const box = document.getElementById("wizard-device-status");
  box.textContent = "Проверяю устройство…";
  delete box.dataset.ok;
  try {
    const health = await api("/health");
    const mic = navigator.mediaDevices ? "Микрофон в окне можно спросить на шаге разрешений." : "Микрофон в этом окне не виден.";
    box.textContent = "Устройство отвечает: " + (health.name || "Ученик") + ", версия " + (health.version || "неизвестна") + ". " + mic;
    box.dataset.ok = "1";
  } catch (error) {
    box.textContent = explain(error);
  }
};

document.getElementById("wizard-save-key").onclick = async () => {
  const input = document.getElementById("wizard-key");
  const box = document.getElementById("wizard-key-status");
  const key = input.value;
  if (!key) {
    box.textContent = "Ключ пустой. Можно идти дальше: тогда ищу только по твоим материалам.";
    return;
  }
  try {
    await api("/v1/settings", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ api_key: key }),
    });
    input.value = "";
    box.textContent = "Ключ сохранён на этом компьютере. После мастера открой «Настройки» и укажи адрес поставщика и точное имя модели. Расходы разрешаются отдельно.";
  } catch (error) {
    box.textContent = explain(error) + " Ключ остался в поле.";
  }
};

document.getElementById("wizard-mic").onclick = async () => {
  const box = document.getElementById("wizard-permission-status");
  if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
    box.textContent = "Это окно не умеет спросить микрофон. Учиться текстом можно.";
    return;
  }
  try {
    const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
    stream.getTracks().forEach((track) => track.stop());
    box.textContent = "Микрофон разрешён. Кадр урока программа снимет, когда начнётся занятие.";
  } catch (error) {
    box.textContent = "Микрофон не разрешён. Можно учиться текстом. Разреши его в системе и нажми ещё раз.";
  }
};

async function chooseWizardMode(mode) {
  const box = document.getElementById("wizard-mode-status");
  const body = mode === "quiet"
    ? { quiet: true }
    : mode === "voice"
      ? { quiet: false, tts_enabled: true, mic_enabled: true }
      : { quiet: false, tts_enabled: false };
  try {
    await patchVoice(body);
    box.textContent = mode === "quiet" ? "Тихий режим: пишу, вслух не говорю." : mode === "voice" ? "Буду отвечать голосом." : "Только текст.";
  } catch (error) {
    box.textContent = explain(error);
  }
}

document.getElementById("wizard-mode-text").onclick = () => chooseWizardMode("text");
document.getElementById("wizard-mode-voice").onclick = () => chooseWizardMode("voice");
document.getElementById("wizard-mode-quiet").onclick = () => chooseWizardMode("quiet");

document.getElementById("wizard-telegram").onclick = async () => {
  const box = document.getElementById("wizard-telegram-status");
  try {
    const result = await api("/v1/telegram", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ desktop: true, passcode: "", password: "" }),
    });
    box.textContent = result.summary || result.note || "Telegram подключён.";
  } catch (error) {
    box.textContent = explain(error);
  }
};

document.getElementById("start-together").onclick = () => {
  show("learning");
  document.getElementById("webinar-start").click();
};

let openNote = null;

async function loadNotes() {
  const list = document.getElementById("note-list");
  const statusBox = document.getElementById("note-status");
  document.getElementById("note-list-wrap").hidden = false;
  document.getElementById("note-detail").hidden = true;
  statusBox.textContent = "Загружаю заметки…";
  const query = document.getElementById("note-query").value.trim();
  const data = await api("/v1/knowledge?kind=note&q=" + encodeURIComponent(query));
  const articles = (data.data && data.data.articles) || [];
  statusBox.textContent = articles.length ? "" : "Заметок ещё нет. Напиши мысль и нажми «Сохранить заметку».";
  list.innerHTML = articles.map((item) => `
    <article class="item">
      <div class="grow"><h3>${escapeHtml(item.title)}</h3><small>${escapeHtml(item.source_label || "Твоя заметка")} · редакция ${escapeHtml(item.version)}</small><p>${escapeHtml(item.lead || "")}</p></div>
      <button class="btn" type="button" data-note="${escapeHtml(item.id)}">Открыть</button>
    </article>`).join("");
  list.querySelectorAll("[data-note]").forEach((button) => {
    button.onclick = () => openNoteCard(button.dataset.note).catch((error) => {
      statusBox.textContent = explain(error);
    });
  });
}

document.getElementById("note-search").onsubmit = (event) => {
  event.preventDefault();
  loadNotes().catch((error) => {
    document.getElementById("note-status").textContent = explain(error);
  });
};

document.getElementById("note-form").onsubmit = async (event) => {
  event.preventDefault();
  const input = document.getElementById("note-text");
  const box = document.getElementById("note-status");
  const text = input.value.trim();
  if (!text) {
    box.textContent = "Напиши мысль, потом сохрани.";
    return;
  }
  box.textContent = "Сохраняю…";
  try {
    const result = await api("/v1/imports", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ files: [{ name: "заметка.txt", text }] }),
    });
    if (!result.saved) {
      box.textContent = result.summary || "Заметка не сохранилась. Текст остался в поле.";
      return;
    }
    input.value = "";
    box.textContent = result.summary || "Заметка сохранена.";
    await loadNotes();
  } catch (error) {
    box.textContent = explain(error) + " Текст остался в поле.";
  }
};

async function fillNoteBind(currentId) {
  const select = document.getElementById("note-bind");
  select.innerHTML = `<option value="">Не привязывать</option>`;
  const data = await api("/v1/knowledge?limit=20");
  const articles = (data.data && data.data.articles) || [];
  articles.filter((item) => item.id !== currentId).forEach((item) => {
    const option = document.createElement("option");
    option.value = item.id;
    option.textContent = item.title || "Запись";
    select.appendChild(option);
  });
}

async function openNoteCard(id) {
  const data = await api("/v1/knowledge/" + encodeURIComponent(id));
  const item = data.data || {};
  openNote = item;
  document.getElementById("note-list-wrap").hidden = true;
  document.getElementById("note-detail").hidden = false;
  document.getElementById("note-detail-title").textContent = item.title || "Заметка";
  const links = (item.links || []).map((link) => link.title).filter(Boolean);
  document.getElementById("note-detail-source").textContent = (item.source_label || "Твоя заметка") + (links.length ? ". Привязано: " + links.join(", ") : ".");
  document.getElementById("note-edit").value = item.body || "";
  document.getElementById("note-detail-status").textContent = "";
  await fillNoteBind(item.id);
}

document.getElementById("note-close").onclick = () => {
  loadNotes().catch((error) => banner(explain(error)));
};

document.getElementById("note-edit-form").onsubmit = async (event) => {
  event.preventDefault();
  const box = document.getElementById("note-detail-status");
  if (!openNote) return;
  const body = document.getElementById("note-edit").value;
  const ref = document.getElementById("note-bind").value;
  const payload = { expected_version: openNote.current_version || openNote.version, body };
  if (ref) payload.source_refs = [ref];
  box.textContent = "Сохраняю…";
  try {
    const result = await api("/v1/knowledge/" + encodeURIComponent(openNote.id) + "/revisions", {
      method: "POST",
      headers: { "Content-Type": "application/json", "Idempotency-Key": newKey() },
      body: JSON.stringify(payload),
    });
    openNote = result.data || openNote;
    box.textContent = result.summary || "Сохранено.";
  } catch (error) {
    box.textContent = explain(error) + " Текст остался в поле.";
  }
};

document.getElementById("note-delete").onclick = async () => {
  const box = document.getElementById("note-detail-status");
  if (!openNote) return;
  const version = openNote.current_version || openNote.version;
  try {
    await api("/v1/knowledge/" + encodeURIComponent(openNote.id) + "/delete", {
      method: "POST",
      headers: { "Content-Type": "application/json", "Idempotency-Key": newKey() },
      body: JSON.stringify({ expected_version: version }),
    });
    box.textContent = "Удаление не попросило подтверждение. Ничего не стёр.";
  } catch (error) {
    const nonce = error.payload && error.payload.data && error.payload.data.confirmation;
    const title = (error.payload && error.payload.data && error.payload.data.title) || openNote.title || "заметка";
    if (!nonce) {
      box.textContent = explain(error);
      return;
    }
    box.textContent = explain(error) + " ";
    const yes = document.createElement("button");
    yes.className = "btn";
    yes.type = "button";
    yes.textContent = "Удалить «" + title + "»";
    yes.onclick = async () => {
      try {
        const result = await api("/v1/knowledge/" + encodeURIComponent(openNote.id) + "/delete", {
          method: "POST",
          headers: { "Content-Type": "application/json", "Idempotency-Key": newKey() },
          body: JSON.stringify({ expected_version: version, confirmation: nonce }),
        });
        box.textContent = result.summary || "Заметка скрыта. Исходный материал на месте.";
        openNote = null;
        await loadNotes();
      } catch (failure) {
        box.textContent = explain(failure);
      }
    };
    box.appendChild(yes);
  }
};

async function loadProgram() {
  const data = await api("/v1/program");
  const list = document.getElementById("program-list");
  if (!list) return;
  const openId = new URLSearchParams(location.search).get("open");
  let lessons = data.lessons || [];
  if (openId) {
    const chosen = lessons.filter((lesson) => lesson.id === openId);
    if (chosen.length) lessons = chosen;
  }
  list.innerHTML = lessons.map((lesson) => {
    let html = "";
    try {
      if (window.marked && window.DOMPurify) html = DOMPurify.sanitize(marked.parse(lesson.body || "", { async: false }));
    } catch (error) {
      html = "";
    }
    if (!html) html = escapeHtml(lesson.body || "").replace(/\n/g, "<br>");
    const drop = lesson.own ? `<button class="btn" type="button" data-remove="${escapeHtml(lesson.id)}">Удалить</button>` : "";
    return `
    <article class="item lesson-card" id="lesson-${escapeHtml(lesson.id)}">
      <div class="grow">
        <h3>${escapeHtml(lesson.title)}</h3>
        <small>${lesson.ready ? "Уже стоит. Урок: использовать." : "Пока нет. Урок: поставить."}</small>
        <div class="lesson-body">${html}</div>
      </div>
      <button class="btn" type="button" data-lesson="${escapeHtml(lesson.id)}">${lesson.done ? "Пройден" : "Я сделал"}</button>
      ${drop}
    </article>`;
  }).join("");
  list.querySelectorAll("[data-remove]").forEach((button) => {
    button.onclick = async () => {
      const result = await api("/v1/program", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ remove: button.dataset.remove }),
      });
      renderProgram(result);
    };
  });
  if (openId) {
    const card = document.getElementById("lesson-" + openId);
    if (card) card.scrollIntoView({ block: "start" });
  }
  list.querySelectorAll("[data-lesson]").forEach((button) => {
    button.onclick = async () => {
      const result = await api("/v1/program", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ done: button.dataset.lesson }),
      });
      renderProgram(result);
    };
  });
}

function renderProgram(data) {
  loadProgram().catch(() => {});
  return data;
}

async function loadWebinarSound() {
  const data = await api("/v1/webinar");
  const line = document.getElementById("webinar-sound");
  if (line) line.textContent = data.label || "";
}

document.getElementById("add-agent").onclick = async () => {
  const note = document.getElementById("program-note");
  try {
    const tauri = window.__TAURI__;
    if (!tauri || !tauri.core || !tauri.core.invoke) {
      note.textContent = "Выбор папки открывается в окне программы Ученик.";
      return;
    }
    const directory = await tauri.core.invoke("pick_folder");
    if (!directory) return;
    const result = await api("/v1/program", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ folder: directory }),
    });
    note.textContent = "Агент добавлен.";
    renderProgram(result);
  } catch (error) {
    note.textContent = error.message;
  }
};

let lessonRecordingRights = null;
let lessonRecordingRevision = 0;

function lessonRecordingSelection() {
  return {source: document.getElementById("webinar-course").value,
    lesson: document.getElementById("webinar-lesson").value};
}

async function loadLessonRecordingRights() {
  const revision = ++lessonRecordingRevision;
  lessonRecordingRights = null;
  const revoke = document.getElementById("lesson-recording-revoke");
  const box = document.getElementById("lesson-recording-status");
  revoke.disabled = true;
  const selected = lessonRecordingSelection();
  if (!selected.source || !selected.lesson) {
    box.textContent = "Выбери источник и урок выше.";
    return;
  }
  try {
    const courses = await api("/v1/courses");
    const source = ((courses.data || {}).courses || []).find(item => item.id === selected.source);
    if (!source) throw new Error("Выбранного источника больше нет в списке.");
    const query = new URLSearchParams({origin: source.origin, source_id: selected.source, lesson_id: selected.lesson});
    const result = await api("/v1/rights?" + query);
    if (revision !== lessonRecordingRevision) return;
    lessonRecordingRights = (result.data || {}).rights || null;
    const effects = (lessonRecordingRights || {}).effects || [];
    revoke.disabled = !effects.includes("capture");
    box.textContent = effects.includes("capture") && effects.includes("retain")
      ? "Для выбранного урока есть разрешение на запись и хранение. Состояние записи показано отдельно."
      : lessonRecordingRights ? "Есть разрешение на материалы. Для записи отдельно укажи основание и разреши захват и хранение."
      : "Разрешения на запись этого урока пока нет.";
    return true;
  } catch (error) {
    if (revision === lessonRecordingRevision) box.textContent = explain(error);
    return false;
  }
}

function resetLessonRecordingRights() {
  for (const id of ["lesson-recording-capture", "lesson-recording-retain", "lesson-recording-derived", "lesson-recording-model"]) document.getElementById(id).checked = false;
  document.getElementById("lesson-recording-evidence").value = "";
  document.getElementById("lesson-recording-until").value = "";
  queueMicrotask(loadLessonRecordingRights);
}
document.getElementById("webinar-course").addEventListener("change", resetLessonRecordingRights);
document.getElementById("webinar-lesson").addEventListener("change", resetLessonRecordingRights);
document.getElementById("lesson-recording-rights").addEventListener("toggle", event => {
  if (event.target.open) loadLessonRecordingRights();
});

document.getElementById("lesson-recording-save").onclick = async () => {
  const box = document.getElementById("lesson-recording-status");
  const selected = lessonRecordingSelection();
  const evidence = document.getElementById("lesson-recording-evidence").value.trim();
  if (!selected.source || !selected.lesson || !evidence ||
      !document.getElementById("lesson-recording-capture").checked ||
      !document.getElementById("lesson-recording-retain").checked) {
    box.textContent = "Выбери урок, укажи основание и отдельно разреши захват и хранение.";
    return;
  }
  const button = document.getElementById("lesson-recording-save");
  button.disabled = true;
  try {
    if (!await loadLessonRecordingRights()) throw new Error("Не удалось проверить действующее разрешение. Новое не записано.");
    const current = lessonRecordingSelection();
    if (current.source !== selected.source || current.lesson !== selected.lesson) throw new Error("Выбор изменился. Проверь урок и нажми ещё раз.");
    if (((lessonRecordingRights || {}).effects || []).includes("capture")) throw new Error("Сначала отзови прежнее разрешение на запись. Новое не заменяет его автоматически.");
    const courses = await api("/v1/courses");
    const source = ((courses.data || {}).courses || []).find(item => item.id === selected.source);
    if (!source) throw new Error("Выбранного источника больше нет в списке.");
    const derived = document.getElementById("lesson-recording-derived").checked;
    const model = document.getElementById("lesson-recording-model").checked;
    const payload = {source_scope: {origin: source.origin, source_ids: [selected.source], lesson_ids: [selected.lesson]},
      effects: ["read", "capture", "retain", ...(derived || model ? ["infer"] : []), ...(derived ? ["derived"] : []), ...(model ? ["external_model"] : [])],
      purpose: "Личная запись и выбранная обработка урока", evidence_refs: [evidence]};
    const until = document.getElementById("lesson-recording-until").value;
    if (until) payload.expires_at = new Date(until).toISOString();
    const confirmedSelection = lessonRecordingSelection();
    if (confirmedSelection.source !== selected.source || confirmedSelection.lesson !== selected.lesson) throw new Error("Выбор изменился. Проверь урок и нажми ещё раз.");
    if (await window.confirm("Это разрешение станет текущим для источника и будет действовать только для выбранного урока. Прежние разрешения этого источника перестанут действовать и не вернутся после отзыва. Разрешить запись выбранного урока?" + (derived ? " Выделение знаний и методов разрешено." : " Выделение знаний не разрешено.") + (model ? " Передача фрагментов настроенной модели разрешена при отдельном допуске её вызовов." : " Передача модели запрещена.")) !== true) return;
    const afterConfirmation = lessonRecordingSelection();
    if (afterConfirmation.source !== selected.source || afterConfirmation.lesson !== selected.lesson ||
        !document.getElementById("lesson-recording-capture").checked ||
        !document.getElementById("lesson-recording-retain").checked ||
        document.getElementById("lesson-recording-derived").checked !== derived ||
        document.getElementById("lesson-recording-model").checked !== model ||
        document.getElementById("lesson-recording-evidence").value.trim() !== evidence ||
        document.getElementById("lesson-recording-until").value !== until) throw new Error("Выбор изменился. Проверь урок и нажми ещё раз.");
    await api("/v1/rights", {method: "POST", headers: {"Content-Type": "application/json", "Idempotency-Key": newKey()}, body: JSON.stringify(payload)});
    await loadLessonRecordingRights();
  } catch (error) {
    box.textContent = explain(error);
  } finally {
    button.disabled = false;
  }
};

document.getElementById("lesson-recording-revoke").onclick = async () => {
  if (!lessonRecordingRights) return;
  const record = lessonRecordingRights;
  const button = document.getElementById("lesson-recording-revoke");
  button.disabled = true;
  try {
    await api("/v1/rights/" + encodeURIComponent(record.id) + "/revoke", {
      method: "POST", headers: {"Content-Type": "application/json", "Idempotency-Key": newKey()},
      body: JSON.stringify({expected_version: record.version}),
    });
    await loadLessonRecordingRights();
  } catch (error) {
    document.getElementById("lesson-recording-status").textContent = explain(error);
    button.disabled = false;
  }
};

document.getElementById("webinar-start").onclick = async () => {
  const statusBox = document.getElementById("webinar-status");
  statusBox.textContent = "Проверяю урок, выбранное окно и разрешения.";
  try {
    const source = document.getElementById("webinar-course").value;
    const lesson = document.getElementById("webinar-lesson").value;
    const windowId = document.getElementById("capture-source").value;
    if (!source || !lesson || !windowId) throw new Error("Выбери источник, урок из его описи и окно занятия. Разрешение на запись задаётся отдельно в источнике.");
    const audioStateResponse = await api('/v1/webinar');
    const audioState = audioStateResponse.data || audioStateResponse;
    if (audioState.install_required) {
      const box = document.getElementById('webinar-sound');
      box.replaceChildren(document.createTextNode(audioState.note + ' '));
      const install = document.createElement('a');
      install.href = 'https://existential.audio/blackhole/';
      install.target = '_blank';
      install.rel = 'noopener noreferrer';
      install.textContent = 'Установить BlackHole 2ch';
      box.append(install);
      statusBox.textContent = 'Для записи звука сначала установи BlackHole 2ch и открой Ученика заново.';
      return;
    }
    const outputAudio = audioState.computer_output_consent_required === true;
    const audioConsent = (await window.confirm(outputAudio
      ? audioState.label + ' Разрешить запись и временное переключение выхода?'
      : 'Записать звук приложения выбранного окна? В браузере могут записаться другие вкладки этого же приложения. Это не изолированный голос преподавателя. Микрофон диалога работает отдельно.')) === true;
    if (document.getElementById("webinar-course").value !== source ||
        document.getElementById("webinar-lesson").value !== lesson ||
        document.getElementById("capture-source").value !== windowId) throw new Error("Выбор изменился. Проверь урок и окно, затем начни ещё раз.");
    const response = await api("/v1/sessions/start", {
      method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({source_id: source, lesson_id: lesson, window_id: windowId,
        system_audio_consent: audioConsent, computer_output_consent: outputAudio && audioConsent}),
    });
    const data = response.data || {};
    if (data.context_id) {
      activeDialogueContext = data.context_id;
    }
    document.getElementById("webinar-sound").textContent = (data.audio || {}).note || (audioConsent ? "Запуск звука приложения проверяется отдельно." : "Системный звук не включён.");
    statusBox.textContent = (data.capture || {}).summary || response.summary;
    if (window.__TAURI__ && window.__TAURI__.core && (data.capture || {}).status === "starting") {
      await window.__TAURI__.core.invoke("open_float");
      statusBox.textContent += " Окно «Учимся вместе» открыто. Готовность потоков показывают индикаторы.";
    }
  } catch (error) {
    statusBox.textContent = explain(error);
  }
};

function showWebinarProof(result) {
  const box = document.getElementById("webinar-proof");
  const status = document.getElementById("webinar-status");
  if (status) status.textContent = result.summary || result.answer || "Сохранено";
  if (!box) return;
  const image = result.preview ? `<img alt="Кадр" src="data:image/png;base64,${result.preview}" style="max-width:240px;max-height:140px">` : "";
  box.innerHTML = `${image}<p>${escapeHtml(result.summary || result.answer || "Сохранено")}</p>`;
}

document.getElementById("webinar-shot").onclick = async () => {
  try {
    showWebinarProof(await api("/v1/capture", { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" }));
  } catch (error) {
    document.getElementById("webinar-status").textContent = error.message;
  }
};

document.getElementById("webinar-save").onclick = async () => {
  try {
    showWebinarProof(await api("/v1/webinar", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ keep: true }) }));
  } catch (error) {
    document.getElementById("webinar-status").textContent = error.message;
  }
};

document.getElementById("webinar-ask").onclick = async () => {
  try {
    const result = await api("/v1/webinar", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ ask: true }) });
    showWebinarProof(result);
  } catch (error) {
    document.getElementById("webinar-status").textContent = error.message;
  }
};

function showWebinarNextStep(result, box) {
  for (const item of (result.next_step || {}).competencies || []) {
    if (item.status !== "practice_ready" || !item.public_id) continue;
    const row = document.createElement("p");
    const label = document.createElement("span");
    label.textContent = `Метод «${item.title}» готов к практике `;
    const button = document.createElement("button");
    button.className = "btn";
    button.type = "button";
    button.textContent = "Применить";
    button.onclick = () => {
      webinarSkillToOpen = item.public_id;
      show("skills");
    };
    row.append(label, button);
    box.appendChild(row);
  }
}

document.getElementById("webinar-stop").onclick = async () => {
  const box = document.getElementById("webinar-status");
  try {
    const stopped = await capture({ stop: true });
    const result = await api("/v1/webinar", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ text: "" }),
    });
    box.textContent = stopped.status === "completed" && stopped.running === false
      ? (result.summary || "Запись кадров остановлена.")
      : (stopped.summary || "Запись ещё останавливается.");
    if (result.saved) showWebinarNextStep(result, box);
    await loadWebinarSound();
  } catch (error) {
    box.textContent = explain(error);
  }
};

let courseRightsRecord = null;

async function loadCourseRights() {
  const box = document.getElementById("course-rights-status");
  const revoke = document.getElementById("course-rights-revoke");
  const origin = document.getElementById("kurs-url").value.trim();
  courseRightsRecord = null;
  revoke.disabled = true;
  if (!origin) {
    box.textContent = "Укажи адрес курса выше.";
    return;
  }
  try {
    const result = await api("/v1/rights?origin=" + encodeURIComponent(origin));
    courseRightsRecord = result.data && result.data.rights;
    revoke.disabled = !courseRightsRecord;
    box.textContent = courseRightsRecord
      ? "Действующее разрешение найдено. Нажми «Отозвать», чтобы запретить дальнейшее чтение."
      : "Действующего разрешения нет. Материалы пока не читаются.";
  } catch (error) {
    box.textContent = explain(error);
  }
}

document.getElementById("kurs-url").addEventListener("change", loadCourseRights);

document.getElementById("course-rights-save").onclick = async () => {
  const button = document.getElementById("course-rights-save");
  const box = document.getElementById("course-rights-status");
  const origin = document.getElementById("kurs-url").value.trim();
  const evidence = document.getElementById("course-rights-evidence").value.trim();
  if (!origin || !evidence || !document.getElementById("course-rights-read").checked) {
    box.textContent = "Укажи адрес курса, основание права и отдельно разреши чтение.";
    return;
  }
  const effects = ["metadata", "read"];
  if (document.getElementById("course-rights-retain").checked) effects.push("retain");
  const until = document.getElementById("course-rights-until").value;
  button.disabled = true;
  try {
    const payload = {source_scope: {origin}, effects, purpose: "Изучение выбранного курса", evidence_refs: [evidence]};
    if (until) payload.expires_at = new Date(until).toISOString();
    const result = await api("/v1/rights", {
      method: "POST", headers: {"Content-Type": "application/json", "Idempotency-Key": newKey()},
      body: JSON.stringify(payload),
    });
    courseRightsRecord = result.data;
    document.getElementById("course-rights-revoke").disabled = !courseRightsRecord;
    box.textContent = result.summary || "Разрешение записано. Чтение не запускалось.";
  } catch (error) {
    box.textContent = explain(error);
  } finally {
    button.disabled = false;
  }
};

document.getElementById("course-rights-revoke").onclick = async () => {
  if (!courseRightsRecord) return;
  const button = document.getElementById("course-rights-revoke");
  const box = document.getElementById("course-rights-status");
  button.disabled = true;
  try {
    const result = await api("/v1/rights/" + encodeURIComponent(courseRightsRecord.id) + "/revoke", {
      method: "POST", headers: {"Content-Type": "application/json", "Idempotency-Key": newKey()},
      body: JSON.stringify({expected_version: courseRightsRecord.version}),
    });
    courseRightsRecord = null;
    box.textContent = result.summary || "Разрешение отозвано.";
  } catch (error) {
    box.textContent = explain(error);
    button.disabled = false;
  }
};

let kursTimer = 0;
let kursPaused = false;

async function loadKurs() {
  const box = document.getElementById("kurs-status");
  const opis = document.getElementById("kurs-opis");
  const offers = document.getElementById("kurs-offers");
  if (!opis || !offers) return;
  let data = { status: "idle", lessons: [], offers: [], summary: "" };
  try {
    data = await api("/v1/kurs");
  } catch (error) {
    if (box) box.textContent = error.message;
    return;
  }
  if (box) box.textContent = data.summary || "";
  const lessons = data.lessons || [];
  opis.innerHTML = lessons.length
    ? `<table><thead><tr><th>Урок</th><th>Минута</th><th>Материалы</th><th>Расшифровка</th></tr></thead><tbody>${lessons
        .map(
          (lesson) => `<tr><td>${escapeHtml(lesson.title || "Урок")}</td><td>${escapeHtml(lesson.minute || "")}</td><td>${escapeHtml((lesson.materials || []).join(", "))}</td><td>${escapeHtml((lesson.transcript || "").slice(0, 280))}</td></tr>`,
        )
        .join("")}</tbody></table>`
    : "";
  offers.innerHTML = (data.offers || [])
    .filter((offer) => offer.state !== "off")
    .map(
      (offer) => `<article class="card">
        <h3>${escapeHtml(offer.agent || "Агент")}</h3>
        <p>${escapeHtml(offer.text || "")}</p>
        <small>${escapeHtml(offer.lesson || "")}, минута ${escapeHtml(offer.minute || "0:00")}${offer.url ? `. <a href="${escapeHtml(offer.url)}">Урок</a>` : ""}</small>
        <div class="row">
          <button class="btn" type="button" data-adopt="${escapeHtml(offer.id)}">${offer.state === "in" ? "Уже в знаниях" : "Внедрять"}</button>
          <button class="btn" type="button" data-drop="${escapeHtml(offer.id)}">Отметать</button>
        </div>
      </article>`,
    )
    .join("");
  offers.querySelectorAll("[data-adopt]").forEach((button) => {
    button.onclick = async () => {
      const result = await api("/v1/kurs", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ adopt: button.dataset.adopt }),
      });
      if (box) box.textContent = result.summary || "Открой проект изменения в разделе «Развитие».";
      renderKurs(result);
    };
  });
  offers.querySelectorAll("[data-drop]").forEach((button) => {
    button.onclick = async () => {
      const result = await api("/v1/kurs", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ drop: button.dataset.drop }),
      });
      renderKurs(result);
    };
  });
  const focus = new URLSearchParams(location.search).get("kurs");
  if (focus === "opis") opis.scrollIntoView({ block: "start" });
  if (focus === "predlozheniya") offers.scrollIntoView({ block: "start" });
  clearTimeout(kursTimer);
  if (data.status === "working" || data.status === "paused") kursTimer = setTimeout(loadKurs, 2000);
}

function renderKurs(data) {
  if (!data) return;
  loadKurs();
}

document.getElementById("kurs-open").onclick = async () => {
  const box = document.getElementById("kurs-status");
  try {
    const result = await api("/v1/kurs", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ url: document.getElementById("kurs-url").value }),
    });
    if (box) box.textContent = result.summary || "Окно открыто.";
  } catch (error) {
    if (box) box.textContent = error.message;
  }
};

document.getElementById("kurs-entered").onclick = async () => {
  const box = document.getElementById("kurs-status");
  if (box) box.textContent = "Смотрю кабинет.";
  try {
    await api("/v1/kurs", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ entered: true }),
    });
    loadKurs();
  } catch (error) {
    if (box) box.textContent = error.message;
  }
};

document.getElementById("kurs-pause").onclick = async () => {
  kursPaused = !kursPaused;
  document.getElementById("kurs-pause").textContent = kursPaused ? "Дальше" : "Пауза";
  try {
    const result = await api("/v1/kurs", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ pause: kursPaused }),
    });
    const box = document.getElementById("kurs-status");
    if (box) box.textContent = result.summary || "";
  } catch (error) {}
};

const newContext = document.getElementById("new-context");
if (newContext) {
  newContext.onclick = async () => {
    const box = document.getElementById("voice-note");
    try {
      const result = await api("/v1/contexts", {
        method: "POST",
        headers: { "Content-Type": "application/json", "Idempotency-Key": newKey() },
        body: JSON.stringify({ title: "Разговор" }),
      });
      const selected = result.context_id || result.entity_id;
      if (!selected) throw new Error("Новый разговор не создан.");
      activeDialogueContext = selected;
      if (box) box.textContent = "Новый разговор открыт. Предыдущая история сохранена.";
      await loadTurns();
    } catch (error) {
      if (box) box.textContent = error.message;
    }
  };
}
const capturePick = document.getElementById("capture-pick");
if (capturePick) {
  capturePick.onclick = async () => {
    const select = document.getElementById("capture-source");
    const note = document.getElementById("capture-note");
    try {
      const result = await capture({ select: select ? select.value : "screen" });
      if (note) note.textContent = result.summary || "";
    } catch (error) {
      if (note) note.textContent = error.message;
    }
  };
}
const capturePause = document.getElementById("capture-pause");
if (capturePause) {
  capturePause.onclick = () => capture({ pause: true }).catch(() => {});
}

let eventSocket = null;
function listenEvents() {
  const line = document.getElementById("event-line");
  if (!line || eventSocket) return;
  if (!window.WebSocket) {
    line.textContent = "Этот браузер не умеет поток событий.";
    return;
  }
  const proto = location.protocol === "https:" ? "wss:" : "ws:";
  const sock = new WebSocket(proto + "//" + location.host + "/v1/events?after_sequence=0");
  eventSocket = sock;
  sock.onmessage = (event) => {
    line.textContent = String(event.data || "").slice(0, 240);
  };
  sock.onerror = () => {
    line.textContent = "Поток событий не открылся. Обнови страницу.";
  };
}

document.querySelectorAll("[data-example]").forEach((button) => {
  button.onclick = () => ask(button.dataset.example).catch((error) => voiceNote(error.message));
});

const deviceCheck = document.getElementById("device-check");
if (deviceCheck) {
  deviceCheck.onclick = async () => {
    const box = document.getElementById("settings-status");
    try {
      const health = await api("/health");
      box.textContent = "Устройство отвечает: " + (health.name || "Ученик") + ", версия " + (health.version || "неизвестна") + ".";
    } catch (error) {
      box.textContent = error.message;
    }
  };
}
const notifyCheck = document.getElementById("notify-check");
if (notifyCheck) {
  notifyCheck.onclick = async () => {
    const box = document.getElementById("settings-status");
    try {
      const result = await api("/v1/notifications/test", {
        method: "POST",
        headers: { "Content-Type": "application/json", "Idempotency-Key": newKey() },
        body: JSON.stringify({ channel: "window" }),
      });
      box.textContent = result.summary || "Уведомление проверено.";
    } catch (error) {
      box.textContent = error.message;
    }
  };
}

const mindCheck = document.getElementById("mind-check");
if (mindCheck) {
  mindCheck.onclick = async () => {
    try {
      const result = await api("/v1/settings", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ check_mind: true }) });
      const mind = document.getElementById("mind-line");
      if (mind) mind.textContent = result.summary || "Думает через: пока не выбрано";
    } catch (error) {
      document.getElementById("settings-status").textContent = error.message;
    }
  };
}

const params = new URLSearchParams(location.search);
const asked = params.get("theme");
if (asked === "dark" || asked === "light") applyTheme(asked);
if (params.get("wizard")) localStorage.removeItem("uchenik-ready");
if (params.get("ready") === "1" && !params.get("wizard")) localStorage.setItem("uchenik-ready", "1");
const initial = params.get("page");
show(pages.includes(initial) ? initial : "home");
paintHome();
const wizardAsked = params.get("wizard");
if (wizardAsked && /^[1-6]$/.test(wizardAsked)) wizardStep(Number(wizardAsked));
loadContinue().catch((error) => status(error.message));

function viewBottom() {
  const bar = document.getElementById("wizard-bar");
  return bar ? bar.getBoundingClientRect().top : window.innerHeight;
}

function cutByBar(id) {
  const node = document.getElementById(id);
  if (!node || node.closest("[hidden]")) return false;
  const box = node.getBoundingClientRect();
  const limit = viewBottom();
  return box.height > 0 && box.top < limit && box.bottom > limit + 1;
}

function boxInside(id) {
  const node = document.getElementById(id);
  if (!node || node.closest("[hidden]")) return false;
  const box = node.getBoundingClientRect();
  return box.height > 0 && box.top >= 0 && box.bottom <= viewBottom() - 2;
}

async function paintVersion() {
  const node = document.getElementById("app-version");
  if (!node) return;
  try {
    const health = await api("/health");
    node.textContent = health.version || "";
  } catch (error) {
    node.textContent = "";
  }
}

paintVersion().then(() => {
  if (params.get("probe") !== "layout") return;
  const bar = document.getElementById("wizard-bar");
  const barBox = bar ? bar.getBoundingClientRect() : null;
  const composer = document.getElementById("home-composer");
  const composerBox = composer && !composer.closest("[hidden]") ? composer.getBoundingClientRect() : null;
  const limit = viewBottom();
  const node = document.createElement("pre");
  node.id = "layout-probe";
  node.hidden = true;
  node.textContent = JSON.stringify({
    overflow: document.documentElement.scrollWidth > document.documentElement.clientWidth + 1,
    scrollWidth: document.documentElement.scrollWidth,
    clientWidth: document.documentElement.clientWidth,
    innerWidth: window.innerWidth,
    innerHeight: window.innerHeight,
    barVisible: Boolean(barBox && barBox.height > 0 && barBox.top < window.innerHeight && barBox.bottom <= window.innerHeight + 1),
    composerVisible: Boolean(composerBox && composerBox.height >= 36 && composerBox.top >= 0 && composerBox.bottom <= limit - 2),
    composerCut: Boolean(composerBox && composerBox.top < limit && composerBox.bottom > limit + 1),
    hero: Boolean(document.querySelector("#home-after h1") && document.querySelector("#home-after h1").textContent.indexOf("Чему сегодня учимся") >= 0),
    where: (document.getElementById("where") || {}).textContent || "",
    wizard: wizardOpen(),
    nav: [...document.querySelectorAll("nav a")].map((link) => link.textContent.trim()),
    lessonFloat: Boolean(document.getElementById("lesson-float")),
    startVisible: boxInside("start-together"),
    chooseVisible: boxInside("pick-files"),
    assignVisible: boxInside("import-folder"),
    chooseCut: cutByBar("pick-files"),
    assignCut: cutByBar("import-folder"),
    talkVisible: Boolean((() => {
      const button = document.getElementById("talk-now");
      if (!button) return false;
      const box = button.getBoundingClientRect();
      return box.height > 0 && box.top >= 0 && box.bottom <= window.innerHeight + 1;
    })()),
    version: (document.getElementById("app-version") || {}).textContent || "",
  });
  document.body.appendChild(node);
});

let modelBudgetPreview = null;
let modelBudgetCurrency = "USD";
async function showModelBudget(data) {
  modelBudgetCurrency = data.currency || "USD";
  const status = document.getElementById("model-budget-status");
  if (!status) return;
  status.textContent = data.model_starts_allowed
    ? (modelBudgetCurrency === "supplier_managed"
      ? `Разрешено ещё ${data.remaining_calls} запросов. Расходы контролируй в кабинете поставщика. Денежный потолок в Ученике не задан.`
      : `Разрешено ещё ${data.remaining_calls} запросов. Резерв: ${data.cap} ${modelBudgetCurrency === "balance_tokens" ? "балансовых токенов" : "USD"}. Это не предел счёта поставщика.`)
    : "Новые модельные запросы запрещены. " + (data.unknown_requests?.length ? "Сначала сверь предыдущий запрос с поставщиком." : "Для включения подготовь и подтверди разрешение выше.");
  if (data.other_connection_unknown_requests?.length) status.textContent += " У другого подключения сохранён неизвестный исход. Он не сброшен и не будет повторён; это подключение разрешается отдельно.";
  const pending = data.unknown_requests || [];
  const actual = document.getElementById("model-actual-usd");
  if (actual?.parentElement?.firstChild?.nodeType === Node.TEXT_NODE) {
    actual.parentElement.firstChild.textContent = modelBudgetCurrency === "balance_tokens"
      ? "Списание по данным поставщика, балансовые токены" : "Списание по данным поставщика, USD";
  }
  document.getElementById("model-reconcile-form").hidden = !pending.length;
  document.getElementById("model-unknown-request").replaceChildren(...pending.map(id => new Option(id, id)));
}
async function modelBudgetAction(action, body = {}) {
  return api("/v1/model-budget/" + action, {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)});
}
let modelBudgetPreviewRequest = 0;
function invalidateModelBudgetPreview() {
  modelBudgetPreviewRequest += 1;
  modelBudgetPreview = null;
  document.getElementById("model-budget-preview").hidden = true;
  document.getElementById("model-budget-confirm").hidden = true;
  document.getElementById("model-budget-accept-label").hidden = true;
  document.getElementById("model-budget-accept").checked = false;
}
function updateModelCostMode() {
  const reserve = document.getElementById("model-reserve");
  const usesReserve = document.getElementById("model-cost-mode").value === "USD";
  document.getElementById("model-reserve-label").hidden = !usesReserve;
  reserve.disabled = !usesReserve;
  reserve.required = usesReserve;
  invalidateModelBudgetPreview();
}
document.getElementById("model-cost-mode").onchange = updateModelCostMode;
document.getElementById("model-budget-form").addEventListener("input", invalidateModelBudgetPreview);
document.getElementById("model-budget-form").onsubmit = async event => {
  event.preventDefault();
  invalidateModelBudgetPreview();
  const request = modelBudgetPreviewRequest;
  const payload = {
      currency: document.getElementById("model-cost-mode").value,
      reserve_usd: document.getElementById("model-reserve").value,
      max_output_tokens: Number(document.getElementById("model-max-output").value),
      max_calls: Number(document.getElementById("model-max-calls").value),
      hours: Number(document.getElementById("model-hours").value),
      vision: document.getElementById("model-vision").checked,
      local_materials: document.getElementById("model-local-materials").checked,
      lesson_summary: document.getElementById("model-lesson-summary").checked,
      lesson_processing_version: 2,
      qualification: document.getElementById("model-qualification").checked
    };
  try {
    const data = await modelBudgetAction("preview", payload);
    if (request !== modelBudgetPreviewRequest) return;
    modelBudgetPreview = data;
    const preview = document.getElementById("model-budget-preview");
    const costs = data.currency === "supplier_managed"
      ? "Расходы: контролируешь у поставщика, без денежного резерва в Ученике"
      : `Резерв на запрос: ${data.reserve_usd} USD\nВсего расчётно: ${data.total_reserved_usd} USD`;
    preview.textContent = `Поставщик: ${data.base_url}\nМодель: ${data.model}\nЗапросов: ${data.max_calls}\n${costs}\nМаксимальный ответ: ${data.max_output_tokens} токенов\nДо: ${new Date(data.expires_at).toLocaleString()}\nКадр для ответа и до трёх при разборе занятия: ${data.vision ? "разрешены" : "запрещены"}\nЛокальные материалы в диалоге: ${data.local_materials ? "разрешены" : "запрещены"}\nРазбор занятия по частям (отдельный запрос на часть, общий лимит выше): ${data.lesson_summary ? "разрешён" : "запрещён"}\nПроверка навыка (два запроса): ${data.qualification ? "разрешена при наличии прав на материал" : "запрещена"}\n${data.warning}`;
    preview.hidden = false;
    document.getElementById("model-budget-accept").checked = false;
    document.getElementById("model-budget-accept-label").hidden = false;
    document.getElementById("model-budget-confirm").hidden = false;
  } catch (error) { document.getElementById("model-budget-status").textContent = error.message; }
};
document.getElementById("model-budget-confirm").onclick = async () => {
  if (!modelBudgetPreview || !document.getElementById("model-budget-accept").checked) {
    document.getElementById("model-budget-status").textContent = "Сначала прочитай условия и разреши указанные обращения.";
    return;
  }
  try {
    const consentField = modelBudgetPreview.currency === "supplier_managed"
      ? "accept_supplier_managed_costs" : "accept_estimated_not_supplier_cap";
    const data = await modelBudgetAction("confirm", {preview_id: modelBudgetPreview.preview_id, digest: modelBudgetPreview.digest, [consentField]: true});
    invalidateModelBudgetPreview();
    document.getElementById("model-budget-confirm").hidden = true;
    document.getElementById("model-budget-accept-label").hidden = true;
    await showModelBudget(data);
  } catch (error) { document.getElementById("model-budget-status").textContent = error.message; }
};
document.getElementById("model-budget-revoke").onclick = async () => {
  invalidateModelBudgetPreview();
  try { await showModelBudget(await modelBudgetAction("revoke")); }
  catch (error) { document.getElementById("model-budget-status").textContent = error.message; }
};
document.getElementById("model-reconcile-form").onsubmit = async event => {
  event.preventDefault();
  try {
    await showModelBudget(await modelBudgetAction("reconcile", {
      request_id: document.getElementById("model-unknown-request").value,
      [modelBudgetCurrency === "balance_tokens" ? "actual_balance_tokens" : "actual_usd"]: document.getElementById("model-actual-usd").value,
      supplier_reference: document.getElementById("model-supplier-reference").value
    }));
  } catch (error) { document.getElementById("model-budget-status").textContent = error.message; }
};

// Только интерфейс существующего versioned schedule API; не scheduler и не запуск занятия.
(() => {
  const form = document.getElementById("lesson-schedule-form");
  if (!form) return;
  const area = document.getElementById("lesson-schedules");
  const list = document.getElementById("lesson-schedule-list");
  const note = document.getElementById("lesson-schedule-status");
  const source = document.getElementById("lesson-schedule-source");
  const start = document.getElementById("lesson-schedule-start");
  const zone = document.getElementById("lesson-schedule-timezone");
  const minutes = document.getElementById("lesson-schedule-minutes");
  const repeat = document.getElementById("lesson-schedule-repeat");
  const count = document.getElementById("lesson-schedule-count");
  const fold = document.getElementById("lesson-schedule-fold");
  const reset = document.getElementById("lesson-schedule-reset");
  const heading = document.getElementById("lesson-schedule-heading");
  const refresh = document.getElementById("lesson-schedule-refresh");
  let snapshot = { rules: [], lessons: [], courses: [] };
  let editing = null;
  let pending = false;
  let revision = 0;
  const terminal = row => row.cancel_requested || ["cancelled", "missed", "denied", "completed"].includes(row.state);
  const changeable = row => !row.joined && !terminal(row);
  const stateText = row => row.cancel_requested ? (row.stop_required ? "Новые входы отменены. Проверь остановку записи кнопкой «Стоп»" : "Запуск отменён")
    : row.execution ? ({dispatching: "Запуск проверяется", running: "Занятие идёт", finishing: "Сохраняю и разбираю материал", completed: "Материал сохранён — результат разбора смотри ниже", stopped: "Занятие остановлено", blocked: "Запуск заблокирован: проверь права, урок и окно; автоматического повтора нет", unknown: "Исход запуска неизвестен. Автоматического повтора нет"}[row.execution.state] || "Проверь исход запуска")
    : row.authorization ? "Разрешение запуска сохранено. После изменения времени подтверди его заново"
    : row.joined ? "Вход записан" : ({planned: "Запланировано", waiting: "Ожидает", open: "Окно входа было открыто",
      waiting_room: "Ожидание допуска", missed: "Пропущено", denied: "Во входе отказано", completed: "Завершено"}[row.state] || "Статус нужно проверить");
  const at = row => `${String(row.local || "").replace("T", " ").slice(0, 16)} · ${row.tz || ""}`;

  function fields() {
    source.disabled = pending || !!editing;
    repeat.disabled = pending || !!editing;
    count.disabled = pending || !!editing || repeat.value === "once";
    for (const control of [start, zone, minutes, fold, reset, refresh, document.getElementById("lesson-schedule-save")]) control.disabled = pending;
    list.querySelectorAll("button").forEach(button => { button.disabled = pending; });
  }

  function executionControls(row) {
    const result = row.execution && row.execution.result;
    const info = result ? `<p>${escapeHtml(result.summary || "")} Разбор: ${escapeHtml(result.understanding_status || "не подтверждён")}.</p>` : "";
    return info + (changeable(row) && !row.execution && Date.parse(row.start_utc) > Date.now()
      ? `<button class="btn" type="button" data-lesson-schedule-authorize="${escapeHtml(row.id)}">${row.authorization ? "Подтвердить новые условия" : "Разрешить самостоятельный запуск"}</button>` : "");
  }

  function render() {
    const titles = new Map(snapshot.courses.map(row => [row.id, row.title]));
    list.innerHTML = snapshot.rules.map(rule => {
      const children = snapshot.lessons.filter(row => row.rule_id === rule.id);
      const future = children.some(changeable);
      const actions = rule.cancel_requested ? "" : `<div class="row section">${future ? `<button class="btn" type="button" data-lesson-schedule-edit="${escapeHtml(rule.id)}">Изменить будущие занятия</button>` : ""}<button class="btn" type="button" data-lesson-schedule-cancel="${escapeHtml(rule.id)}">Отменить ${children.length > 1 ? "серию" : "занятие"}</button></div>`;
      return `<article class="item"><div class="grow"><h3>${escapeHtml(titles.get(rule.source_id) || "Источник занятия")}</h3><small>${escapeHtml(at(rule))} · Занятий: ${children.length}${rule.cancel_requested ? " · отменено" : ""}</small>${actions}<div class="section">${children.map(row => `<div class="section"><strong>${escapeHtml(at(row))}</strong><p class="muted">Сохранённый статус: ${escapeHtml(stateText(row))}</p>${executionControls(row)}${changeable(row) ? `<div class="row"><button class="btn" type="button" data-lesson-schedule-edit="${escapeHtml(row.id)}">Изменить это занятие</button><button class="btn" type="button" data-lesson-schedule-cancel="${escapeHtml(row.id)}">Отменить это занятие</button></div>` : ""}</div>`).join("")}</div></div></article>`;
    }).join("") || '<p class="muted">Занятий в расписании пока нет.</p>';
    fields();
  }

  async function load() {
    const version = ++revision;
    const [plan, courses] = await Promise.all([api("/v1/webinar/plan"), api("/v1/courses")]);
    if (version !== revision) return;
    const previous = source.value;
    snapshot = { rules: (plan.data || {}).rules || [], lessons: (plan.data || {}).lessons || [], courses: (courses.data || {}).courses || [] };
    if ((plan.data || {}).runtime?.error) note.textContent = "Самостоятельный запуск остановлен из-за ошибки. Уже начатое занятие не повторяется; проверь его результат и перезапусти Ученика после устранения причины.";
    source.innerHTML = '<option value="">Выбери подключённый источник</option>' + snapshot.courses.map(row => `<option value="${escapeHtml(row.id)}">${escapeHtml(row.title)}</option>`).join("");
    source.value = editing ? editing.source_id : previous;
    render();
  }

  function clearEdit() {
    editing = null;
    heading.textContent = "Новое занятие";
    reset.hidden = true;
    repeat.value = "once";
    count.value = "1";
    fold.value = "";
    fields();
  }

  function edit(row) {
    editing = { ...row }; // Сохраняем именно увиденную версию; refresh не выдаёт новый допуск.
    heading.textContent = row.kind === "rule" ? "Изменить будущие занятия серии" : "Изменить одно занятие";
    source.value = row.source_id || "";
    start.value = String(row.local || "").slice(0, 16);
    zone.value = row.tz;
    minutes.value = row.minutes || Math.round((Date.parse(row.end_utc) - Date.parse(row.start_utc)) / 60000);
    repeat.value = (row.recurrence || {}).frequency || "once";
    count.value = (row.recurrence || {}).count || 1;
    fold.value = "";
    reset.hidden = false;
    fields();
    start.focus();
  }

  area.addEventListener("toggle", () => {
    if (area.open && !pending) load().catch(error => { note.textContent = explain(error); });
  });
  refresh.onclick = () => {
    if (!pending) load().catch(error => { note.textContent = explain(error); });
  };
  repeat.onchange = () => { if (repeat.value === "once") count.value = "1"; fields(); };
  reset.onclick = () => { clearEdit(); note.textContent = "Изменения не сохранены."; };
  form.onsubmit = async event => {
    event.preventDefault();
    if (pending || !form.reportValidity()) return;
    const payload = { start_local: start.value, timezone: zone.value.trim(), minutes: Number(minutes.value) };
    if (fold.value !== "") payload.fold = Number(fold.value);
    const target = editing && { ...editing };
    if (target) payload.expected_version = target.version;
    else {
      payload.source_id = source.value;
      payload.scope_id = "course";
      payload.budget_id = "0";
      if (repeat.value !== "once") payload.recurrence = { frequency: repeat.value, interval: 1, count: Number(count.value) };
    }
    pending = true;
    fields();
    note.textContent = "Сохраняю расписание. Занятие не запускается.";
    try {
      const result = await api(target ? "/v1/schedules/" + encodeURIComponent(target.id) : "/v1/schedules", {
        method: target ? "PATCH" : "POST", headers: { "Idempotency-Key": newKey() }, body: JSON.stringify(payload)
      });
      clearEdit();
      note.textContent = result.summary + " Запись и вход не начинались.";
      await load();
    } catch (error) {
      note.textContent = explain(error) + " Проверь список перед повтором. Автоматического повтора нет.";
    } finally { pending = false; fields(); }
  };

  list.onclick = async event => {
    if (pending) return;
    const button = event.target.closest("[data-lesson-schedule-edit], [data-lesson-schedule-cancel], [data-lesson-schedule-authorize]");
    if (!button) return;
    const identity = button.dataset.lessonScheduleEdit || button.dataset.lessonScheduleCancel || button.dataset.lessonScheduleAuthorize;
    const row = [...snapshot.rules, ...snapshot.lessons].find(item => item.id === identity);
    if (!row) return;
    if (button.dataset.lessonScheduleEdit) { edit(row); return; }
    const target = { ...row };
    pending = true;
    fields();
    try {
      if (button.dataset.lessonScheduleAuthorize) {
        const selection = () => ({
          source: document.getElementById("webinar-course").value,
          lesson_id: document.getElementById("webinar-lesson").value,
          window_id: document.getElementById("capture-source").value,
          system_audio_consent: document.getElementById("lesson-schedule-audio").checked,
          understanding_consent: document.getElementById("lesson-schedule-understanding").checked,
        });
        const chosen = selection();
        if (chosen.source !== target.source_id || !chosen.lesson_id || !chosen.window_id) throw new Error("Выбери выше источник этого занятия, доступный урок и его окно.");
        const lessonTitle = document.getElementById("webinar-lesson").selectedOptions[0]?.textContent || chosen.lesson_id;
        const windowTitle = document.getElementById("capture-source").selectedOptions[0]?.textContent || chosen.window_id;
        if (await window.confirm(`Разрешить самостоятельный запуск ${at(target)}? Урок: ${lessonTitle}. Окно: ${windowTitle}. Звук: ${chosen.system_audio_consent ? "разрешён" : "выключен"}. Модельный разбор: ${chosen.understanding_consent ? "разрешён при действующем допуске модели" : "выключен"}. Срок — до конца занятия и ещё 15 минут на разбор, но не дольше прав источника. Ученик и урок должны остаться открытыми. Отмена занятия отзывает этот запуск.`) !== true) return;
        if (JSON.stringify(selection()) !== JSON.stringify(chosen)) throw new Error("Выбор изменился. Проверь урок и окно заново.");
        const {source: ignored, ...payload} = chosen;
        const result = await api("/v1/schedules/" + encodeURIComponent(target.id) + "/authorize", {
          method: "POST", headers: {"Idempotency-Key": newKey()},
          body: JSON.stringify({...payload, expected_version: target.version, confirmation: true}),
        });
        document.getElementById("lesson-schedule-audio").checked = false;
        document.getElementById("lesson-schedule-understanding").checked = false;
        note.textContent = result.summary;
        await load();
        return;
      }
      const dialog = document.getElementById("lesson-schedule-confirm");
      document.getElementById("lesson-schedule-confirm-title").textContent = target.kind === "rule" ? "Отменить расписание?" : "Отменить это занятие?";
      document.getElementById("lesson-schedule-confirm-text").textContent = target.kind === "rule"
        ? "Будущие входы будут отменены. Если запись уже идёт, её нужно остановить отдельно кнопкой «Стоп»."
        : "Остальные занятия серии останутся без изменений.";
      dialog.returnValue = "";
      const confirmed = await new Promise(resolve => {
        dialog.addEventListener("close", () => resolve(dialog.returnValue === "confirm"), { once: true });
        dialog.showModal();
      });
      if (!confirmed) return;
      const result = await api("/v1/schedules/" + encodeURIComponent(target.id) + "/cancel", {
        method: "POST", headers: { "Idempotency-Key": newKey() }, body: JSON.stringify({ expected_version: target.version })
      });
      if (editing && (editing.id === target.id || editing.rule_id === target.id)) clearEdit();
      note.textContent = result.summary;
      await load();
    } catch (error) { note.textContent = explain(error); }
    finally { pending = false; fields(); }
  };
  try { zone.value = Intl.DateTimeFormat().resolvedOptions().timeZone || ""; } catch (error) {}
})();
