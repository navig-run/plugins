/* NAVIG Debrief — deck controller.
   Owns navigation only: every slide is fully server-rendered, so the deck reads,
   prints and exports without this file. Progressive enhancement by design. */
(function () {
  "use strict";

  var slides = Array.prototype.slice.call(document.querySelectorAll(".slide"));
  if (!slides.length) return;

  var total = slides.length;
  var index = 0;
  var reduceMotion = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;

  var counter = document.getElementById("counter");
  var progress = document.getElementById("progress");
  var progressWrap = document.getElementById("progress-wrap");
  var dotsNav = document.getElementById("dots");
  var notesPanel = document.getElementById("notes");
  var notesBody = document.getElementById("notes-body");
  var overview = document.getElementById("overview");
  var overviewGrid = document.getElementById("overview-grid");
  var hud = document.getElementById("hud");

  // ---- shot mode: show exactly one slide, for deterministic captures --------
  var params = new URLSearchParams(window.location.search);
  var shotOnly = params.get("only");
  var shotMode = params.get("shot") === "1";
  if (shotMode) {
    document.body.classList.add("shot");
    if (shotOnly) {
      slides.forEach(function (el) {
        if (el.getAttribute("data-id") !== shotOnly) el.style.display = "none";
        else el.classList.add("is-active");
      });
      var active = slides.filter(function (el) { return el.classList.contains("is-active"); })[0];
      if (active) {
        var h = Math.max(420, Math.min(16000, Math.ceil(active.scrollHeight + 8)));
        document.title = "H:" + h;
      }
    }
    return; // no navigation wiring in capture mode
  }

  // ---- dots -----------------------------------------------------------------
  var dotButtons = [];
  slides.forEach(function (slide, i) {
    var b = document.createElement("button");
    b.type = "button";
    b.setAttribute("aria-label", "Go to slide " + (i + 1) + ": " + (slide.getAttribute("data-title") || ""));
    b.addEventListener("click", function () { go(i); });
    dotsNav.appendChild(b);
    dotButtons.push(b);
  });

  // ---- overview -------------------------------------------------------------
  slides.forEach(function (slide, i) {
    var b = document.createElement("button");
    b.type = "button";
    var eyebrow = document.createElement("span");
    eyebrow.className = "o-eyebrow";
    eyebrow.textContent = slide.getAttribute("data-eyebrow") || slide.getAttribute("data-kind") || "";
    var title = document.createElement("span");
    title.className = "o-title";
    title.textContent = slide.getAttribute("data-title") || "Slide " + (i + 1);
    var n = document.createElement("span");
    n.className = "o-n";
    n.textContent = String(i + 1).padStart(2, "0") + " / " + String(total).padStart(2, "0");
    b.appendChild(eyebrow);
    b.appendChild(title);
    b.appendChild(n);
    b.addEventListener("click", function () { toggleOverview(false); go(i); });
    overviewGrid.appendChild(b);
  });

  function sync() {
    slides.forEach(function (slide, i) {
      slide.classList.toggle("is-active", i === index);
      if (i === index) slide.removeAttribute("aria-hidden");
      else slide.setAttribute("aria-hidden", "true");
    });
    dotButtons.forEach(function (b, i) {
      if (i === index) b.setAttribute("aria-current", "true");
      else b.removeAttribute("aria-current");
    });
    Array.prototype.forEach.call(overviewGrid.children, function (b, i) {
      if (i === index) b.setAttribute("aria-current", "true");
      else b.removeAttribute("aria-current");
    });
    if (counter) counter.textContent = String(index + 1).padStart(2, "0") + " ⁄ " + String(total).padStart(2, "0");
    var pct = total <= 1 ? 1 : index / (total - 1);
    if (progress) progress.style.transform = "scaleX(" + pct.toFixed(4) + ")";
    if (progressWrap) progressWrap.setAttribute("aria-valuenow", String(Math.round(pct * 100)));
    var slide = slides[index];
    var notes = slide ? slide.getAttribute("data-notes") : "";
    if (notesBody) notesBody.textContent = notes || "";
    if (notesPanel) notesPanel.hidden = !notes || notesPanel.hidden;
    if (slide) {
      var id = slide.getAttribute("data-id") || String(index + 1);
      try { history.replaceState(null, "", "#s/" + id); } catch (err) { /* file:// quirks */ }
      slide.scrollTop = 0;
    }
  }

  function go(i) {
    var next = Math.max(0, Math.min(total - 1, i));
    if (next === index && slides[index].classList.contains("is-active")) return;
    index = next;
    sync();
  }
  function next() { go(index + 1); }
  function prev() { go(index - 1); }

  // ---- hash deep link -------------------------------------------------------
  function fromHash() {
    var m = /^#s\/(.+)$/.exec(window.location.hash || "");
    if (!m) return false;
    var id = decodeURIComponent(m[1]);
    for (var i = 0; i < total; i++) {
      if (slides[i].getAttribute("data-id") === id) { index = i; return true; }
    }
    return false;
  }

  // ---- panels ---------------------------------------------------------------
  function toggleNotes(force) {
    if (!notesPanel) return;
    var show = typeof force === "boolean" ? force : notesPanel.hidden;
    if (show && !notesBody.textContent) return; // nothing to show
    notesPanel.hidden = !show;
    var btn = document.getElementById("btn-notes");
    if (btn) btn.setAttribute("aria-pressed", String(show));
  }
  function toggleOverview(force) {
    if (!overview) return;
    var show = typeof force === "boolean" ? force : overview.hidden;
    overview.hidden = !show;
    var btn = document.getElementById("btn-overview");
    if (btn) btn.setAttribute("aria-pressed", String(show));
    if (show) {
      var cur = overviewGrid.children[index];
      if (cur) cur.focus();
    }
  }
  function toggleFullscreen() {
    var el = document.fullscreenElement || document.webkitFullscreenElement;
    if (el) {
      (document.exitFullscreen || document.webkitExitFullscreen).call(document);
    } else {
      var req = document.documentElement.requestFullscreen || document.documentElement.webkitRequestFullscreen;
      if (req) req.call(document.documentElement);
    }
  }

  // ---- idle HUD -------------------------------------------------------------
  var idleTimer = null;
  function wake() {
    if (hud) hud.classList.remove("hud-idle");
    if (idleTimer) clearTimeout(idleTimer);
    idleTimer = setTimeout(function () {
      if (!hud) return;
      if (overview && !overview.hidden) return;
      if (notesPanel && !notesPanel.hidden) return;
      hud.classList.add("hud-idle");
    }, 2600);
  }

  // ---- events ---------------------------------------------------------------
  document.addEventListener("keydown", function (ev) {
    if (ev.metaKey || ev.ctrlKey || ev.altKey) return;
    var tag = (ev.target && ev.target.tagName) || "";
    if (tag === "INPUT" || tag === "TEXTAREA") return;
    var k = ev.key;
    if (k === "ArrowRight" || k === "PageDown" || k === " " || k === "Spacebar") { ev.preventDefault(); next(); }
    else if (k === "ArrowLeft" || k === "PageUp") { ev.preventDefault(); prev(); }
    else if (k === "Home") { ev.preventDefault(); go(0); }
    else if (k === "End") { ev.preventDefault(); go(total - 1); }
    else if (k === "n" || k === "N") { toggleNotes(); }
    else if (k === "o" || k === "O") { toggleOverview(); }
    else if (k === "f" || k === "F") { toggleFullscreen(); }
    else if (k === "Escape") {
      if (overview && !overview.hidden) toggleOverview(false);
      else if (notesPanel && !notesPanel.hidden) toggleNotes(false);
    }
    else if (/^[1-9]$/.test(k)) {
      var target = parseInt(k, 10) - 1;
      if (target < total) { ev.preventDefault(); go(target); }
    }
    wake();
  });

  var wheelLock = false;
  document.addEventListener("wheel", function (ev) {
    if (wheelLock || (overview && !overview.hidden)) return;
    if (Math.abs(ev.deltaY) < 18) return;
    wheelLock = true;
    if (ev.deltaY > 0) next(); else prev();
    setTimeout(function () { wheelLock = false; }, reduceMotion ? 90 : 420);
    wake();
  }, { passive: true });

  var touchY = null;
  document.addEventListener("touchstart", function (ev) {
    if (ev.touches && ev.touches.length === 1) touchY = ev.touches[0].clientY;
  }, { passive: true });
  document.addEventListener("touchend", function (ev) {
    if (touchY === null || !ev.changedTouches || !ev.changedTouches.length) return;
    var dy = touchY - ev.changedTouches[0].clientY;
    touchY = null;
    if (Math.abs(dy) < 46) return;
    if (dy > 0) next(); else prev();
  }, { passive: true });

  // Click advances — except on controls, links, selections and scrollable media.
  document.addEventListener("click", function (ev) {
    var t = ev.target;
    if (!t) return;
    if (t.closest("button, a, input, textarea, select, .overview, .notes-panel")) return;
    if (window.getSelection && String(window.getSelection())) return;
    next();
    wake();
  });

  var btnNext = document.getElementById("btn-next");
  var btnPrev = document.getElementById("btn-prev");
  if (btnNext) btnNext.addEventListener("click", function () { next(); wake(); });
  if (btnPrev) btnPrev.addEventListener("click", function () { prev(); wake(); });
  var btnNotes = document.getElementById("btn-notes");
  if (btnNotes) btnNotes.addEventListener("click", function () { toggleNotes(); });
  var btnOverview = document.getElementById("btn-overview");
  if (btnOverview) btnOverview.addEventListener("click", function () { toggleOverview(); });
  var btnFull = document.getElementById("btn-full");
  if (btnFull) btnFull.addEventListener("click", toggleFullscreen);
  document.addEventListener("mousemove", wake, { passive: true });
  window.addEventListener("hashchange", function () { if (fromHash()) sync(); });

  // ---- diagrams (only loaded when the deck actually uses them) --------------
  function renderDiagrams() {
    var mermaidNodes = document.querySelectorAll("[data-mermaid]");
    if (mermaidNodes.length && window.mermaid) {
      try {
        window.mermaid.initialize({
          startOnLoad: false,
          theme: "base",
          look: "classic",
          themeVariables: {
            background: "#15171b",
            primaryColor: "#1b1e23",
            primaryTextColor: "#f5f5f5",
            primaryBorderColor: "#22d3ee",
            lineColor: "#7aa2f7",
            fontFamily: "Geist, ui-sans-serif, system-ui, sans-serif",
          },
        });
        window.mermaid.run({ nodes: mermaidNodes });
      } catch (err) {
        Array.prototype.forEach.call(mermaidNodes, fallbackDiagram);
      }
    } else if (mermaidNodes.length) {
      Array.prototype.forEach.call(mermaidNodes, fallbackDiagram);
    }

    var mapNodes = document.querySelectorAll("[data-markmap]");
    if (mapNodes.length && window.markmap && window.d3) {
      Array.prototype.forEach.call(mapNodes, function (node) {
        try {
          var md = node.getAttribute("data-markmap") || "";
          var transformer = new window.markmap.Transformer();
          // Markmap draws into an <svg>, from the transform's root node — the
          // host <div> and the whole result render a blank frame (see debrief.js).
          var root = transformer.transform(md).root;
          node.innerHTML = "<svg></svg>";
          window.markmap.Markmap.create(node.querySelector("svg"), { autoFit: true }, root);
        } catch (err) { fallbackDiagram(node); }
      });
    } else if (mapNodes.length) {
      Array.prototype.forEach.call(mapNodes, fallbackDiagram);
    }
  }

  function fallbackDiagram(node) {
    // Offline or CDN failure: show the source honestly instead of a blank frame.
    var src = node.getAttribute("data-mermaid") || node.getAttribute("data-markmap") || "";
    if (!src) return;
    node.removeAttribute("data-mermaid");
    node.removeAttribute("data-markmap");
    node.setAttribute("data-fallback", "1");
    node.textContent = src;
    if (node.classList.contains("markmap-host")) {
      node.className = "mermaid-src";
      node.style.minHeight = "0";
    }
  }

  fromHash();
  sync();
  renderDiagrams();
  wake();
})();
