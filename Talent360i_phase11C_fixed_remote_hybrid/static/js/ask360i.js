(() => {
  // Ask 360i: one conversation that answers from the user's workspace and proposes actions the
  // user confirms. Not rendered on assessment pages (see base.html).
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
  const confirmation = find(".ask360i-confirmation");
  const storageKey = "talent360i.ask360i.conversation";
  const page = root.dataset.page;
  let context;
  let messages = [];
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

  function link(href, label = "View source") {
    if (typeof href !== "string" || !/^\/(?![\/\\])[a-z0-9/_?=&.-]*$/i.test(href)) return "";
    const anchor = element("a", label);
    anchor.href = href;
    return anchor;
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
    if (/notif|approve|check|mark/i.test(prompt)) return "check";
    if (/book|start|regenerate|enrol/i.test(prompt)) return "bolt";
    if (/summar|explain|what can/i.test(prompt)) return "file";
    if (/schedule|booking|slot/i.test(prompt)) return "calendar";
    if (/skills|gap|coverage/i.test(prompt)) return "target";
    if (/learn|train|prepare|development/i.test(prompt)) return "trend";
    return "activity";
  }

  function renderSuggestions() {
    const suggestions = find(".ask360i-suggestions");
    suggestions.replaceChildren();
    for (const prompt of context?.prompts || []) {
      const button = element("button");
      button.type = "button";
      button.append(icon(suggestionIcon(prompt)), element("span", prompt));
      button.addEventListener("click", () => {
        if (prompt.endsWith("…")) {  // needs a name: let the user finish the sentence
          input.value = prompt.slice(0, -1);
          input.focus();
          updateInput();
        } else submitQuestion(prompt);
      });
      suggestions.append(button);
    }
    const next = find(".ask360i-next");
    next.hidden = !context?.next_action;
    if (!next.hidden) {
      next.replaceChildren(element("strong", "Suggested next step"), document.createElement("br"),
        link(context.next_action.href, context.next_action.text));
    }
  }

  function renderThread() {
    thread.replaceChildren();
    welcome.hidden = messages.length > 0;
    for (const item of messages) {
      const article = element("article", "", "ask360i-message " + (item.role === "user" ? "user" : "assistant"));
      article.setAttribute("aria-label", item.role === "user" ? "Your message" : "Ask 360i response");
      article.append(element("p", item.text));
      if (item.facts?.length) {
        const list = element("ul", "", "ask360i-facts");
        for (const fact of item.facts) {
          const row = element("li");
          row.append(element("strong", fact.title), element("p", fact.detail), link(fact.href));
          list.append(row);
        }
        article.append(list);
      }
      if (item.open) article.append(link(item.open.href, item.open.label));
      if (item.role !== "user" && item.offline) article.append(element("small", "AI offline · rules-based reply", "ask360i-badge"));
      thread.append(article);
    }
    confirmation.hidden = !pendingAction;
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
    confirmation.querySelectorAll("button").forEach(button => { button.disabled = Boolean(controller); });
  }

  function addMessage(message) {
    messages = [...messages, message].slice(-16);
    save();
    renderThread();
  }

  async function request(url, options) {
    const response = await fetch(url, {credentials: "same-origin", cache: "no-store", ...options});
    if (response.redirected || response.status === 401 || response.status === 409) {
      context = undefined;
      messages = [];
      pendingAction = undefined;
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
      try {
        const saved = JSON.parse(sessionStorage.getItem(storageKey) || "null");
        if (!context.restricted && saved?.scope === context.scope) messages = saved.messages.slice(-16);
        else if (saved && saved.scope !== context.scope) removeSaved();
      } catch { /* Ignore corrupt or unavailable storage. */ }
      renderSuggestions();
      renderThread();
      setStatus(context.restricted ? "Ask 360i is off inside assessments. Return to your dashboard to continue." : "");
    } catch {
      setStatus("The assistant could not load your workspace. Reopen it or try again.", loadContext);
    } finally {
      loadingContext = false;
      updateInput();
    }
  }

  async function submitQuestion(question, repeat = false) {
    if (!context || context.restricted || controller || !question.trim()) return;
    const history = (repeat ? messages.slice(0, -1) : messages).slice(-6)
      .map(item => (item.role === "user" ? "User: " : "Ask 360i: ") + item.text).map(text => text.slice(0, 500));
    if (!repeat) {
      input.value = "";
      addMessage({role: "user", text: question});
    }
    pendingAction = undefined;
    renderThread();
    setStatus("Thinking…");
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
      pendingAction = result.confirmation;
      addMessage({role: "assistant", text: result.message, facts: result.facts, open: result.open,
                  offline: result.ai === false && !result.confirmation && result.facts?.length > 0});
      setStatus();
    } catch (error) {
      if (controller !== current) return;
      if (error.message === "workspace") setStatus("Your workspace session changed. Reload this page to continue.");
      else setStatus("The assistant could not answer this. Try again.", () => submitQuestion(question, true));
    } finally {
      if (controller === current) {
        controller = undefined;
        updateInput();
      }
    }
  }

  async function confirmAction(decision) {
    if (!pendingAction || controller) return;
    const current = new AbortController();
    controller = current;
    setStatus(decision === "confirm" ? "Working on it…" : "Cancelling…");
    updateInput();
    try {
      const result = await request("/ask360i/act/confirm", {
        method: "POST", signal: current.signal,
        headers: {"Content-Type": "application/json", "X-CSRF-Token": root.dataset.csrf},
        body: JSON.stringify({scope: context.scope, token: pendingAction.token, decision}),
      });
      pendingAction = undefined;
      addMessage({role: "assistant", text: result.message, open: result.open});
      if (typeof result.unread === "number") updateBell(result.unread);
      setStatus();
    } catch (error) {
      pendingAction = undefined;
      renderThread();
      if (error.message === "workspace") setStatus("Your workspace session changed. Reload this page to continue.");
      else if (error.message === "expired") setStatus("This action expired or was already closed. Ask again.");
      else setStatus("Could not confirm the result. Check the page before trying again.");
    } finally {
      controller = undefined;
      updateInput();
    }
  }

  function updateBell(unread) {
    const notification = document.querySelector(".top-bell");
    if (!notification) return;
    const badge = notification.querySelector(".dot");
    if (!unread) badge?.remove();
    else if (badge) badge.textContent = unread < 100 ? unread : "99+";
    notification.setAttribute("aria-label", unread ? "Notifications: " + unread + " unread" : "Notifications");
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
    // An unconfirmed action is simply dropped: nothing ran, and its token expires on the server.
    controller?.abort();
    controller = undefined;
    messages = [];
    pendingAction = undefined;
    input.value = "";
    removeSaved();
    renderThread();
    if (context && !context.restricted) setStatus();
    updateInput();
  });
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    submitQuestion(input.value.trim());
  });
  input.addEventListener("keydown", (event) => {
    if (event.key === "Enter" && !event.shiftKey) {
      event.preventDefault();
      submitQuestion(input.value.trim());
    }
  });
  find("[data-ask-confirm]").addEventListener("click", () => confirmAction("confirm"));
  find("[data-ask-cancel]").addEventListener("click", () => confirmAction("cancel"));
  input.addEventListener("input", updateInput);
  retry.addEventListener("click", () => onRetry?.());
  document.querySelector('form[action="/logout"]')?.addEventListener("submit", removeSaved);
})();
