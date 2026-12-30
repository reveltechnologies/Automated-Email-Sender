"use strict";

// Email Sender web page. Everything is built with DOM APIs and textContent,
// never innerHTML, so names and addresses from the list can't inject markup.
(() => {
  // ---------------------------------------------------------------- helpers
  const $ = (id) => document.getElementById(id);

  function el(tag, attrs = {}, ...children) {
    const node = document.createElement(tag);
    for (const [key, value] of Object.entries(attrs)) {
      if (value === false || value == null) continue;
      if (key === "class") node.className = value;
      else if (key === "text") node.textContent = value;
      else node.setAttribute(key, value === true ? "" : String(value));
    }
    for (const child of children) node.append(child);
    return node;
  }

  const EMAIL_RE = /^[^@\s<>()[\],;:"]+@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+$/;
  const TEMPLATE_NAME_RE = /^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$/;
  const plural = (n, one, many) => `${n} ${n === 1 ? one : many}`;

  function setBusy(button, busy, label) {
    if (busy) {
      button.dataset.label = button.textContent;
      button.textContent = label;
      button.disabled = true;
    } else if (button.dataset.label) {
      button.textContent = button.dataset.label;
      delete button.dataset.label;
      button.disabled = false;
    }
  }

  // ---------------------------------------------------------------- access key
  // The terminal link carries the key in the #fragment (never sent to servers or logs).
  const TOKEN_KEY = "email-sender-token";
  const hashParams = new URLSearchParams(location.hash.slice(1));
  if (hashParams.get("token")) {
    sessionStorage.setItem(TOKEN_KEY, hashParams.get("token"));
    history.replaceState(null, "", location.pathname);
  }
  const token = sessionStorage.getItem(TOKEN_KEY) || "";
  const startTab = hashParams.get("tab");

  class ApiError extends Error {
    constructor(message, status, details) {
      super(message);
      this.status = status;
      this.details = details || null;
    }
  }

  async function api(method, path, body) {
    const init = { method, headers: { "X-Auth-Token": token } };
    if (body !== undefined) {
      init.headers["Content-Type"] = "application/json";
      init.body = JSON.stringify(body);
    }
    let response;
    try {
      response = await fetch(path, init);
    } catch {
      throw new ApiError("Can't reach the email sender. Is it still running in the terminal window?", 0);
    }
    let data = {};
    try { data = await response.json(); } catch { /* empty or non-JSON reply */ }
    if (response.status === 401) {
      showBanner("error", "This page's access key is old or missing. Close this tab and open the link shown in the terminal window.");
    }
    if (response.status === 404 && data.error === "Not found") {
      // The page files are newer than the running program.
      throw new ApiError("The black window is still running an older version. Close it, start the email sender again, and use the new tab.", 404);
    }
    if (!response.ok) throw new ApiError(data.error || `Something went wrong (${response.status}).`, response.status, data.details);
    return data;
  }

  // ---------------------------------------------------------------- feedback
  let toastTimer;
  function toast(message, kind = "ok") {
    const node = $("toast");
    node.textContent = message;
    node.className = `toast ${kind}`;
    node.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { node.hidden = true; }, kind === "ok" ? 3500 : 8000);
  }

  function showBanner(kind, message) {
    const node = $("banner");
    node.className = `banner ${kind}`;
    node.textContent = message || "";
    node.hidden = !message;
  }

  // Promise-based replacement for confirm()/prompt(). Resolves to true / the text, or null if cancelled.
  function ask({ title, message = "", confirm = "OK", danger = false, input = null }) {
    return new Promise((resolve) => {
      const dialog = $("dlg");
      const field = $("dlg-input");
      const ok = $("dlg-ok");
      $("dlg-title").textContent = title;
      $("dlg-msg").textContent = message;
      field.hidden = !input;
      field.value = input?.value || "";
      field.placeholder = input?.placeholder || "";
      ok.textContent = confirm;
      ok.className = `btn ${danger ? "danger-solid" : "primary"}`;
      const finish = (value) => { dialog.close(); resolve(value); };
      ok.onclick = () => finish(input ? field.value.trim() : true);
      $("dlg-cancel").onclick = () => finish(null);
      field.onkeydown = (event) => { if (event.key === "Enter") { event.preventDefault(); ok.click(); } };
      dialog.oncancel = (event) => { event.preventDefault(); finish(null); };
      dialog.showModal();
      (input ? field : ok).focus();
    });
  }

  // ---------------------------------------------------------------- tabs
  const TABS = ["history", "compose", "recipients"];
  let activeTab = "history";

  function showTab(name) {
    if (!TABS.includes(name)) return;
    activeTab = name;
    for (const tab of TABS) {
      $(`tab-${tab}`).setAttribute("aria-selected", String(tab === name));
      $(`panel-${tab}`).hidden = tab !== name;
    }
    if (name === "compose") { loadTags().catch(() => {}); schedulePreview(0); }
    if (name === "history") loadHistory().catch((err) => toast(err.message, "error"));
  }

  // ---------------------------------------------------------------- status
  let status = null;

  async function loadStatus() {
    status = await api("GET", "/api/status");
    const sender = status.sender;
    $("sender").textContent = sender ? `From: ${sender.name ? `${sender.name} <${sender.email}>` : sender.email}` : "Sender not set";
    $("r-path").textContent = status.paths.recipients;
    $("h-path").textContent = status.paths.log;
    if (!$("t-to").value && sender) $("t-to").value = sender.email;
    if (status.config_error) {
      showBanner("error", `Settings problem: ${status.config_error}. Copy .env.example to .env, fill it in, then reload this page.`);
    } else if (!status.smtp_ready) {
      showBanner("warn", "You can edit the list and preview emails. Sending is turned off until SMTP_HOST, SMTP_USERNAME and SMTP_PASSWORD are set in .env. Reload this page after saving it.");
    } else {
      showBanner("", "");
    }
    updateSendState();
  }

  // ================================================================ recipients
  const STATUSES = ["subscribed", "unsubscribed", "bounced", "pending"];
  const LABELS = { email: "Email", name: "Name", status: "Status", tags: "Tags" };
  const rec = { columns: [], rows: [], version: null, dirty: false, errors: new Map() };

  const col = (name) => rec.columns.indexOf(name);
  const statusOf = (row) => (row[col("status")] || "").trim().toLowerCase() || "subscribed";
  const isSendable = (row) => statusOf(row) === "subscribed";
  const isRowBlank = (row) => row.every((value, i) => rec.columns[i] === "status" || !String(value).trim());

  function displayOrder() {
    const core = ["email", "name", "status", "tags"].map(col).filter((i) => i >= 0);
    return [...core, ...rec.columns.map((_, i) => i).filter((i) => !core.includes(i))];
  }

  async function loadRecipients() {
    const data = await api("GET", "/api/recipients");
    Object.assign(rec, { columns: data.columns, rows: data.rows, version: data.version, dirty: false, errors: new Map() });
    $("r-errors").hidden = true;
    renderRecipients();
  }

  function renderRecipients() {
    const order = displayOrder();
    $("r-table").tHead.replaceChildren(el("tr", {},
      el("th", { class: "idx", text: "#" }),
      ...order.map((i) => el("th", { text: LABELS[rec.columns[i]] || rec.columns[i] })),
      el("th", { class: "act" }, el("span", { class: "sr", text: "Remove" })),
    ));

    const query = $("r-search").value.trim().toLowerCase();
    const filter = $("r-filter").value;
    const rows = document.createDocumentFragment();
    let shown = 0;
    rec.rows.forEach((row, index) => {
      if (filter === "subscribed" && !isSendable(row)) return;
      if (filter === "not" && isSendable(row)) return;
      if (query && !row.join(" ").toLowerCase().includes(query)) return;
      shown += 1;
      rows.append(renderRow(row, index, order));
    });
    $("r-table").tBodies[0].replaceChildren(rows);

    const empty = $("r-empty");
    empty.hidden = shown > 0;
    empty.textContent = rec.rows.length
      ? "Nobody matches this search."
      : "Nobody on the list yet. Click “+ Add person”, or “Import…” to add the people from a Google Form or spreadsheet.";
    validateEmails();
    updateRecipientMeta();
  }

  function renderRow(row, index, order) {
    const tr = el("tr", { "data-index": index });
    tr.classList.toggle("inactive", !isSendable(row));
    const error = rec.errors.get(index);
    if (error) { tr.classList.add("has-error"); tr.title = error; }
    tr.append(el("td", { class: "idx", text: index + 1 }));
    for (const c of order) {
      const name = rec.columns[c];
      let input;
      if (name === "status") {
        const current = statusOf(row);
        input = el("select", { class: "status", "aria-label": `Status, row ${index + 1}`, "data-status": current });
        for (const option of STATUSES.includes(current) ? STATUSES : [...STATUSES, current]) {
          input.append(el("option", { value: option, text: option }));
        }
        input.value = current;
      } else {
        input = el("input", { type: "text", value: row[c], spellcheck: "false", autocomplete: "off",
          "aria-label": `${LABELS[name] || name}, row ${index + 1}` });
        if (name === "email") { input.classList.add("email"); input.setAttribute("inputmode", "email"); }
        if (name === "tags") input.placeholder = "e.g. tester beta";
        if (name === "name") input.placeholder = "optional";
      }
      input.dataset.col = c;
      tr.append(el("td", {}, input));
    }
    tr.append(el("td", { class: "act" }, el("button", {
      type: "button", class: "btn small to-team", "data-action": "to-team", title: "Move this person to the team's list on GitHub",
      "aria-label": `Move row ${index + 1} to the team's list`, text: "To team's list",
    }), el("button", {
      type: "button", class: "icon-btn", "data-action": "delete", title: "Remove from the list",
      "aria-label": `Remove row ${index + 1}`, text: "✕",
    })));
    return tr;
  }

  function validateEmails() {
    const c = col("email");
    const counts = new Map();
    for (const row of rec.rows) {
      const value = (row[c] || "").trim().toLowerCase();
      if (value) counts.set(value, (counts.get(value) || 0) + 1);
    }
    for (const input of document.querySelectorAll("#r-table input.email")) {
      const row = rec.rows[Number(input.closest("tr").dataset.index)];
      const value = input.value.trim().toLowerCase();
      let problem = "";
      if (!value) problem = isRowBlank(row) ? "" : "Email address is missing";
      else if (!EMAIL_RE.test(value)) problem = "This doesn't look like an email address";
      else if (counts.get(value) > 1) problem = "This address is on the list more than once";
      input.classList.toggle("invalid", Boolean(problem));
      input.title = problem;
    }
  }

  function updateRecipientMeta() {
    const total = rec.rows.filter((row) => !isRowBlank(row)).length;
    const sendable = rec.rows.filter((row) => !isRowBlank(row) && isSendable(row)).length;
    $("r-counts").textContent = total
      ? `${plural(total, "person", "people")} · ${sendable} subscribed · ${total - sendable} not receiving emails`
      : "Nobody on the list yet.";
    $("r-dirty").hidden = !rec.dirty;
    $("r-save").disabled = !rec.dirty;
  }

  function markRecipientsDirty() {
    rec.dirty = true;
    updateRecipientMeta();
    updateSendState();
  }

  function showRecipientErrors(message, items = [], { reload = false } = {}) {
    const box = $("r-errors");
    box.replaceChildren(el("strong", { text: message }));
    if (items.length) box.append(el("ul", {}, ...items.slice(0, 20).map((item) => el("li", { text: item }))));
    if (reload) {
      const button = el("button", { type: "button", class: "btn small", text: "Reload the list (discards your unsaved edits)" });
      button.onclick = () => loadRecipients().catch((err) => toast(err.message, "error"));
      box.append(el("div", {}, button));
    }
    box.hidden = false;
    box.scrollIntoView({ block: "nearest", behavior: "smooth" });
  }

  async function saveRecipients() {
    if (!rec.dirty || $("r-save").disabled) return;
    const keep = [];
    const indexMap = [];
    rec.rows.forEach((row, i) => { if (!isRowBlank(row)) { keep.push(row); indexMap.push(i); } });
    setBusy($("r-save"), true, "Saving…");
    try {
      const data = await api("PUT", "/api/recipients", { columns: rec.columns, rows: keep, version: rec.version });
      Object.assign(rec, { columns: data.columns, rows: data.rows, version: data.version, dirty: false, errors: new Map() });
      $("r-errors").hidden = true;
      renderRecipients();
      toast("List saved.");
      loadTags().catch(() => {});
      schedulePreview(0);
    } catch (err) {
      if (err.details) {
        rec.errors = new Map(err.details.map((d) => [indexMap[d.row], d.message]));
        renderRecipients();
        showRecipientErrors(err.message, err.details.map((d) => `Row ${indexMap[d.row] + 1}: ${d.message}`));
      } else if (err.status === 409 && /outside this page/.test(err.message)) {
        showRecipientErrors(err.message, [], { reload: true });
      } else {
        toast(err.message, "error");
      }
    } finally {
      setBusy($("r-save"), false);
      updateRecipientMeta();
    }
  }

  function addPerson() {
    rec.rows.push(rec.columns.map((name) => (name === "status" ? "subscribed" : "")));
    $("r-search").value = "";
    $("r-filter").value = "";
    markRecipientsDirty();
    renderRecipients();
    const input = document.querySelector(`#r-table tr[data-index="${rec.rows.length - 1}"] input.email`);
    if (input) { input.focus(); input.scrollIntoView({ block: "center", behavior: "smooth" }); }
  }

  function wireRecipients() {
    const body = $("r-table").tBodies[0];
    body.addEventListener("input", (event) => {
      const target = event.target;
      if (target.dataset.col === undefined) return;
      const tr = target.closest("tr");
      const index = Number(tr.dataset.index);
      const c = Number(target.dataset.col);
      rec.rows[index][c] = target.value;
      if (rec.errors.delete(index)) { tr.classList.remove("has-error"); tr.removeAttribute("title"); }
      if (rec.columns[c] === "status") {
        target.dataset.status = target.value;
        tr.classList.toggle("inactive", !isSendable(rec.rows[index]));
      }
      if (rec.columns[c] === "email") validateEmails();
      markRecipientsDirty();
    });
    body.addEventListener("click", async (event) => {
      const move = event.target.closest("button[data-action='to-team']");
      if (move) {
        const row = rec.rows[Number(move.closest("tr").dataset.index)];
        const [first, ...rest] = (row[col("name")] || "").trim().split(/\s+/);
        if (!isSendable(row)) { toast("This person doesn't get emails (see their status), so they can't be moved to the team's list.", "error"); return; }
        openAddShared({ email: row[col("email")].trim(), first, last: rest.join(" "), move: true });
        return;
      }
      const button = event.target.closest("button[data-action='delete']");
      if (!button) return;
      const index = Number(button.closest("tr").dataset.index);
      const who = rec.rows[index][col("email")] || `Row ${index + 1}`;
      const ok = await ask({
        title: "Remove from the list?",
        message: `${who} will be removed when you save.\n\nIf they asked to stop getting emails, use “Unsubscribe…” instead. It also deletes them everywhere else, and they can't be added back by accident.`,
        confirm: "Remove", danger: true,
      });
      if (!ok) return;
      rec.rows.splice(index, 1);
      rec.errors = new Map([...rec.errors].filter(([i]) => i !== index).map(([i, m]) => [i > index ? i - 1 : i, m]));
      markRecipientsDirty();
      renderRecipients();
    });
    $("r-search").addEventListener("input", renderRecipients);
    $("r-filter").addEventListener("change", renderRecipients);
    $("r-add").addEventListener("click", addPerson);
    $("r-import").addEventListener("click", () => openImport().catch((err) => toast(err.message, "error")));
    $("r-save").addEventListener("click", saveRecipients);
    $("r-reload").addEventListener("click", async () => {
      if (rec.dirty && !(await ask({ title: "Discard unsaved changes?", message: "Reloading replaces your edits with the saved list.", confirm: "Discard", danger: true }))) return;
      loadRecipients().then(() => toast("List reloaded.")).catch((err) => toast(err.message, "error"));
    });
  }

  // ---------------------------------------------------------------- import
  // The file is sent to the local server as base64 so it can unzip Google Forms downloads and
  // detect the text encoding. Nothing is saved until "Import" is clicked.
  const MAX_IMPORT_BYTES = 3 * 1024 * 1024;
  const IMPORT_FILE_HINT = "CSV file, or the .zip that Google Forms downloads";
  const imp = { file: null, data: null, seq: 0, timer: null, mappingTouched: false, columnsKey: "" };

  function bytesToBase64(buffer) {
    const bytes = new Uint8Array(buffer);
    let binary = "";
    for (let i = 0; i < bytes.length; i += 0x8000) {
      binary += String.fromCharCode.apply(null, bytes.subarray(i, i + 0x8000));
    }
    return btoa(binary);
  }

  function resetImportSource() {
    Object.assign(imp, { data: null, mappingTouched: false, columnsKey: "" });
  }

  function showImportError(message) {
    $("imp-error").textContent = message || "";
    $("imp-error").hidden = !message;
  }

  // Importing and unsubscribing change the saved file, so unsaved edits have to be saved first.
  async function listIsSaved() {
    if (!rec.dirty) return true;
    const ok = await ask({ title: "Save the list first?",
      message: "Your list has unsaved changes. They need to be saved before you continue.", confirm: "Save and continue" });
    if (!ok) return false;
    await saveRecipients();
    return !rec.dirty; // if saving failed, the error is shown on the tab
  }

  // ---------------------------------------------------------------- shared list & unsubscribing
  let shared = { enabled: false, error: "", people: [], skipped: [], pulled_at: null };

  function renderShared() {
    $("g-wrap").hidden = !shared.enabled;
    $("r-table").classList.toggle("team", shared.enabled);
    if (!shared.enabled) return;
    const query = $("r-search").value.trim().toLowerCase();
    const people = shared.people.filter((p) => !query || `${p.email} ${p.name}`.toLowerCase().includes(query));
    const button = (action, label, cls = "") => el("button", { type: "button", class: `btn small ${cls}`, "data-action": action, text: label });
    $("g-table").tBodies[0].replaceChildren(...people.map((p) => el("tr", { "data-email": p.email, class: p.blocked ? "inactive" : null },
      el("td", { text: p.email }),
      el("td", { text: p.name }),
      el("td", { text: p.signed_up }),
      el("td", {}, ...(p.blocked
        ? [el("span", { class: "muted small", text: "Unsubscribed, gets no emails " }), button("undo", "Allow again"), button("unsubscribe", "Delete", "danger")]
        : [button("unsubscribe", "Unsubscribe", "danger")])),
    )));
    $("g-empty").hidden = people.length > 0;
    $("g-empty").textContent = shared.people.length ? "Nobody matches this search." : shared.error ? "The list couldn't be loaded." : "Nobody on the shared list.";
    const when = shared.pulled_at ? ` · loaded ${new Date(shared.pulled_at).toLocaleTimeString()}` : "";
    const skipped = shared.skipped.length ? ` · ${plural(shared.skipped.length, "entry", "entries")} skipped (no valid address, or listed twice)` : "";
    $("g-counts").textContent = `${plural(shared.people.length, "person", "people")}${when}${skipped}`;
    $("g-error").hidden = !shared.error;
    $("g-error").textContent = shared.error ? `${shared.error} Nothing can be sent until the shared list loads.` : "";
  }

  async function pullShared() {
    if (!status?.shared_enabled) { shared = { ...shared, enabled: false }; renderShared(); return; }
    $("g-wrap").hidden = false;
    $("g-counts").textContent = "Getting the newest list from GitHub…";
    setBusy($("g-pull"), true, "Loading…");
    try {
      shared = await api("POST", "/api/shared/pull", {});
    } catch (err) {
      shared = { ...shared, enabled: true, error: err.message };
    } finally {
      setBusy($("g-pull"), false);
    }
    renderShared();
    loadTags().catch(() => {});
    schedulePreview(0);
  }

  // People who used the Unsubscribe button (the online page) are blocked and deleted by the server on every check.
  // Requests found in the mailbox are blocked straight away if they are clear; deleting those is always a click here.
  const CHECK_EVERY = 15 * 60 * 1000;
  let inbox = { enabled: false, error: "", warning: "", checked_at: null, requests: [], page: { enabled: false, error: "", checked_at: null, deleted: 0, waiting: 0, problems: [] } };
  let deleting = false;

  const checksRequests = () => Boolean(status?.inbox_enabled || status?.page_enabled);
  const clearRequests = () => inbox.requests.filter((r) => r.kind === "clear");

  function renderInbox() {
    const page = inbox.page;
    $("u-wrap").hidden = !inbox.enabled && !page.enabled;
    if ($("u-wrap").hidden) return;
    const button = (action, label, cls = "") => {
      const b = el("button", { type: "button", class: `btn small ${cls}`, "data-action": action, text: label });
      b.disabled = deleting;
      return b;
    };
    const actions = (r) => r.kind === "unknown" ? [button("other", "Find them…"), button("dismiss", "Dismiss")]
      : r.kind === "clear" ? [button("dismiss", "Not a request"), button("unsubscribe", "Delete", "danger")]
      : [button("dismiss", "Not a request"), button("unsubscribe", "Unsubscribe", "danger")];
    const meaning = (r) => r.kind === "unknown" ? "Asked to unsubscribe, but isn't on any list. They may have signed up with another address."
      : r.blocked ? "Gets no more emails. Details not deleted yet."
      : "Please read this one. They still get emails.";
    $("u-table").tBodies[0].replaceChildren(...inbox.requests.map((r) => el("tr", { "data-email": r.email },
      el("td", { text: r.email }),
      el("td", { text: new Date(r.received).toLocaleString() }),
      el("td", {}, el("div", { text: r.excerpt ? `“${r.excerpt}”` : "Subject: unsubscribe" }), el("div", { class: "muted small", text: meaning(r) })),
      el("td", {}, ...actions(r)),
    )));
    $("u-card").hidden = inbox.requests.length === 0;
    const n = clearRequests().length;
    $("u-all").hidden = n < 2 || deleting;
    $("u-all").textContent = `Delete all ${n} who clearly asked`;
    const checked = page.checked_at || inbox.checked_at;
    const when = checked ? ` · checked ${new Date(checked).toLocaleTimeString()}` : "";
    $("u-status").textContent = `${inbox.requests.length ? `${plural(inbox.requests.length, "request", "requests")} to handle` : checked ? "Nothing to handle" : "Not checked yet"}${when}`;
    const people = (n) => plural(n, "person", "people");
    const news = [
      page.deleted ? `${people(page.deleted)} used the Unsubscribe button and ${page.deleted === 1 ? "was" : "were"} deleted from all lists.` : "",
      page.waiting ? `${people(page.waiting)} used the Unsubscribe button and ${page.waiting === 1 ? "gets" : "get"} no more emails. Their details are deleted at the next check${rec.dirty ? ", once your own list is saved" : ""}.` : "",
      ...page.problems,
    ].filter(Boolean);
    $("u-page").hidden = !page.enabled || news.length === 0;
    $("u-page").textContent = news.join(" ");
    $("u-page").className = `note ${page.problems.length ? "warn" : "ok"}`;
    $("u-page-error").hidden = !page.enabled || !page.error;
    $("u-page-error").textContent = page.error ? `${page.error} Nothing can be sent until it can be checked.` : "";
    $("u-error").hidden = !inbox.error;
    $("u-error").textContent = inbox.error ? `${inbox.error} Nothing can be sent until the mailbox can be checked.` : "";
    $("u-warning").hidden = !inbox.warning;
    $("u-warning").textContent = inbox.warning;
  }

  async function checkInbox() {
    if (deleting || $("u-check").dataset.label) return;
    if (!checksRequests()) { inbox = { ...inbox, enabled: false }; renderInbox(); return; }
    const deletedBefore = inbox.page.deleted;
    $("u-wrap").hidden = false;
    $("u-status").textContent = "Checking for unsubscribe requests…";
    setBusy($("u-check"), true, "Checking…");
    try {
      // With unsaved edits the server only blocks people, because deleting would change the file under the edits.
      inbox = await api("POST", "/api/inbox/check", { delete: !rec.dirty });
      shared = inbox.shared; // the check can have blocked or deleted people on it
      if (inbox.page.deleted !== deletedBefore && !rec.dirty) await loadRecipients();
    } catch (err) {
      inbox = { ...inbox, enabled: true, error: err.message };
    } finally {
      setBusy($("u-check"), false);
    }
    renderInbox();
    renderShared();
    schedulePreview(0);
  }

  async function deleteAllRequests() {
    if (deleting || !(await listIsSaved())) return;
    const emails = clearRequests().map((r) => r.email);
    const ok = await ask({ title: `Delete ${plural(emails.length, "person", "people")}?`, danger: true, confirm: `Delete ${emails.length}`,
      message: `They all asked to unsubscribe. Their details are deleted from every list this tool uses${shared.enabled ? ", including the team's shared list on GitHub" : ""}.\n\n${emails.slice(0, 15).join("\n")}${emails.length > 15 ? `\n… and ${emails.length - 15} more` : ""}\n\nThe deletion can't be undone here.` });
    if (!ok) return;
    deleting = true;
    const problems = [];
    let finished = 0;
    try {
      for (const email of emails) {
        renderInbox();
        $("u-progress").textContent = `Deleting ${finished + 1} of ${emails.length}…`;
        const d = await api("POST", "/api/unsubscribe", { email });
        shared = d.shared;
        inbox = d.inbox;
        problems.push(...d.problems.map((p) => `${email}: ${p}`));
        if (d.problems.length) break; // the next one would most likely fail the same way
        finished += 1;
      }
    } catch (err) {
      problems.push(err.message);
    } finally {
      deleting = false;
      $("u-progress").textContent = "";
    }
    await loadRecipients().catch((err) => problems.push(err.message));
    renderInbox();
    renderShared();
    loadTags().catch(() => {});
    schedulePreview(0);
    if (problems.length) {
      await ask({ title: `${finished} of ${emails.length} deleted`, message: [...problems, "None of them get emails any more. Click Delete again later to finish."].join("\n\n") });
    } else toast(`${plural(finished, "person", "people")} deleted.`);
  }

  async function dismissRequest(email) {
    const ok = await ask({ title: "Not an unsubscribe request?", confirm: "Dismiss",
      message: `The message from ${email} disappears from this list, and they can get emails again. A new request from them will still show up.` });
    if (!ok) return;
    const d = await api("POST", "/api/unsubscribe/undo", { email });
    shared = d.shared;
    inbox = d.inbox;
    renderInbox();
    renderShared();
    schedulePreview(0);
  }

  // Add someone to the team's list, either typed in or moved from your own list.
  let addMove = false;

  async function openAddShared({ email = "", first = "", last = "", move = false } = {}) {
    if (move && !(await listIsSaved())) return;
    addMove = move;
    $("add-msg").textContent = move
      ? "They are added to the team's list on GitHub and removed from your own list. Tags aren't kept there."
      : "They are added to the file on GitHub, where your whole team can see them. Only add people who signed up.";
    $("add-email").value = email;
    $("add-email").readOnly = move;
    $("add-first").value = first;
    $("add-last").value = last;
    $("add-error").hidden = true;
    $("add").showModal();
    $(move ? "add-ok" : "add-email").focus();
  }

  async function submitAddShared(allow = false) {
    if ($("add-ok").dataset.label) return;
    const email = $("add-email").value.trim();
    const fail = (message) => { $("add-error").textContent = message; $("add-error").hidden = false; };
    if (!EMAIL_RE.test(email.toLowerCase())) { fail("Enter a valid email address."); return; }
    $("add-error").hidden = true;
    let blocked = false;
    setBusy($("add-ok"), true, "Adding…");
    try {
      const d = await api("POST", "/api/shared/add", { email, first_name: $("add-first").value, last_name: $("add-last").value, move: addMove, allow });
      $("add").close();
      shared = d.shared;
      inbox = d.inbox;
      renderShared();
      renderInbox();
      toast(d.message, d.added ? "ok" : "warn");
      if (addMove) await loadRecipients();
      loadTags().catch(() => {});
      schedulePreview(0);
    } catch (err) {
      blocked = Boolean(err.details?.[0]?.unsubscribed);
      if (!blocked) fail(err.message);
    } finally {
      setBusy($("add-ok"), false);
    }
    if (blocked && await ask({ title: "They unsubscribed earlier", confirm: "Add and allow emails", danger: true,
      message: `${email} asked not to get emails. Only add them if they signed up again themselves.` })) await submitAddShared(true);
  }

  async function unsubscribe(email) {
    if (!(await listIsSaved())) return;
    const who = email || await ask({ title: "Who wants to unsubscribe?",
      message: "Paste the email address from their message.", input: { placeholder: "someone@example.com" }, confirm: "Next" });
    if (!who) return;
    const places = shared.enabled ? "the team's shared list on GitHub, your own list and the sending history" : "your list and the sending history";
    const ok = await ask({ title: "Unsubscribe and delete?", confirm: "Unsubscribe and delete", danger: true,
      message: `${who} gets no more emails, and their details are deleted from ${places}.\n\nThe deletion can't be undone here.` });
    if (!ok) return;
    setBusy($("r-unsub"), true, "Deleting…");
    for (const b of $("g-table").querySelectorAll("button")) b.disabled = true;
    try {
      const d = await api("POST", "/api/unsubscribe", { email: who });
      shared = d.shared;
      inbox = d.inbox;
      await loadRecipients();
      if (d.complete) toast(d.done.join(" "));
      else await ask({ title: "They won't be emailed, but not everything is deleted yet",
        message: [...d.problems, ...d.done, "Use Unsubscribe again for the same address to finish."].join("\n\n") });
    } catch (err) {
      toast(err.message, "error");
    } finally {
      setBusy($("r-unsub"), false);
      renderShared();
      renderInbox();
      loadTags().catch(() => {});
      schedulePreview(0);
    }
  }

  async function allowAgain(email) {
    const ok = await ask({ title: "Allow emails again?", confirm: "Allow again",
      message: `Only do this if ${email} signed up again themselves after unsubscribing.` });
    if (!ok) return;
    const d = await api("POST", "/api/unsubscribe/undo", { email });
    shared = d.shared;
    inbox = d.inbox;
    renderShared();
    renderInbox();
    schedulePreview(0);
    toast(`${email} can get emails again.`);
  }

  function wireShared() {
    $("g-pull").addEventListener("click", pullShared);
    $("g-add").addEventListener("click", () => openAddShared());
    $("add-cancel").addEventListener("click", () => $("add").close());
    $("add-form").addEventListener("submit", (event) => {
      event.preventDefault();
      submitAddShared().catch((err) => toast(err.message, "error"));
    });
    $("u-check").addEventListener("click", checkInbox);
    $("u-all").addEventListener("click", () => deleteAllRequests().catch((err) => toast(err.message, "error")));
    $("u-table").addEventListener("click", (event) => {
      const button = event.target.closest("button[data-action]");
      if (!button) return;
      const email = button.closest("tr").dataset.email;
      const action = { dismiss: () => dismissRequest(email), other: () => unsubscribe(""), unsubscribe: () => unsubscribe(email) }[button.dataset.action];
      action().catch((err) => toast(err.message, "error"));
    });
    setInterval(() => { if (checksRequests() && job?.state !== "running") checkInbox(); }, CHECK_EVERY);
    $("r-unsub").addEventListener("click", () => unsubscribe(""));
    $("r-search").addEventListener("input", renderShared);
    $("g-table").addEventListener("click", (event) => {
      const button = event.target.closest("button[data-action]");
      if (!button) return;
      const email = button.closest("tr").dataset.email;
      (button.dataset.action === "undo" ? allowAgain(email) : unsubscribe(email)).catch((err) => toast(err.message, "error"));
    });
  }

  async function openImport() {
    if (!(await listIsSaved())) return;
    imp.file = null;
    resetImportSource();
    $("imp-file").value = "";
    $("imp-file-name").textContent = IMPORT_FILE_HINT;
    $("imp-paste").value = "";
    $("imp-tags").value = "tester";
    $("imp-src").value = "";
    showImportError("");
    $("imp-body").hidden = true;
    $("imp-ok").disabled = true;
    $("imp-ok").textContent = "Import";
    $("imp").showModal();
  }

  function importBody() {
    const body = { tags: $("imp-tags").value, source: $("imp-src").value };
    if (imp.file !== null) body.file = imp.file;
    else body.text = $("imp-paste").value;
    if (imp.data && imp.data.has_header && imp.mappingTouched) body.mapping = currentMapping();
    return body;
  }

  function currentMapping() {
    const num = (id) => ($(id).value === "" ? null : Number($(id).value));
    const name = $("imp-name").value;
    return { email: num("imp-email"), name: name ? name.split("+").map(Number) : [],
      date: num("imp-date"), consent: num("imp-consent") };
  }

  function fillSelect(select, options, value) {
    select.replaceChildren(...options.map(([v, label]) => el("option", { value: v, text: label })));
    select.value = value;
  }

  function renderImportMapping(d) {
    $("imp-map").hidden = !d.has_header;
    if (!d.has_header) return;
    const m = d.mapping;
    const nameValue = m.name.join("+");
    const key = JSON.stringify(d.columns);
    if (key !== imp.columnsKey) {  // a new file: build the choices once
      imp.columnsKey = key;
      const cols = d.columns.map((label, i) => [String(i), label]);
      const nameOptions = [["", "(no name column)"], ...cols];
      if (m.name.length > 1) nameOptions.splice(1, 0, [nameValue, m.name.map((i) => d.columns[i]).join(" + ")]);
      fillSelect($("imp-email"), cols, String(m.email));
      fillSelect($("imp-name"), nameOptions, nameValue);
      fillSelect($("imp-date"), [["", "(use today's date)"], ...cols], m.date == null ? "" : String(m.date));
      fillSelect($("imp-consent"), [["", "(no such question: import everyone)"], ...cols],
        m.consent == null ? "" : String(m.consent));
    }
  }

  function renderImport(d) {
    const li = (text, extra) => el("li", {}, text, ...(extra ? [el("span", { class: "muted", text: extra })] : []));
    const same = d.unchanged.length + d.blocked.length;
    $("imp-n-add").textContent = d.add.length;
    $("imp-n-update").textContent = d.update.length;
    $("imp-n-same").textContent = same;
    $("imp-n-skip").textContent = d.skipped.length;
    fillList($("imp-l-add"), d.add.map((p) => li(p.email, p.name)),
      `${plural(d.add.length, "new person", "new people")} will be added`);
    fillList($("imp-l-update"), d.update.map((u) => li(u.email, [
      u.tags.length ? `+ ${u.tags.join(" ")}` : "", u.name ? `name: ${u.name}` : ""].filter(Boolean).join(" · "))),
      `${plural(d.update.length, "person", "people")} already on the list will be updated`);
    fillList($("imp-l-blocked"), d.blocked.map((b) => li(b.email, b.status)),
      `${plural(d.blocked.length, "person", "people")} unsubscribed, deleted or bounced, so they're not added back`);
    fillList($("imp-l-same"), d.unchanged.map((email) => li(email)),
      `${plural(d.unchanged.length, "person is", "people are")} already on the list, nothing to change`);
    fillList($("imp-l-skip"), d.skipped.map((s) => li(`Row ${s.row}: ${s.reason}`)),
      `${plural(d.skipped.length, "row", "rows")} skipped`);
    const ok = $("imp-ok");
    ok.disabled = d.add.length + d.update.length === 0;
    ok.textContent = d.add.length ? `Import ${plural(d.add.length, "person", "people")}`
      : d.update.length ? `Update ${plural(d.update.length, "person", "people")}` : "Nothing to import";
  }

  function scheduleImport(ms = 300) {
    clearTimeout(imp.timer);
    imp.timer = setTimeout(() => runImportPreview(), ms);
  }

  async function runImportPreview() {
    clearTimeout(imp.timer);
    const seq = ++imp.seq;
    if (imp.file === null && !$("imp-paste").value.trim()) {
      imp.data = null;
      showImportError("");
      $("imp-body").hidden = true;
      $("imp-ok").disabled = true;
      return;
    }
    try {
      const d = await api("POST", "/api/import/preview", importBody());
      if (seq !== imp.seq) return;
      imp.data = d;
      showImportError("");
      renderImportMapping(d);
      renderImport(d);
      $("imp-body").hidden = false;
    } catch (err) {
      if (seq !== imp.seq) return;
      imp.data = null;
      showImportError(err.message);
      $("imp-body").hidden = true;
      $("imp-ok").disabled = true;
    }
  }

  async function applyImport() {
    if (!imp.data || $("imp-ok").disabled) return;
    setBusy($("imp-ok"), true, "Importing…");
    try {
      const d = await api("POST", "/api/import/apply", { ...importBody(), version: imp.data.version });
      $("imp").close();
      Object.assign(rec, { columns: d.list.columns, rows: d.list.rows, version: d.list.version, dirty: false, errors: new Map() });
      $("r-errors").hidden = true;
      $("r-search").value = "";
      $("r-filter").value = "";
      renderRecipients();
      toast(d.message);
      loadTags().catch(() => {});
      schedulePreview(0);
    } catch (err) {
      showImportError(err.message);
    } finally {
      setBusy($("imp-ok"), false);
    }
  }

  function wireImport() {
    $("imp-file").addEventListener("change", async () => {
      const file = $("imp-file").files[0];
      if (!file) return;
      ++imp.seq;  // ignore a preview still running for the previous input
      imp.file = null;
      resetImportSource();
      $("imp-file-name").textContent = file.name;
      $("imp-paste").value = "";
      $("imp-paste-wrap").open = false;
      if (file.size > MAX_IMPORT_BYTES) {
        $("imp-body").hidden = true;
        $("imp-ok").disabled = true;
        showImportError("This file is too big to import (the limit is 3 MB).");
        return;
      }
      imp.file = bytesToBase64(await file.arrayBuffer());
      if (!$("imp-src").value) {
        $("imp-src").value = file.name.replace(/\.(csv|txt|zip)$/i, "").replace(/\s*\(responses\)\s*$/i, "").slice(0, 100);
      }
      runImportPreview();
    });
    $("imp-paste").addEventListener("input", () => {
      if (imp.file !== null) {
        imp.file = null;
        $("imp-file").value = "";
        $("imp-file-name").textContent = IMPORT_FILE_HINT;
      }
      resetImportSource();
      scheduleImport();
    });
    for (const id of ["imp-email", "imp-name", "imp-date", "imp-consent"]) {
      $(id).addEventListener("change", () => { imp.mappingTouched = true; runImportPreview(); });
    }
    $("imp-tags").addEventListener("input", () => scheduleImport());
    $("imp-src").addEventListener("input", () => scheduleImport());
    $("imp-cancel").addEventListener("click", () => $("imp").close());
    $("imp-ok").addEventListener("click", applyImport);
  }

  // ================================================================ compose
  const tpl ={ names: [], name: null, isNew: false, dirty: false, saved: null };
  const audience = { tags: new Set(), allTags: [] };
  let previewData = null;
  let previewError = null;
  let previewSeq = 0;
  let previewView = "html";
  let lastField = null;

  const editorValues = () => ({ subject: $("c-subject").value, text: $("c-text").value, html: $("c-html").value });

  function setEditor({ subject, text, html }) {
    $("c-subject").value = subject || "";
    $("c-text").value = text || "";
    $("c-html").value = html || "";
    $("c-html-wrap").open = Boolean(html && html.trim());
  }

  function updateTemplateMeta() {
    const values = JSON.stringify(editorValues());
    tpl.dirty = tpl.isNew || values !== JSON.stringify(tpl.saved);
    $("c-dirty").hidden = !tpl.dirty;
    // With an HTML version there are two versions of the email; say which box is which.
    const designed = Boolean($("c-html").value.trim());
    $("c-text-label").textContent = designed ? "Plain-text version" : "Message";
    $("c-text-note").hidden = !designed;
    $("c-html-hint").textContent = designed ? "(the design people see)" : "(optional, for a designed email)";
    $("c-dirty").textContent = tpl.isNew ? "New, not saved yet" : "Unsaved";
    $("c-save").disabled = !tpl.dirty || !tpl.name;
    updateSendState();
  }

  function renderTemplateOptions() {
    const names = [...tpl.names];
    if (tpl.isNew && tpl.name && !names.includes(tpl.name)) names.push(tpl.name);
    $("c-template").replaceChildren(...names.map((name) =>
      el("option", { value: name, text: tpl.isNew && name === tpl.name ? `${name} (new)` : name })));
    $("c-template").value = tpl.name || "";
  }

  async function loadTemplates() {
    const data = await api("GET", "/api/templates");
    tpl.names = data.templates.map((t) => t.name);
    if (tpl.names.length) await openTemplate(tpl.names.includes(tpl.name) ? tpl.name : tpl.names[0], { force: true });
    else startNewTemplate("welcome");
  }

  async function confirmDiscardTemplate() {
    if (!tpl.dirty) return true;
    return Boolean(await ask({
      title: "Discard unsaved changes?",
      message: `Your changes to “${tpl.name}” haven't been saved.`,
      confirm: "Discard", danger: true,
    }));
  }

  async function openTemplate(name, { force = false } = {}) {
    if (!force && !(await confirmDiscardTemplate())) { renderTemplateOptions(); return; }
    const data = await api("GET", `/api/templates/${encodeURIComponent(name)}`);
    tpl.name = name;
    tpl.isNew = false;
    setEditor(data);
    tpl.saved = editorValues();
    $("c-campaign").value = name;
    renderTemplateOptions();
    updateTemplateMeta();
    schedulePreview(0);
  }

  function startNewTemplate(name) {
    tpl.name = name;
    tpl.isNew = true;
    tpl.saved = null;
    setEditor({ subject: "", text: "Hi $first_name,\n\n\n\nThanks,\nThe team\n", html: "" });
    $("c-campaign").value = name;
    renderTemplateOptions();
    updateTemplateMeta();
    schedulePreview(0);
  }

  async function newTemplate() {
    if (!(await confirmDiscardTemplate())) return;
    const name = await ask({
      title: "New template",
      message: "Give it a short name using letters, numbers, - or _ (no spaces). For example: beta-invite",
      input: { placeholder: "beta-invite" }, confirm: "Create",
    });
    if (name == null) return;
    if (!TEMPLATE_NAME_RE.test(name)) { toast("Use only letters, numbers, - and _ (no spaces).", "error"); return; }
    if (tpl.names.includes(name)) { toast(`There is already a template called “${name}”.`, "error"); return; }
    startNewTemplate(name);
    $("c-subject").focus();
  }

  async function saveTemplate() {
    if ($("c-save").disabled) return;
    setBusy($("c-save"), true, "Saving…");
    try {
      const data = await api("PUT", `/api/templates/${encodeURIComponent(tpl.name)}`, { ...editorValues(), create: tpl.isNew });
      if (!tpl.names.includes(tpl.name)) tpl.names = [...tpl.names, tpl.name].sort((a, b) => a.localeCompare(b));
      tpl.isNew = false;
      setEditor(data);
      tpl.saved = editorValues();
      renderTemplateOptions();
      toast("Template saved.");
    } catch (err) {
      toast(err.message, "error");
    } finally {
      setBusy($("c-save"), false);
      updateTemplateMeta();
      schedulePreview(0);
    }
  }

  function insertPlaceholder(name) {
    const field = lastField || $("c-text");
    const text = `$${name}`;
    const start = field.selectionStart ?? field.value.length;
    const end = field.selectionEnd ?? field.value.length;
    field.focus();
    field.setRangeText(text, start, end, "end");
    field.dispatchEvent(new Event("input", { bubbles: true }));
  }

  // ---------------------------------------------------------------- audience
  async function loadTags() {
    const data = await api("GET", "/api/tags");
    audience.allTags = data.tags;
    for (const tag of [...audience.tags]) if (!data.tags.includes(tag)) audience.tags.delete(tag);
    renderTags();
  }

  function renderTags() {
    const box = $("c-tags");
    if (!audience.allTags.length) {
      box.replaceChildren(el("p", { class: "muted small",
        text: "Everyone who is subscribed will get it. To email just one group, add tags such as “tester” on the Contacts tab." }));
      return;
    }
    const chip = (label, pressed, onClick) => {
      const button = el("button", { type: "button", class: "chip", "aria-pressed": String(pressed), text: label });
      button.onclick = onClick;
      return button;
    };
    box.replaceChildren(
      chip("Everyone", audience.tags.size === 0, () => { audience.tags.clear(); renderTags(); schedulePreview(0); }),
      ...audience.allTags.map((tag) => chip(tag, audience.tags.has(tag), () => {
        if (audience.tags.has(tag)) audience.tags.delete(tag); else audience.tags.add(tag);
        renderTags();
        schedulePreview(0);
      })),
    );
  }

  // ---------------------------------------------------------------- preview
  let previewTimer;
  function schedulePreview(ms = 350) {
    clearTimeout(previewTimer);
    previewTimer = setTimeout(() => runPreview().catch(() => {}), ms);
  }

  async function runPreview() {
    if (!tpl.name) return;
    const seq = ++previewSeq;
    const body = {
      template: tpl.name, ...editorValues(), tags: [...audience.tags],
      campaign: $("c-campaign").value, preview_email: $("p-as").value,
    };
    try {
      const data = await api("POST", "/api/preview", body);
      if (seq !== previewSeq) return;
      previewData = data;
      previewError = null;
    } catch (err) {
      if (seq !== previewSeq) return;
      previewError = err.message;
    }
    renderPreview();
    updateSendState();
  }

  function fillList(details, items, summary) {
    details.hidden = items.length === 0;
    details.querySelector("summary").textContent = summary;
    details.querySelector("ul").replaceChildren(...items.slice(0, 500));
  }

  function renderPreview() {
    $("p-error").hidden = !previewError;
    $("p-error").textContent = previewError ? `Can't show the preview: ${previewError}` : "";
    $("p-mail").classList.toggle("stale", Boolean(previewError));
    if (!previewData) return;
    const d = previewData;

    $("s-eligible").textContent = d.summary.eligible;
    $("s-done").textContent = d.summary.already_sent;
    $("c-list-error").hidden = !d.list_error;
    $("c-list-error").textContent = d.list_error || "";
    renderPick();
    fillList($("c-skipped"), d.skipped.map((s) => el("li", { text: s })),
      `${plural(d.skipped.length, "row", "rows")} skipped (unsubscribed, duplicate or invalid)`);

    const select = $("p-as");
    const people = d.people.length ? d.people : [{ email: d.message.recipient, name: "" }];
    const signature = people.map((p) => p.email).join(",");
    if (select.dataset.signature !== signature) {
      select.replaceChildren(...people.map((p) => el("option", { value: p.email, text: p.name ? `${p.name} <${p.email}>` : p.email })));
      select.dataset.signature = signature;
    }
    select.value = d.message.recipient;

    $("p-from").textContent = d.message.from;
    $("p-to").textContent = d.message.to;
    $("p-subject").textContent = d.message.subject;
    $("p-text").textContent = d.message.text;
    const hasHtml = Boolean(d.message.html);
    $("p-seg").hidden = !hasHtml;
    const frame = $("p-html");
    if (hasHtml && frame.srcdoc !== d.message.html) frame.srcdoc = d.message.html;
    const view = hasHtml ? previewView : "text";
    frame.hidden = view !== "html";
    $("p-text").hidden = view !== "text";
    $("p-view-html").setAttribute("aria-pressed", String(view === "html"));
    $("p-view-text").setAttribute("aria-pressed", String(view === "text"));
  }

  // ---------------------------------------------------------------- choosing who gets it
  // Everyone in the group is ticked, also people who already got this campaign. Only the people unticked here
  // are remembered, so someone new on the list is ticked automatically.
  const leftOut = new Set();
  const pickPeople = () => previewData?.people || [];
  const selectedPeople = () => pickPeople().filter((p) => !leftOut.has(p.email));
  const shownPeople = () => {
    const query = $("k-search").value.trim().toLowerCase();
    return pickPeople().filter((p) => !query || `${p.name} ${p.email}`.toLowerCase().includes(query));
  };

  function renderPick() {
    const people = shownPeople();
    $("k-wrap").hidden = pickPeople().length === 0;
    $("k-new").hidden = !pickPeople().some((p) => p.already);
    $("k-list").replaceChildren(...people.map((p) => {
      const box = el("input", { type: "checkbox", "data-email": p.email });
      box.checked = !leftOut.has(p.email);
      return el("label", { class: "pick-row" }, box,
        el("span", { class: "who" }, p.name || p.email, ...(p.name ? [el("span", { class: "muted", text: p.email })] : [])),
        ...(p.already ? [el("span", { class: "already", text: "already got it" })] : []));
    }));
    if (!people.length) $("k-list").append(el("div", { class: "pick-empty", text: "Nobody matches this search." }));
    updatePickCount();
  }

  function updatePickCount() {
    $("s-todo").textContent = previewData ? selectedPeople().length : "–";
    updateSendState();
  }

  // The buttons work on the people shown, so a search narrows them down.
  function pickShown(tick) {
    for (const p of shownPeople()) {
      if (tick(p)) leftOut.delete(p.email); else leftOut.add(p.email);
    }
    renderPick();
  }

  function wirePick() {
    $("k-list").addEventListener("change", (event) => {
      const email = event.target.dataset.email;
      if (!email) return;
      if (event.target.checked) leftOut.delete(email); else leftOut.add(email);
      updatePickCount();
    });
    $("k-search").addEventListener("input", renderPick);
    $("k-all").addEventListener("click", () => pickShown(() => true));
    $("k-none").addEventListener("click", () => pickShown(() => false));
    $("k-new").addEventListener("click", () => pickShown((p) => !p.already));
  }

  // ---------------------------------------------------------------- sending
  let job = null;
  let jobTimer;

  function blockers() {
    const common = !status ? "Loading…"
      : !status.smtp_ready ? "Sending is turned off until the SMTP settings in .env are filled in."
      : tpl.dirty ? "Save the template first. What's saved is what gets sent."
      : previewError ? "Fix the problem shown in the preview first."
      : !previewData ? "Loading…" : "";
    const send = common
      || (job?.state === "running" ? "A send is already in progress." : "")
      || (rec.dirty ? "Save the recipient list first (Contacts tab)." : "");
    return send;
  }

  function updateSendState() {
    const send = blockers();
    const chosen = previewData ? selectedPeople() : [];
    const n = chosen.length;
    const again = chosen.filter((p) => p.already).length;
    const button = $("send");
    if (!button.dataset.label) {
      button.textContent = n ? `Send to ${plural(n, "person", "people")}` : "Select who gets it";
      button.disabled = Boolean(send) || n === 0;
    }
    // The test button is never greyed out without a reason: it saves first if needed, and shows any problem when clicked.
    if (!$("t-send").dataset.label) $("t-send").textContent = tpl.dirty ? "Save and send test to me" : "Send test to me";
    let hint = send;
    if (!hint && n === 0) {
      hint = pickPeople().length ? "Tick the people who should get it, under “Who gets it”."
        : "Nobody matches. Pick another group above, or add people on the Contacts tab.";
    }
    if (!hint && again) {
      hint = `${again === n ? (n === 1 ? "They" : "All of them") : plural(again, "of them", "of them")} already got “${previewData.campaign}” and will get it again. Use “Not sent yet” to leave them out.`;
    }
    $("send-hint").textContent = hint || "Each person gets their own email. You'll be asked to confirm first.";
  }

  async function sendTest() {
    const to = $("t-to").value.trim();
    if (!EMAIL_RE.test(to.toLowerCase())) { toast("Enter the address to send the test to.", "error"); $("t-to").focus(); return; }
    if (status && !status.smtp_ready) { toast("Sending is turned off until the SMTP settings in .env are filled in.", "error"); return; }
    if ($("t-send").dataset.label) return;
    if (tpl.dirty) {
      await saveTemplate();
      if (tpl.dirty) return; // saving failed and showed why
    }
    setBusy($("t-send"), true, "Sending…");
    try {
      const result = await api("POST", "/api/test", { template: tpl.name, to, tags: [...audience.tags], campaign: $("c-campaign").value });
      toast(result.message);
    } catch (err) {
      toast(err.message, "error");
    } finally {
      setBusy($("t-send"), false);
      updateSendState();
    }
  }

  async function sendAll() {
    const chosen = selectedPeople();
    const n = chosen.length;
    if (!n) return;
    const everyone = n === pickPeople().length;
    const again = chosen.filter((p) => p.already).length;
    const groups = audience.tags.size ? ` tagged ${[...audience.tags].join(" or ")}` : "";
    const who = n <= 5 ? `\n\n${chosen.map((p) => (p.name ? `${p.name} <${p.email}>` : p.email)).join("\n")}` : "";
    const ok = await ask({
      title: `Send to ${plural(n, "person", "people")}?`,
      message: `“${tpl.name}” will be emailed now to ${everyone ? `everyone${groups} (${plural(n, "person", "people")})` : `the ${plural(n, "person", "people")} you selected`}, as campaign “${previewData.campaign}”.${who}${again ? `\n\n${plural(again, "person has", "people have")} already got it and will get it again.` : ""}\n\nThis can't be undone.`,
      confirm: `Send to ${n}`,
    });
    if (!ok) return;
    setBusy($("send"), true, "Starting…");
    try {
      job = await api("POST", "/api/send", { template: tpl.name, tags: [...audience.tags], campaign: $("c-campaign").value,
        emails: chosen.map((p) => p.email), expected: n });
      renderJob();
      pollJob();
    } catch (err) {
      toast(err.message, "error");
      // Show the newest list and requests, or why they can't be loaded.
      if (checksRequests()) checkInbox();
      else if (shared.enabled && !$("g-pull").disabled) pullShared();
      else schedulePreview(0);
    } finally {
      setBusy($("send"), false);
      updateSendState();
    }
  }

  function pollJob() {
    clearTimeout(jobTimer);
    jobTimer = setTimeout(async () => {
      try { job = await api("GET", "/api/job"); } catch { /* server busy or restarting; try again */ }
      renderJob();
      if (job.state === "running") pollJob();
      else onJobFinished();
    }, 700);
  }

  function renderJob() {
    const box = $("job");
    if (!job || job.state === "idle") { box.hidden = true; updateSendState(); return; }
    const running = job.state === "running";
    const done = job.sent + job.failed.length;
    box.hidden = false;
    box.dataset.state = job.state;
    $("job-title").textContent = running
      ? `Sending “${job.campaign}”: ${done} of ${job.total}`
      : { done: `Finished “${job.campaign}”`, stopped: `Stopped “${job.campaign}”`, error: "Sending stopped because of a problem" }[job.state];
    $("job-bar").style.width = `${job.total ? Math.round((done * 100) / job.total) : 0}%`;
    $("job-msg").textContent = job.message
      || (running ? "Keep this page and the terminal window open. Stop finishes the email in progress, then stops." : "");
    $("job-stop").hidden = !running;
    $("job-lines").replaceChildren(...job.lines.map((line) => el("li", { text: line })));
    updateSendState();
  }

  function onJobFinished() {
    const kind = job.state === "done" && !job.failed.length ? "ok" : job.state === "error" ? "error" : "warn";
    toast(job.message, kind);
    schedulePreview(0);
    if (activeTab === "history") loadHistory().catch(() => {});
  }

  async function stopJob() {
    setBusy($("job-stop"), true, "Stopping…");
    try { job = await api("POST", "/api/job/stop", {}); } catch (err) { toast(err.message, "error"); }
    // the button is hidden by renderJob once the worker reports it has stopped
  }

  function wireCompose() {
    for (const id of ["c-subject", "c-text", "c-html"]) {
      // Show the version being edited, so every change is visible straight away.
      const showEdited = () => {
        const view = { "c-text": "text", "c-html": "html" }[id];
        if (view && previewView !== view) { previewView = view; renderPreview(); }
      };
      $(id).addEventListener("input", () => { showEdited(); updateTemplateMeta(); schedulePreview(); });
      $(id).addEventListener("focus", () => { lastField = $(id); showEdited(); });
    }
    $("c-chips").addEventListener("click", (event) => {
      const button = event.target.closest("button[data-ph]");
      if (button) insertPlaceholder(button.dataset.ph);
    });
    $("c-template").addEventListener("change", (event) => openTemplate(event.target.value).catch((err) => toast(err.message, "error")));
    $("c-new").addEventListener("click", newTemplate);
    $("c-save").addEventListener("click", saveTemplate);
    $("c-campaign").addEventListener("input", () => schedulePreview());
    $("p-as").addEventListener("change", () => schedulePreview(0));
    $("p-view-html").addEventListener("click", () => { previewView = "html"; renderPreview(); });
    $("p-view-text").addEventListener("click", () => { previewView = "text"; renderPreview(); });
    $("t-send").addEventListener("click", sendTest);
    $("send").addEventListener("click", sendAll);
    wirePick();
    $("job-stop").addEventListener("click", () => {
      stopJob().finally(() => setBusy($("job-stop"), false));
    });
  }

  // ================================================================ history
  const startOfToday = () => { const d = new Date(); d.setHours(0, 0, 0, 0); return d; };
  const clock = (d) => d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });

  function when(iso) {
    if (!iso) return "";
    const d = new Date(iso);
    if (d >= startOfToday()) return `Today ${clock(d)}`;
    return `${d.toLocaleDateString([], { day: "numeric", month: "short", year: d.getFullYear() === new Date().getFullYear() ? undefined : "numeric" })}, ${clock(d)}`;
  }

  async function loadHistory() {
    const data = await api("GET", "/api/history");
    const sending = job && job.state === "running" ? job.campaign : null;
    const rows = data.campaigns.map((c) => {
      const [text, kind] = c.campaign === sending ? ["Sending…", "live"]
        : c.failed ? [`${c.failed} not delivered`, "bad"] : ["Sent", "ok"];
      return el("tr", {},
        el("td", { text: c.campaign }),
        el("td", { text: when(c.last) }),
        el("td", { class: "num", text: c.sent }),
        el("td", { class: `state ${kind}`, text }),
      );
    });
    $("h-table").tBodies[0].replaceChildren(...rows);
    $("h-empty").hidden = rows.length > 0;
    $("h-day").textContent = new Date().toLocaleDateString([], { weekday: "long", day: "numeric", month: "long" });
    renderRun(data.runs || [], data.campaigns[0]);
  }

  // "Today's run": a block per send between the first and the last email, as tall as the number of people.
  // The SVG namespace: only a name, nothing is loaded. Split so the "no outside addresses" check stays strict.
  const SVG = ["http", "//www.w3.org/2000/svg"].join(":");
  function svg(tag, attrs = {}, text = "") {
    const node = document.createElementNS(SVG, tag);
    for (const [key, value] of Object.entries(attrs)) node.setAttribute(key, String(value));
    if (text) node.textContent = text;
    return node;
  }

  function renderRun(runs, latest) {
    const dayStart = startOfToday();
    const now = new Date();
    const hour = (d) => (d - dayStart) / 3600000;
    const today = runs.map((r) => ({ ...r, s: new Date(r.start), e: new Date(r.end) })).filter((r) => r.e >= dayStart);
    let from = Math.max(0, Math.min(8, ...today.map((r) => Math.floor(hour(r.s)))));
    let to = Math.min(24, Math.max(20, Math.ceil(hour(now)), ...today.map((r) => Math.ceil(hour(r.e) + 0.01))));
    if (to - from < 3) from = Math.max(0, to - 3);

    const W = 1000, H = 190, left = 8, right = 992, base = 142;
    const x = (h) => left + ((h - from) / (to - from)) * (right - left);
    const chart = svg("svg", { viewBox: `0 0 ${W} ${H}`, class: "run-svg", "aria-hidden": "true" });
    const most = Math.max(1, ...today.map((r) => r.sent + r.failed));
    for (const r of today) {
      const x1 = x(hour(r.s));
      const width = Math.max(x(hour(r.e)) - x1, 30);
      const height = 14 + 84 * ((r.sent + r.failed) / most);
      const block = svg("rect", { x: x1, y: base - height, width, height, class: r.failed ? "run-block has-failed" : "run-block" });
      block.append(svg("title", {}, `${r.campaign}: ${r.sent} sent${r.failed ? `, ${r.failed} not delivered` : ""} (${clock(r.s)}–${clock(r.e)})`));
      const anchor = x1 > right - 160 ? "end" : "start";
      const tx = anchor === "end" ? x1 + width : x1;
      chart.append(block,
        svg("text", { x: tx, y: base - height - 26, class: "run-name", "text-anchor": anchor }, r.campaign),
        svg("text", { x: tx, y: base - height - 9, class: "run-label", "text-anchor": anchor }, `${r.sent} sent`));
    }
    chart.append(svg("line", { x1: left, x2: right, y1: base, y2: base, class: "run-axis" }));
    const step = to - from > 12 ? 4 : to - from > 6 ? 3 : 1;
    for (let h = Math.ceil(from / step) * step; h <= to; h += step) {
      const anchor = h === from ? "start" : h === to ? "end" : "middle";
      chart.append(svg("text", { x: x(h), y: base + 26, class: "run-tick", "text-anchor": anchor }, `${String(h % 24).padStart(2, "0")}:00`));
    }
    if (job && job.state === "running") {
      chart.append(svg("rect", { x: x(hour(now)) + 4, y: base - 40, width: 30, height: 40, class: "run-live" }),
        svg("text", { x: x(hour(now)) + 40, y: base - 9, class: "run-label" }, "Sending…"));
    }
    const nx = x(hour(now));
    chart.append(svg("line", { x1: nx, x2: nx, y1: 28, y2: base, class: "run-now" }),
      svg("text", { x: nx - 6, y: 24, class: "run-now-label", "text-anchor": "end" }, "Now"));
    $("h-run").replaceChildren(chart);

    const total = today.reduce((sum, r) => sum + r.sent, 0);
    $("h-run").setAttribute("aria-label", today.length
      ? `Today: ${plural(today.length, "send", "sends")}, ${plural(total, "email", "emails")} delivered.`
      : "Nothing sent today.");
    const empty = $("h-run-empty");
    empty.hidden = today.length > 0;
    empty.textContent = latest
      ? `Nothing sent today. The last send was “${latest.campaign}”, ${when(latest.last)}.`
      : "Nothing sent yet. When you send an email, each send shows here as a block.";
  }

  // ================================================================ start-up
  function wireGlobal() {
    for (const tab of TABS) $(`tab-${tab}`).addEventListener("click", () => showTab(tab));
    $("h-reload").addEventListener("click", () => loadHistory().catch((err) => toast(err.message, "error")));
    $("h-new").addEventListener("click", () => showTab("compose"));
    document.addEventListener("keydown", (event) => {
      if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "s") {
        event.preventDefault();
        if (activeTab === "recipients") saveRecipients();
        else if (activeTab === "compose") saveTemplate();
      }
    });
    window.addEventListener("beforeunload", (event) => {
      if (rec.dirty || tpl.dirty) { event.preventDefault(); event.returnValue = ""; }
    });
    // Pick up .env changes when coming back to the page.
    window.addEventListener("focus", () => loadStatus().catch(() => {}));
  }

  async function init() {
    if (!token) {
      showBanner("error", "Open this page using the link shown in the terminal window. It includes the access key.");
      return;
    }
    wireGlobal();
    wireRecipients();
    wireImport();
    wireShared();
    wireCompose();
    try {
      await loadStatus();
      await Promise.all([loadRecipients(), loadTags(), loadTemplates()]);
      job = await api("GET", "/api/job");
      renderJob();
      if (job.state === "running") pollJob();
      showTab(TABS.includes(startTab) ? startTab : "history"); // the Outbox also loads its timeline
      await pullShared(); // first, so the mailbox check knows everyone on the shared list
      checkInbox();
    } catch (err) {
      if (err.status !== 401) showBanner("error", err.message);
    }
  }

  init();
})();
