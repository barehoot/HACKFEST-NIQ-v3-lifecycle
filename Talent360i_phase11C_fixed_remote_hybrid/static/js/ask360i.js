(() => {
  const root = document.querySelector(".ask360i");
  if (!root) return;
  const find = (selector) => root.querySelector(selector);
  const panel = find("dialog");
  const form = find(".ask360i-input");
  const input = find("textarea");
  const send = form.querySelector("button");
  const status = find(".ask360i-status");
  const retry = find(".ask360i-retry");
  const thread = find(".ask360i-thread");
  const welcome = find(".ask360i-welcome");
  const scroller = find(".ask360i-scroll");
  const expand = find("[data-ask-expand]");
  const assist = find('[data-ask-mode="assist"]');
  const act = find('[data-ask-mode="act"]');
  const confirmation = find(".ask360i-confirmation");
  const storageKey = "talent360i.ask360i.conversation";
  const page = root.dataset.page;
  let context;
  let messages = [];
  let actMessages = [];
  let mode = "assist";
  let pendingAction;
  let controller;
  let loadingContext = false;
  let onRetry;
  let opener;

  function removeSaved() {
    try { sessionStorage.removeItem(storageKey); } catch { /* Private browsing can disable storage. */ }
  }

  function save() {
    if (!context || context.restricted) return;
    try { sessionStorage.setItem(storageKey, JSON.stringify({scope: context.scope, messages})); } catch { /* The open conversation still works. */ }
  }

  function element(tag, text, className) {
    const node = document.createElement(tag);
    if (text) node.textContent = text;
    if (className) node.className = className;
    return node;
  }

  function source(href, label = "View source") {
    if (typeof href !== "string" || !/^\/(?![\/\\])[a-z0-9/_-]+$/i.test(href)) return "";
    const link = element("a", label);
    link.href = href;
    return link;
  }

  function icon(name) {
    const ns = "http://www.w3.org/2000/svg";
    const svg = document.createElementNS(ns, "svg");
    const use = document.createElementNS(ns, "use");
    svg.setAttribute("class", "workspace-icon");
    svg.setAttribute("viewBox", "0 0 24 24");
    svg.setAttribute("aria-hidden", "true");
    use.setAttribute("href", "#ws-" + name);
    svg.append(use);
    return svg;
  }

  function suggestionIcon(prompt) {
    if (/notif|approve|check/i.test(prompt)) return "check";
    if (/summar|explain|what can/i.test(prompt)) return "file";
    if (/schedule|booking|slot/i.test(prompt)) return "calendar";
    if (/skills|gap|coverage/i.test(prompt)) return "target";
    if (/learn|train|prepare|development/i.test(prompt)) return "trend";
    return "activity";
  }

  function renderSuggestions() {
    const suggestions = find(".ask360i-suggestions");
    suggestions.replaceChildren();
    const prompts = (mode === "act" ? context?.actions : context?.prompts) || [];
    for (const prompt of prompts) {
      const button = element("button");
      button.type = "button";
      button.append(icon(suggestionIcon(prompt)), element("span", prompt));
      button.addEventListener("click", () => mode === "act" ? prepareAction(prompt) : submitQuestion(prompt));
      suggestions.append(button);
    }
    const next = find(".ask360i-next");
    next.hidden = mode === "act" || !context?.next_action;
    if (!next.hidden) {
      next.replaceChildren(element("strong", "Suggested next step"), document.createElement("br"),
        source(context.next_action.href, context.next_action.text));
    }
  }

  function renderThread() {
    thread.replaceChildren();
    const activeMessages = mode === "act" ? actMessages : messages;
    welcome.hidden = mode === "assist" && activeMessages.length > 0;
    for (const item of activeMessages) {
      const article = element("article", "", "ask360i-message " + (item.role === "user" ? "user" : "assistant"));
      article.setAttribute("aria-label", item.role === "user" ? "Your question" : "Ask 360i response");
      article.append(element("p", item.text));
      if (item.facts?.length) {
        const list = element("ul", "", "ask360i-facts");
        for (const fact of item.facts) {
          const row = element("li");
          row.append(element("strong", fact.title), element("p", fact.detail), source(fact.href));
          list.append(row);
        }
        article.append(list);
      }
      thread.append(article);
    }
    confirmation.hidden = mode !== "act" || !pendingAction;
    if (!confirmation.hidden) {
      find(".ask360i-confirm-title").textContent = pendingAction.title;
      find(".ask360i-confirm-detail").textContent = pendingAction.detail;
    }
    scroller.scrollTop = scroller.scrollHeight;
  }

  function setStatus(message = "", action) {
    status.textContent = message;
    onRetry = action;
    retry.hidden = !action;
  }

  function updateInput() {
    input.disabled = !context || context.restricted;
    send.disabled = input.disabled || Boolean(controller) || !input.value.trim();
    assist.disabled = Boolean(controller);
    act.disabled = Boolean(controller);
    find("[data-ask-new]").disabled = mode === "act" && Boolean(controller);
    confirmation.querySelectorAll("button").forEach(button => { button.disabled = Boolean(controller); });
  }

  function setMode(nextMode) {
    if (controller || (nextMode === "act" && !context?.actions?.length)) return;
    mode = nextMode;
    assist.setAttribute("aria-pressed", String(mode === "assist"));
    act.setAttribute("aria-pressed", String(mode === "act"));
    input.value = "";
    input.placeholder = mode === "act" ? "Describe a task to prepare…" : "Ask about your workspace…";
    send.textContent = mode === "act" ? "Prepare" : "Send";
    welcome.querySelector("h3").textContent = mode === "act" ? "What would you like to do?" : "How can I help you today?";
    renderSuggestions();
    renderThread();
    if (!context?.restricted) setStatus();
    updateInput();
  }

  async function request(url, options) {
    const response = await fetch(url, {credentials: "same-origin", cache: "no-store", ...options});
    if (response.redirected || response.status === 401 || response.status === 409) {
      context = undefined;
      messages = [];
      actMessages = [];
      pendingAction = undefined;
      act.hidden = true;
      removeSaved();
      renderThread();
      throw new Error("workspace");
    }
    if (response.status === 410) throw new Error("expired");
    if (!response.ok) throw new Error("request");
    return response.json();
  }

  async function loadContext() {
    if (controller || loadingContext) return;
    loadingContext = true;
    setStatus("Loading your workspace…");
    try {
      context = await request("/ask360i/context?" + new URLSearchParams({page}));
      const breadcrumb = document.querySelector(".finance-breadcrumb")?.textContent.trim();
      const currentPage = context.page === "Workspace" ? breadcrumb || context.page : context.page;
      find(".ask360i-context").textContent = context.role + " · " + currentPage;
      act.hidden = !context.actions?.length;
      try {
        const saved = JSON.parse(sessionStorage.getItem(storageKey) || "null");
        if (!context.restricted && saved?.scope === context.scope) messages = saved.messages.slice(-16);
        else if (saved && saved.scope !== context.scope) removeSaved();
      } catch { /* Ignore corrupt or unavailable storage. */ }
      setMode("assist");
      setStatus(context.restricted ? "Guidance is paused inside the assessment workspace. Return to your dashboard to continue." : "");
    } catch {
      setStatus("The assistant could not load your workspace. Reopen it or try again.", loadContext);
    } finally {
      loadingContext = false;
      updateInput();
    }
  }

  async function runAction(endpoint, fields, loading, applyResult) {
    if (controller || mode !== "act" || !context?.actions?.length) return;
    const current = new AbortController();
    controller = current;
    setStatus(loading);
    updateInput();
    try {
      const result = await request("/ask360i/act/" + endpoint, {
        method: "POST", signal: current.signal,
        headers: {"Content-Type": "application/json", "X-CSRF-Token": root.dataset.csrf},
        body: JSON.stringify({scope: context.scope, ...fields}),
      });
      applyResult(result);
      actMessages = [...actMessages, {role: "assistant", text: result.message}].slice(-16);
      renderThread();
      setStatus();
    } catch (error) {
      pendingAction = undefined;
      renderThread();
      if (error.message === "workspace") setStatus("Your workspace session changed. Reload this page to continue.");
      else if (error.message === "expired") setStatus("This action expired or was already closed. Prepare it again.");
      else setStatus(endpoint === "confirm"
        ? "Could not verify the result. Check Notifications before trying again."
        : "The action could not be prepared. Try again.");
    } finally {
      controller = undefined;
      updateInput();
    }
  }

  function prepareAction(question) {
    if (controller || !context?.actions?.length || !question.trim()) return;
    pendingAction = undefined;
    actMessages = [...actMessages, {role: "user", text: question}].slice(-16);
    input.value = "";
    renderThread();
    runAction("prepare", {page, question}, "Preparing action…", (result) => { pendingAction = result.confirmation; });
  }

  function confirmAction(decision) {
    if (!pendingAction) return;
    runAction("confirm", {token: pendingAction.token, decision}, decision === "confirm" ? "Applying confirmed action…" : "Cancelling action…", (result) => {
      pendingAction = undefined;
      if (typeof result.unread !== "number") return;
      const notification = document.querySelector(".top-bell");
      if (!notification) return;
      const badge = notification.querySelector(".dot");
      if (!result.unread) badge?.remove();
      else if (badge) badge.textContent = result.unread < 100 ? result.unread : "99+";
      notification.setAttribute("aria-label", result.unread ? "Notifications: " + result.unread + " unread" : "Notifications");
    });
  }

  async function submitQuestion(question, repeat = false) {
    if (!context || context.restricted || controller || !question.trim()) return;
    const history = (repeat ? messages.slice(0, -1) : messages).filter(item => item.role === "user").slice(-4)
      .map(item => item.text.slice(0, 500));
    if (!repeat) {
      messages = [...messages, {role: "user", text: question}].slice(-16);
      input.value = "";
      save();
    }
    renderThread();
    setStatus("Checking your workspace…");
    const current = new AbortController();
    controller = current;
    updateInput();
    try {
      const result = await request("/ask360i/chat", {
        method: "POST", signal: current.signal,
        headers: {"Content-Type": "application/json", "X-CSRF-Token": root.dataset.csrf},
        body: JSON.stringify({page, question, history, scope: context.scope}),
      });
      if (controller !== current) return;
      messages = [...messages, {role: "assistant", text: result.message, facts: result.facts}].slice(-16);
      save();
      renderThread();
      setStatus();
    } catch (error) {
      if (controller !== current) return;
      if (error.message === "workspace") setStatus("Your workspace session changed. Reload this page to continue.");
      else setStatus("The assistant could not answer this question. Try again.", () => submitQuestion(question, true));
    } finally {
      if (controller === current) {
        controller = undefined;
        updateInput();
      }
    }
  }

  root.querySelectorAll("[data-ask-open]").forEach((button) => button.addEventListener("click", () => {
    opener = button;
    panel.showModal();
    if (!context) loadContext();
  }));
  find("[data-ask-close]").addEventListener("click", () => panel.close());
  panel.addEventListener("close", () => opener?.focus());
  expand.addEventListener("click", () => {
    const expanded = panel.toggleAttribute("data-expanded");
    const label = expanded ? "Restore assistant width" : "Expand assistant";
    expand.setAttribute("aria-pressed", String(expanded));
    expand.setAttribute("aria-label", label);
    expand.title = label;
  });
  find("[data-ask-new]").addEventListener("click", () => {
    if (mode === "act") {
      if (pendingAction) {
        confirmAction("cancel");
        return;
      }
      actMessages = [];
      input.value = "";
      renderThread();
      setStatus();
      updateInput();
      return;
    }
    controller?.abort();
    controller = undefined;
    messages = [];
    input.value = "";
    removeSaved();
    renderThread();
    if (context && !context.restricted) setStatus();
    updateInput();
  });
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    if (mode === "act") prepareAction(input.value.trim());
    else submitQuestion(input.value.trim());
  });
  assist.addEventListener("click", () => setMode("assist"));
  act.addEventListener("click", () => setMode("act"));
  find("[data-ask-confirm]").addEventListener("click", () => confirmAction("confirm"));
  find("[data-ask-cancel]").addEventListener("click", () => confirmAction("cancel"));
  input.addEventListener("input", updateInput);
  retry.addEventListener("click", () => onRetry?.());
  document.querySelector('form[action="/logout"]')?.addEventListener("submit", removeSaved);
})();
