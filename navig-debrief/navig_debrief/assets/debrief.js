/* debrief.js — navigation, search, copy-as-markdown, and screenshot hooks.
   Progressive: the report is fully readable with this file absent (diagrams and
   charts are the only JS-dependent parts, and they fail visibly, not silently). */
(() => {
  "use strict";

  const body = document.body;
  const params = new URLSearchParams(location.search);
  const isShot = params.get("shot") === "1";
  if (isShot) body.classList.add("shot");

  /* ---------- data ---------- */
  let data = {};
  const dataEl = document.getElementById("debrief-data");
  if (dataEl) {
    try { data = JSON.parse(dataEl.textContent || "{}"); } catch (err) { console.warn("debrief: bad data", err); }
  }

  /* ---------- sections / shot-only ---------- */
  const sections = () => Array.from(document.querySelectorAll("[data-section]"));
  const only = params.get("only");
  if (only) {
    body.classList.add("shot-only");
    sections().forEach((el) => {
      if (el.dataset.section === only) el.classList.add("is-only");
    });
  }

  /* ---------- theme ---------- */
  try {
    const saved = localStorage.getItem("debrief-theme");
    if (saved === "light" || saved === "dark") document.documentElement.dataset.theme = saved;
  } catch (err) { /* storage disabled — fine */ }
  const themeBtn = document.getElementById("theme-toggle");
  const syncThemeLabel = () => {
    if (themeBtn) themeBtn.textContent = document.documentElement.dataset.theme === "light" ? "Dark" : "Light";
  };
  syncThemeLabel();
  if (themeBtn) {
    themeBtn.addEventListener("click", () => {
      const next = document.documentElement.dataset.theme === "light" ? "dark" : "light";
      try { localStorage.setItem("debrief-theme", next); } catch (err) { /* ignore */ }
      document.documentElement.dataset.theme = next;
      if (isShot) { syncThemeLabel(); return; }
      location.reload();
    });
  }

  /* ---------- rail ---------- */
  const railToggle = document.getElementById("rail-toggle");
  if (railToggle) {
    railToggle.addEventListener("click", () => body.classList.toggle("rail-open"));
  }

  /* ---------- scrollspy ---------- */
  const links = new Map();
  document.querySelectorAll("[data-nav]").forEach((a) => links.set(a.dataset.nav, a));
  let ticking = false;
  const spy = () => {
    ticking = false;
    let current = null;
    const y = window.scrollY + 140;
    sections().forEach((el) => {
      if (el.offsetTop <= y) current = el.dataset.section;
    });
    links.forEach((a, id) => a.classList.toggle("active", id === current));
  };
  window.addEventListener("scroll", () => {
    if (!ticking) { ticking = true; requestAnimationFrame(spy); }
  }, { passive: true });
  spy();

  /* ---------- jump: digits, j/k ---------- */
  const jump = (el) => el && el.scrollIntoView({ behavior: "smooth", block: "start" });
  window.addEventListener("keydown", (e) => {
    const tag = (e.target && e.target.tagName) || "";
    if (tag === "INPUT" || tag === "TEXTAREA") return;
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") {
      e.preventDefault(); openPalette(); return;
    }
    if (e.key === "/" && !e.ctrlKey && !e.metaKey) { e.preventDefault(); openPalette(); return; }
    if (/^[1-9]$/.test(e.key)) {
      const list = sections().filter((el) => el.dataset.section !== "overview");
      const target = list[Number(e.key) - 1];
      if (target) { e.preventDefault(); jump(target); }
      return;
    }
    if (e.key === "j" || e.key === "k") {
      const list = sections();
      const y = window.scrollY + 140;
      let idx = 0;
      list.forEach((el, i) => { if (el.offsetTop <= y) idx = i; });
      const next = Math.max(0, Math.min(list.length - 1, idx + (e.key === "j" ? 1 : -1)));
      jump(list[next]);
    }
    if (e.key === "Escape") closePalette();
  });

  /* ---------- palette ---------- */
  const palette = document.getElementById("palette");
  const input = document.getElementById("palette-input");
  const listEl = document.getElementById("palette-list");
  let items = [];
  let selected = 0;

  const plain = (el) => (el ? (el.textContent || "").replace(/\s+/g, " ").trim() : "");

  const openPalette = () => {
    if (!palette) return;
    items = sections()
      .filter((el) => el.dataset.section !== "overview")
      .map((el) => ({
        id: el.dataset.section,
        title: el.dataset.title || el.dataset.section,
        snippet: plain(el.querySelector(".lede") || el).slice(0, 90),
      }));
    selected = 0;
    if (input) input.value = "";
    renderList("");
    palette.hidden = false;
    if (input) setTimeout(() => input.focus(), 10);
  };
  const closePalette = () => { if (palette) palette.hidden = true; };

  const renderList = (query) => {
    if (!listEl) return;
    const q = query.toLowerCase();
    const shown = items.filter((it) => (it.title + " " + it.id).toLowerCase().includes(q));
    listEl.innerHTML = "";
    shown.forEach((it, i) => {
      const row = document.createElement("div");
      row.className = "palette-item" + (i === selected ? " sel" : "");
      const label = document.createElement("span");
      label.textContent = it.title;
      const tag = document.createElement("span");
      tag.className = "tag";
      tag.textContent = it.id;
      row.appendChild(label);
      row.appendChild(tag);
      row.addEventListener("click", () => go(it.id));
      listEl.appendChild(row);
    });
    if (!shown.length) {
      const empty = document.createElement("div");
      empty.className = "palette-item";
      empty.textContent = "No section matches.";
      listEl.appendChild(empty);
    }
  };
  const go = (id) => {
    closePalette();
    const el = document.querySelector(`[data-section="${id}"]`);
    if (el) el.scrollIntoView({ behavior: "smooth", block: "start" });
  };
  if (input) {
    input.addEventListener("input", () => { selected = 0; renderList(input.value); });
    input.addEventListener("keydown", (e) => {
      const rows = listEl ? listEl.querySelectorAll(".palette-item") : [];
      if (e.key === "ArrowDown") { e.preventDefault(); selected = Math.min(selected + 1, rows.length - 1); paint(rows); }
      else if (e.key === "ArrowUp") { e.preventDefault(); selected = Math.max(selected - 1, 0); paint(rows); }
      else if (e.key === "Enter") { e.preventDefault(); const row = rows[selected]; if (row) row.click(); }
      else if (e.key === "Escape") closePalette();
    });
  }
  const paint = (rows) => {
    rows.forEach((r, i) => r.classList.toggle("sel", i === selected));
    const row = rows[selected];
    if (row) row.scrollIntoView({ block: "nearest" });
  };
  const searchBtn = document.getElementById("search-open");
  if (searchBtn) searchBtn.addEventListener("click", openPalette);
  if (palette) palette.addEventListener("click", (e) => { if (e.target === palette) closePalette(); });

  /* ---------- copy as markdown ---------- */
  if (!isShot) {
    sections().forEach((el) => {
      const h2 = el.querySelector("h2");
      if (!h2 || h2.querySelector(".copy-btn")) return;
      const btn = document.createElement("button");
      btn.className = "copy-btn";
      btn.type = "button";
      btn.textContent = "copy md";
      btn.addEventListener("click", async () => {
        const title = el.dataset.title || el.dataset.section;
        const clone = el.cloneNode(true);
        clone.querySelectorAll(".copy-btn, script, svg").forEach((n) => n.remove());
        const text = plain(clone).slice(0, 6000);
        const md = `## ${title}\n\n${text}\n`;
        try {
          await navigator.clipboard.writeText(md);
          btn.textContent = "copied";
        } catch (err) {
          btn.textContent = "copy failed";
        }
        setTimeout(() => { btn.textContent = "copy md"; }, 1600);
      });
      h2.appendChild(btn);
    });
  }

  /* ---------- print ---------- */
  const printBtn = document.getElementById("print-btn");
  if (printBtn) printBtn.addEventListener("click", () => window.print());

  /* ---------- mermaid ---------- */
  const bootMermaid = () => {
    if (!window.mermaid) {
      if (!document.querySelector(".mermaid")) return;
      setTimeout(bootMermaid, 120);
      return;
    }
    try {
      // Mermaid 12 defaults flowcharts to the redux-color theme + neo look, which
      // ignores themeVariables and renders light nodes on a dark page. Base +
      // classic is the combination that honours our palette (and classDef).
      const light = document.documentElement.dataset.theme === "light";
      const palette = light
        ? {
            background: "#f6f7f9", primaryColor: "#ffffff", primaryTextColor: "#1c2430",
            primaryBorderColor: "#dde2ea", lineColor: "#8a94a6", secondaryColor: "#f1f3f6",
            tertiaryColor: "#eceef2", mainBkg: "#ffffff", nodeBorder: "#dde2ea",
            clusterBkg: "#f1f3f6", clusterBorder: "#dde2ea", edgeLabelBackground: "#ffffff",
          }
        : {
            background: "#0d1117", primaryColor: "#1b232d", primaryTextColor: "#d7dee8",
            primaryBorderColor: "#3a4655", lineColor: "#5d6a7a", secondaryColor: "#1b232d",
            tertiaryColor: "#151b23", mainBkg: "#1b232d", nodeBorder: "#3a4655",
            clusterBkg: "#151b23", clusterBorder: "#26303c", edgeLabelBackground: "#0d1117",
          };
      window.mermaid.initialize({
        startOnLoad: false,
        theme: "base",
        look: "classic",
        securityLevel: "loose",
        fontFamily: '"Segoe UI", system-ui, sans-serif',
        flowchart: { htmlLabels: true, curve: "basis", padding: 14, nodeSpacing: 30, rankSpacing: 46 },
        themeVariables: { ...palette, darkMode: !light },
      });
      window.mermaid.run({ querySelector: ".mermaid" }).catch((err) => {
        console.warn("debrief: mermaid failed", err);
      });
    } catch (err) {
      console.warn("debrief: mermaid init failed", err);
    }
  };
  bootMermaid();

  /* ---------- markmap ---------- */
  const dedent = (text) => {
    const lines = String(text || "").split("\n");
    const widths = lines.filter((l) => l.trim()).map((l) => (l.match(/^\s*/) || [""])[0].length);
    const cut = widths.length ? Math.min(...widths) : 0;
    return lines.map((l) => l.slice(cut)).join("\n").trim();
  };
  const bootMarkmap = () => {
    const mm = window.markmap;
    if (!mm || !mm.Transformer || !mm.Markmap) return;
    document.querySelectorAll(".markmap").forEach((el) => {
      if (el.dataset.rendered) return;
      const content = dedent(el.textContent || "");
      if (!content) return;
      try {
        const { root } = new mm.Transformer().transform(content);
        el.innerHTML = "<svg></svg>";
        const view = mm.Markmap.create(el.querySelector("svg"), null, root);
        view.fit();
        el.dataset.rendered = "1";
      } catch (err) {
        console.warn("debrief: markmap failed", err);
      }
    });
  };
  bootMarkmap();

  /* ---------- screenshot height contract ----------
     `--dump-dom` reads <title> after the page settles; a measured height lets the
     shot driver set an exact window-size instead of guessing a tall canvas. */
  if (isShot) {
    const beat = () => { document.title = "H:" + document.documentElement.scrollHeight; };
    beat();
    setInterval(beat, 250);
    window.addEventListener("load", beat);
  }
})();
