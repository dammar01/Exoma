// Runs in <head>, before the page is drawn, so a saved theme never flashes the other one.
(() => {
  const root = document.documentElement;
  const system = matchMedia("(prefers-color-scheme: dark)");
  const read = () => {
    try {
      return localStorage.getItem("theme");
    } catch {
      return null;
    }
  };
  const saved = read();
  if (saved === "light" || saved === "dark") root.dataset.theme = saved;
  const isDark = () => (root.dataset.theme ? root.dataset.theme === "dark" : system.matches);

  addEventListener("DOMContentLoaded", () => {
    const button = document.querySelector(".theme");
    const metas = document.querySelectorAll("meta[name=theme-color]");
    const colors = [...metas].map((meta) => meta.content);
    const show = () => {
      const dark = isDark();
      button.setAttribute("aria-label", dark ? "Switch to light theme" : "Switch to dark theme");
      // The two tags carry the light and the dark color; a chosen theme overrides both.
      metas.forEach((meta, i) => {
        meta.content = root.dataset.theme ? colors[dark ? 1 : 0] : colors[i];
      });
    };
    button.hidden = false;
    const change = () => {
      root.dataset.theme = isDark() ? "light" : "dark";
      try {
        localStorage.setItem("theme", root.dataset.theme);
      } catch {
        // Storage is blocked: the choice lasts until the page is left.
      }
      show();
    };
    let latest = null;
    // The new theme opens as a circle from the button. Without support it simply switches.
    button.addEventListener("click", () => {
      if (!document.startViewTransition || matchMedia("(prefers-reduced-motion: reduce)").matches) {
        change();
        return;
      }
      const box = button.getBoundingClientRect();
      const x = box.left + box.width / 2;
      const y = box.top + box.height / 2;
      const far = Math.hypot(Math.max(x, innerWidth - x), Math.max(y, innerHeight - y));
      root.classList.add("theming");
      const view = document.startViewTransition(change);
      latest = view;
      view.ready
        .then(() =>
          root.animate(
            { clipPath: [`circle(0 at ${x}px ${y}px)`, `circle(${far}px at ${x}px ${y}px)`] },
            { duration: 520, easing: "cubic-bezier(0.4, 0, 0.2, 1)", pseudoElement: "::view-transition-new(root)" },
          ),
        )
        .catch(() => {});
      view.finished.finally(() => {
        if (latest === view) root.classList.remove("theming");
      });
    });
    system.addEventListener("change", show);
    show();
  });
})();
