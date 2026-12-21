// index.html's theme script, moved to a file for Remote's frame (its CSP runs no inline script): it still runs before first paint
try { const t = localStorage.getItem("uc-theme") || "system";
  if (t === "light" || (t === "system" && matchMedia("(prefers-color-scheme: light)").matches)) document.documentElement.dataset.theme = "light";
  if (JSON.parse(localStorage.getItem("uc-skin")) === "winamp") document.documentElement.dataset.skin = "winamp";
  const th = localStorage.getItem("uc-theme-id"), thCss = localStorage.getItem("uc-theme-css");   // the theme in use (themes.js)
  if (th && th !== "casefile" && /^\/(static|api)\/themes\/[a-z0-9-]+\/theme\.css$/.test(thCss || "")) {
    document.documentElement.dataset.ucTheme = th; document.getElementById("uc-theme-css").href = thCss; } } catch (e) {}
