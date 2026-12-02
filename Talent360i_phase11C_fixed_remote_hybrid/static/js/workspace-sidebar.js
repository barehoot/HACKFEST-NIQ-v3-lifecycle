(() => {
  const root = document.documentElement;
  const storageKey = "talent360i.sidebar.pinned";
  try {
    if (localStorage.getItem(storageKey) === "false") root.dataset.sidebarPinned = "false";
  } catch {
    // Use the default expanded layout when storage is unavailable.
  }

  document.addEventListener("DOMContentLoaded", () => {
    const sidebar = document.getElementById("sidebar");
    if (!sidebar) return;  // exam mode: a proctored test page has no sidebar
    const pin = sidebar.querySelector(".sidebar-pin");
    const desktop = matchMedia("(min-width: 761px)");
    const tooltip = document.createElement("div");
    tooltip.className = "sidebar-tooltip";
    tooltip.setAttribute("aria-hidden", "true");
    document.body.appendChild(tooltip);

    const collapsed = () => desktop.matches && root.dataset.sidebarPinned === "false";
    const tooltipTarget = (target) => target.closest(".sidebar-group-links a, .sidebar-pin");
    const hideTooltip = () => tooltip.classList.remove("is-visible");
    const showTooltip = (target) => {
      const link = tooltipTarget(target);
      const label = link?.getAttribute("aria-label") || link?.querySelector(".sidebar-link-label")?.textContent;
      if (!desktop.matches || !label || (link !== pin && !collapsed())) return;
      tooltip.textContent = label.trim();
      const rect = link.getBoundingClientRect();
      const halfHeight = tooltip.offsetHeight / 2;
      const anchor = rect.top + rect.height / 2;
      const center = Math.max(6 + halfHeight, Math.min(innerHeight - 6 - halfHeight, anchor));
      tooltip.style.top = `${center}px`;
      tooltip.style.left = `${sidebar.getBoundingClientRect().right + 7}px`;
      tooltip.style.setProperty("--sidebar-tooltip-anchor", `${anchor - center}px`);
      tooltip.classList.add("is-visible");
    };

    const renderPin = () => {
      const pinned = root.dataset.sidebarPinned !== "false";
      const label = pinned ? "Unpin sidebar" : "Pin sidebar";
      pin.setAttribute("aria-label", label);
      pin.setAttribute("aria-pressed", String(pinned));
    };
    renderPin();
    pin.hidden = false;
    pin.addEventListener("click", () => {
      const pinned = root.dataset.sidebarPinned === "false";
      root.dataset.sidebarPinned = String(pinned);
      hideTooltip();
      renderPin();
      try { localStorage.setItem(storageKey, String(pinned)); } catch { /* Current page still updates. */ }
    });
    sidebar.addEventListener("pointerleave", hideTooltip);
    sidebar.addEventListener("pointerover", (event) => {
      if (event.pointerType === "mouse") showTooltip(event.target);
    });
    sidebar.addEventListener("pointerout", (event) => {
      const link = tooltipTarget(event.target);
      if (link && !link.contains(event.relatedTarget)) hideTooltip();
    });
    sidebar.addEventListener("focusin", (event) => showTooltip(event.target));
    sidebar.addEventListener("focusout", hideTooltip);
    sidebar.addEventListener("scroll", hideTooltip, true);
    sidebar.addEventListener("keydown", (event) => {
      if (event.key === "Escape") hideTooltip();
    });
    window.addEventListener("resize", hideTooltip);

    sidebar.querySelectorAll(".sidebar-group").forEach((group) => {
      const button = group.querySelector(".sidebar-group-toggle");
      const links = document.getElementById(button.getAttribute("aria-controls"));
      const active = links.querySelector("a.active");
      const groupKey = `talent360i.sidebar.group.${links.id}`;
      const setExpanded = (expanded) => {
        button.setAttribute("aria-expanded", String(expanded));
        group.toggleAttribute("data-group-collapsed", !expanded);
      };

      if (active) {
        active.setAttribute("aria-current", "page");
      } else {
        try { setExpanded(sessionStorage.getItem(groupKey) !== "false"); } catch { /* Groups start open. */ }
      }
      button.addEventListener("click", () => {
        const expanded = button.getAttribute("aria-expanded") !== "true";
        setExpanded(expanded);
        try { sessionStorage.setItem(groupKey, String(expanded)); } catch { /* Current page still updates. */ }
      });
    });
  });
})();
