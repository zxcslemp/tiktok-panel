const token = document.querySelector('meta[name="panel-token"]').content;
const notice = document.querySelector("#notice");
const queueDraftFields = ["caption", "status", "post_url"];
const queueDrafts = JSON.parse(sessionStorage.getItem("queue-drafts") || "{}");

function queueValues(form) {
  return queueDraftFields.map(name => form.elements[name].value);
}

function storeQueueDrafts() {
  try {
    sessionStorage.setItem("queue-drafts", JSON.stringify(queueDrafts));
  } catch {
    // Saving a post still works if browser storage is full or disabled.
  }
}

function showNotice(message, error = false) {
  notice.textContent = message;
  notice.classList.toggle("error", error);
  notice.hidden = false;
}

function refreshWithNotice(message, error = false) {
  sessionStorage.setItem("panel-notice", JSON.stringify({message, error}));
  location.reload();
}

const savedNotice = sessionStorage.getItem("panel-notice");
if (savedNotice) {
  const {message, error} = JSON.parse(savedNotice);
  sessionStorage.removeItem("panel-notice");
  showNotice(message, error);
}

async function post(url, body, contentType) {
  const headers = {"X-Panel-Token": token};
  if (contentType) headers["Content-Type"] = contentType;
  const response = await fetch(url, {method: "POST", headers, body});
  const result = await response.json().catch(() => ({}));
  if (!response.ok) {
    throw new Error(result.message || "Не удалось выполнить действие. Проверьте данные и повторите.");
  }
  return result;
}

const autopilotNote = document.querySelector("#autopilot-note");
const historyList = document.querySelector("#autopilot-history");
const parallelismSelect = document.querySelector("#autopilot-parallelism");
if (parallelismSelect) {
  let savedParallelism = parallelismSelect.value;
  parallelismSelect.addEventListener("change", async () => {
    parallelismSelect.disabled = true;
    try {
      const state = await post("/api/autopilot/parallelism", JSON.stringify({
        parallelism: Number(parallelismSelect.value)
      }), "application/json");
      savedParallelism = String(state.parallelism);
      showNotice(state.message);
    } catch (error) {
      parallelismSelect.value = savedParallelism;
      showNotice(error.message, true);
    } finally {
      parallelismSelect.disabled = false;
    }
  });
}
if (autopilotNote) {
  const revision = autopilotNote.closest("[data-publication-revision]").dataset.publicationRevision;
  setInterval(async () => {
    try {
      const response = await fetch("/api/autopilot/status");
      if (!response.ok) return;
      const state = await response.json();
      autopilotNote.textContent = state.busy || state.message || "";
      if (historyList && Array.isArray(state.history)) {
        while (historyList.firstChild) historyList.removeChild(historyList.firstChild);
        for (const entry of state.history.slice(0, 40)) {
          const item = document.createElement("li");
          const stamp = document.createElement("time");
          stamp.textContent = entry.time;
          item.appendChild(stamp);
          item.appendChild(document.createTextNode(entry.message));
          historyList.appendChild(item);
        }
      }
      if (String(state.publication_revision) !== revision &&
          !document.querySelector("dialog[open], form[data-busy], [data-action]:disabled, #autopilot-parallelism:disabled")) {
        location.reload();
      }
    } catch {
      // панель просто обновится при следующем опросе
    }
  }, 5000);
}

function updateQueueCard(form, saved) {
  const card = form.closest(".video-card");
  const badge = card.querySelector("[data-queue-badge]");
  badge.className = "pill " + saved.status;
  badge.textContent = form.elements.status.selectedOptions[0].textContent;
  form.elements.post_url.value = saved.post_url;
  form.dataset.originalStatus = saved.status;
  const note = card.querySelector("[data-queue-note]");
  note.textContent = saved.note;
  note.hidden = !saved.note;
  card.querySelector("[data-publish-now]").hidden = !["queued", "skipped"].includes(saved.status);
  form.dataset.savedValues = JSON.stringify(queueValues(form));
  delete queueDrafts[form.dataset.api];
  storeQueueDrafts();
  const total = Object.values(saved.counts).reduce((sum, count) => sum + count, 0);
  for (const option of document.querySelectorAll("option[data-count-label]")) {
    const count = option.value ? (saved.counts[option.value] ?? 0) : total;
    option.textContent = option.dataset.countLabel + " (" + count + ")";
  }
  const list = form.closest("[data-queue-status]");
  if (list.dataset.queueStatus && list.dataset.queueStatus !== saved.status) {
    form.closest(".video-card").remove();
    if (!list.querySelector(".video-card")) {
      list.hidden = true;
      document.querySelector("#empty-queue").hidden = false;
    }
  }
}

for (const opener of document.querySelectorAll("[data-dialog]")) {
  opener.addEventListener("click", () => {
    const dialog = document.getElementById(opener.dataset.dialog);
    const form = dialog.querySelector("form");
    form.reset();
    form.querySelector(".form-message").hidden = true;
    if (dialog.id === "import-cookies") {
      form.dataset.api = "/api/accounts/" + opener.dataset.accountId + "/cookies";
      dialog.querySelector("[data-import-session]").textContent = opener.dataset.session;
    } else if (dialog.id === "account-proxy") {
      form.dataset.api = "/api/accounts/" + opener.dataset.accountId + "/proxy";
      const [protocol, address] = opener.dataset.proxyServer.split("://");
      form.elements.protocol.value = address ? protocol : "";
      form.elements.server.value = address || "";
      dialog.querySelector("[data-proxy-session]").textContent = opener.dataset.session;
      dialog.querySelector("[data-proxy-auth-hint]").hidden = opener.dataset.proxyAuth !== "true";
      const clear = dialog.querySelector("[data-proxy-clear]");
      clear.hidden = !opener.dataset.proxyServer;
      clear.dataset.action = form.dataset.api + "/clear";
    }
    dialog.showModal();
  });
}

for (const button of document.querySelectorAll("[data-close]")) {
  button.addEventListener("click", () => button.closest("dialog").close());
}

for (const dialog of document.querySelectorAll("dialog")) {
  dialog.addEventListener("cancel", (event) => {
    if (dialog.querySelector("form").dataset.busy) event.preventDefault();
  });
}

for (const form of document.querySelectorAll("form[data-api], form[data-format]")) {
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (form.dataset.busy) return;
    const inline = form.querySelector(".form-message");
    const submit = form.querySelector('[type="submit"]');
    const original = submit.textContent;
    const fields = new FormData(form);
    let body;
    let type;
    if (form.dataset.format === "cookies") {
      body = fields.get("cookies");
      type = "application/json";
    } else if (form.dataset.format === "multipart") {
      body = fields;
    } else {
      const payload = Object.fromEntries(fields.entries());
      if (form.hasAttribute("data-queue-editor") && payload.status === "queued" &&
          ["published", "review"].includes(form.dataset.originalStatus)) {
        if (!window.confirm("Проверили TikTok Studio и хотите снова отправить этот ролик в очередь?")) return;
        payload.confirmed_retry = true;
      }
      body = JSON.stringify(payload);
      type = "application/json";
    }
    form.dataset.busy = "true";
    const controls = [...form.querySelectorAll("button:not(:disabled), input:not(:disabled), textarea:not(:disabled), select:not(:disabled)")];
    for (const control of controls) control.disabled = true;
    submit.textContent = form.dataset.format === "cookies" ? "Проверяем вход…" : "Сохраняем…";
    if (inline) inline.hidden = true;
    try {
      const saved = await post(form.dataset.api, body, type);
      const message = saved.message;
      if (form.hasAttribute("data-queue-editor")) updateQueueCard(form, saved);
      if (form.hasAttribute("data-reload")) refreshWithNotice(message);
      else showNotice(message);
    } catch (error) {
      if (inline) {
        inline.textContent = error.message;
        inline.hidden = false;
      } else {
        showNotice(error.message, true);
      }
    } finally {
      for (const control of controls) control.disabled = false;
      submit.textContent = original;
      delete form.dataset.busy;
    }
  });
}

for (const button of document.querySelectorAll("[data-action]")) {
  button.addEventListener("click", async () => {
    if (button.dataset.confirm && !window.confirm(button.dataset.confirm)) return;
    let payload = {};
    let action = button.dataset.action;
    if (button.hasAttribute("data-accept-username")) {
      const username = window.prompt("Введите новое имя TikTok. Записи этой сессии будут отправляться в подтверждённый аккаунт.");
      if (!username?.trim()) return;
      action += "?accept_username=" + encodeURIComponent(username.trim().replace(/^@/, ""));
    }
    if (button.hasAttribute("data-publish-now")) payload.caption = button.form.elements.caption.value;
    if (button.hasAttribute("data-upload")) payload.upload = true;
    if (button.dataset.engine) payload.engine = button.dataset.engine;
    if (button.hasAttribute("data-autopilot")) payload.enabled = button.dataset.autopilot === "true";
    if (button.hasAttribute("data-archived")) payload.archived = button.dataset.archived === "true";
    const original = button.textContent;
    button.disabled = true;
    button.textContent = "Подождите…";
    try {
      const {message} = await post(action, JSON.stringify(payload), "application/json");
      if (button.hasAttribute("data-refresh")) refreshWithNotice(message);
      else showNotice(message);
    } catch (error) {
      if (button.hasAttribute("data-refresh")) refreshWithNotice(error.message, true);
      else showNotice(error.message, true);
    } finally {
      button.disabled = false;
      button.textContent = original;
    }
  });
}

for (const button of document.querySelectorAll("[data-copy]")) {
  button.addEventListener("click", async () => {
    const caption = button.form.elements.caption;
    try {
      await navigator.clipboard.writeText(caption.value);
      showNotice("Подпись скопирована.");
    } catch {
      caption.focus();
      caption.select();
      showNotice("Подпись выделена. Нажмите Ctrl+C.", true);
    }
  });
}

for (const status of document.querySelectorAll("[data-post-status]")) {
  const field = status.form.querySelector("[data-post-link]");
  const toggle = () => {
    field.hidden = status.value !== "published";
    field.querySelector("input").disabled = field.hidden;
  };
  status.addEventListener("change", toggle);
  toggle();
}

for (const form of document.querySelectorAll("form[data-queue-editor]")) {
  const key = form.dataset.api;
  form.dataset.savedValues = JSON.stringify(queueValues(form));
  const draft = queueDrafts[key];
  if (draft && draft.saved === form.dataset.savedValues) {
    queueDraftFields.forEach((name, index) => {
      form.elements[name].value = draft.edited[index];
    });
    form.elements.status.dispatchEvent(new Event("change"));
  } else if (draft) {
    delete queueDrafts[key];
    storeQueueDrafts();
  }
  form.addEventListener("input", () => {
    const edited = queueValues(form);
    if (JSON.stringify(edited) === form.dataset.savedValues) {
      delete queueDrafts[key];
    } else {
      queueDrafts[key] = {saved: form.dataset.savedValues, edited};
    }
    storeQueueDrafts();
  });
}

for (const date of document.querySelectorAll("[data-utc]")) {
  const time = new Date(date.dateTime);
  date.textContent = "Проверка " + time.toLocaleString("ru-RU", {dateStyle: "short", timeStyle: "short"});
}
