(function () {
  if (window.__tousteoNavHierarchyV4) return;
  window.__tousteoNavHierarchyV4 = true;

  const FLAG_KEY = "tousteo_from_debug_stop_v1";
  const params = new URLSearchParams(location.search);
  const hasStopParam = params.has("stop_id");
  const refUrl = document.referrer ? new URL(document.referrer, location.origin) : null;
  const cameFromDebug = Boolean(refUrl && refUrl.pathname.startsWith("/debug"));

  try {
    if (location.pathname === "/" && hasStopParam && cameFromDebug) {
      sessionStorage.setItem(FLAG_KEY, "1");
      history.replaceState({ __tousteoNav: true, level: 1, fromDebugStop: true }, "", location.href);
    } else if (location.pathname === "/" && !hasStopParam) {
      sessionStorage.removeItem(FLAG_KEY);
      if (!history.state || !history.state.__tousteoNav) {
        history.replaceState({ __tousteoNav: true, level: 0, tag: "home" }, "", location.href);
      }
    } else if (!history.state || !history.state.__tousteoNav) {
      history.replaceState({ __tousteoNav: true, level: 0, tag: "init" }, "", location.href);
    }
  } catch (e) {}

  let currentLevel = (history.state && Number(history.state.level)) || 0;
  let ignoreNextPop = false;
  const openModals = new Set();

  function pushLevel(level, tag) {
    if (ignoreNextPop) return;
    try {
      history.pushState({ __tousteoNav: true, level, tag }, "", location.href);
      currentLevel = level;
    } catch (e) {}
  }

  function closeTopModalOnly() {
    const arr = Array.from(openModals);
    if (!arr.length) return false;
    const el = arr[arr.length - 1];
    openModals.delete(el);
    if (el && el.style) el.style.display = "none";
    if (el && el.classList) el.classList.remove("open", "active", "show");
    if (el && typeof el.close === "function" && el.open) {
      try { el.close(); } catch (e) {}
    }
    return true;
  }

  function applyLevelUI(level) {
    currentLevel = Math.max(0, level);
    const panel = document.getElementById("stop-panel") || document.getElementById("side-panel") || document.querySelector("[data-stop-panel]");
    const stopView = document.getElementById("stop-view") || document.querySelector("[data-stop-view]");

    if (currentLevel < 2 && panel) {
      panel.classList.remove("open", "active", "show");
      if (panel.dataset && panel.dataset.hideOnBack === "1") panel.style.display = "none";
    }
    if (currentLevel < 1) {
      if (panel) panel.classList.remove("open", "active", "show");
      if (stopView) stopView.classList.remove("open", "active", "show");
      document.body.classList.remove("stop-active", "panel-open");
      if (location.pathname === "/" && location.search) {
        try {
          history.replaceState({ __tousteoNav: true, level: 0, tag: "home" }, "", "/");
        } catch (e) {}
      }
    } else if (currentLevel === 1) {
      document.body.classList.remove("panel-open");
      document.body.classList.add("stop-active");
    }
  }

  const observer = new MutationObserver((mutations) => {
    for (const m of mutations) {
      const el = m.target;
      if (!(el instanceof HTMLElement)) continue;
      const isModal = el.matches('[role="dialog"], .modal, .modal-backdrop, [data-modal]');
      if (!isModal) continue;
      const style = getComputedStyle(el);
      const hidden = el.style.display === "none" || style.display === "none" || style.visibility === "hidden";
      if (!hidden) {
        if (!openModals.has(el)) {
          openModals.add(el);
          pushLevel(Math.max(currentLevel, 1), "modal");
        }
      } else {
        openModals.delete(el);
      }
    }
  });

  document.addEventListener("DOMContentLoaded", () => {
    observer.observe(document.body, { attributes: true, subtree: true, attributeFilter: ["style", "class", "open"] });
  });

  document.addEventListener("click", (ev) => {
    const targetEl = ev.target instanceof Element ? ev.target : null;
    if (!targetEl) return;
    if (targetEl.closest("[data-open-panel], .open-panel, #open-panel")) {
      if (currentLevel < 1) pushLevel(1, "stop");
      pushLevel(2, "panel");
    } else if (targetEl.closest("[data-open-stop], .stop-item, .search-result-stop")) {
      pushLevel(1, "stop");
    }
  }, true);

  window.addEventListener("popstate", (ev) => {
    if (closeTopModalOnly()) return;

    let fromStopDebug = false;
    try { fromStopDebug = sessionStorage.getItem(FLAG_KEY) === "1"; } catch (e) {}

    if (fromStopDebug && location.pathname.startsWith("/debug")) {
      try { sessionStorage.removeItem(FLAG_KEY); } catch (e) {}
      location.replace("/");
      return;
    }

    const st = ev.state && ev.state.__tousteoNav ? ev.state : null;
    const targetLevel = st ? Math.max(0, Number(st.level || 0)) : Math.max(0, currentLevel - 1);
    ignoreNextPop = true;
    applyLevelUI(targetLevel);
    setTimeout(() => { ignoreNextPop = false; }, 0);
  });
})();
