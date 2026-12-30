"""The Perplexity desktop app's DOM, in one place.

Everything here was read off a live app (Perplexity 26.10.2, Electron 44, CDP port 9224) —
not guessed. The app is a Chrome shell around ``perplexity.localhost``; the chat page uses
Radix menus, Tailwind class soup and a markdown renderer, so the durable anchors are
``id``, ``role`` and ``aria-*`` — never a class name.

Three anchors carry the whole feature:

``#ask-input``
    the composer (a ``contenteditable`` ProseMirror div). ``insert_text`` writes into it
    without firing Enter, so a multi-line prompt is not submitted halfway through.

``button[aria-label="Submit"]``
    the send button — present only while there is something to send.

``[data-renderer="lm"]``
    every message block, in document order — the operator's question and the answer both
    render through it. An **answer** additionally carries the ``prose`` class; a question
    does not. That is the entire extraction contract.

Two facts about modes, read off the same build and worth stating here because they shape the
whole delegation design:

* **Search ⇄ Computer is a composer toggle.** Computer is a different surface
  (``/computer/tasks/<id>``) whose composer has **no model picker** — so a model requirement
  cannot be honoured there and must be refused, never ignored.
* **Reasoning is a property of the model, not a switch.** The account's menu offers
  ``Kimi K3 Thinking`` / ``GLM 5.3 Thinking`` alongside non-thinking models; there is no
  thinking/effort control anywhere in the composer. ``--reasoning`` is therefore satisfied by
  model choice, and the result says so. A future build that adds a toggle is picked up by
  :data:`REASONING_CONTROLS` without changing the routing policy.


Changing this file is how the plugin follows a redesign; nothing else hardcodes a node.
"""

from __future__ import annotations

CHAT_URL_MARKER = "/search/"

#: Fresh-chat URL. The app routes every conversation to ``…/search/<uuid>``, and its start
#: screen is the app root with the same composer.
NEW_CHAT_URL = "http://perplexity.localhost/search/"

ASK_INPUT = "#ask-input"
SUBMIT = 'button[aria-label="Submit"]'
MESSAGE = '[data-renderer="lm"]'
ANSWER_CLASS = "prose"

#: Menu-entry buttons inside the composer that are NOT the model picker.
NON_MODEL_TRIGGERS = ("Add files or tools", "Attach", "Tools", "Sources")

# ────────────────────────── page programs ──────────────────────────

#: One evaluation per poll. Cheap on purpose: answer length is ``textContent.length``
#: (no layout), and the full answer is extracted once, after the turn settles.
SNAPSHOT = r"""
() => {
  const ANSWER = 'prose';
  const nodes = Array.from(document.querySelectorAll('[data-renderer="lm"]'));
  const isAnswer = (el) => (el.className || '').split(/\s+/).includes(ANSWER);
  const answers = nodes.filter(isAnswer);
  const last = answers.length ? answers[answers.length - 1] : null;

  const composer = document.querySelector('#ask-input');
  const submit = document.querySelector('button[aria-label="Submit"]');

  let model = null;
  let streaming = false;
  if (composer) {
    let root = composer;
    for (let i = 0; i < 7; i++) root = root.parentElement || root;
    const NON = ['Add files or tools', 'Attach', 'Tools', 'Sources'];
    const triggers = Array.from(root.querySelectorAll('button[aria-haspopup="menu"][aria-label]'))
      .filter((b) => b.getBoundingClientRect().width > 0 && !NON.includes(b.getAttribute('aria-label')));
    if (triggers.length) {
      // The picker is the right-most menu trigger; its label is the model name — except when
      // the app shows a generic chip ("Model") for its own auto-router, in which case the real
      // selection is only knowable from the menu's checked item.
      triggers.sort((a, b) => a.getBoundingClientRect().x - b.getBoundingClientRect().x);
      const label = (triggers[triggers.length - 1].getAttribute('aria-label') || '').trim();
      const GENERIC = ['', 'model', 'mode', 'select model'];
      model = GENERIC.includes(label.toLowerCase()) ? null : label;
    }
    // The composer swaps its submit/dictation buttons for "Stop response (Esc)" while an
    // answer streams. That is the ONLY reliable busy signal: on an empty composer the
    // submit button is absent (or disabled) whether or not anything is running.
    streaming = Array.from(root.querySelectorAll('button')).some((b) => {
      const aria = (b.getAttribute('aria-label') || '').trim();
      if (b.getBoundingClientRect().width <= 0) return false;
      return /^stop\b/i.test(aria) || /stop response/i.test(aria);
    });
  }

  const match = /\/search\/([0-9a-fA-F-]{8,})/.exec(location.href);
  return {
    url: location.href,
    title: document.title,
    thread: match ? match[1] : '',
    ready: !!composer,
    model: model,
    questions: nodes.length - answers.length,
    answers: answers.length,
    answerChars: last ? (last.textContent || '').trim().length : 0,
  // A prompt-triggered generation answers with an image and no prose: count content images
  // (not citation favicons) so completion detection does not wait forever for text.
  answerImages: answers.reduce((n, el) => n + Array.from(el.querySelectorAll('img'))
    .filter((img) => {
      const r = img.getBoundingClientRect();
      const src = img.currentSrc || img.src || '';
      return r.width >= 180 && src && !src.startsWith('data:') &&
        !/favicons|googleusercontent\.com\/a\//i.test(src);
    }).length, 0),
  // Any large content image anywhere on the page (a generated answer may not use the prose block).
  pageImages: Array.from(document.querySelectorAll('img')).filter((img) => {
    const r = img.getBoundingClientRect();
    const src = img.currentSrc || img.src || '';
    return r.width >= 180 && r.height >= 100 && src && !/favicons|googleusercontent\.com\/a\//i.test(src);
  }).length,
  pageImageUrls: Array.from(document.querySelectorAll('img')).filter((img) => {
    const r = img.getBoundingClientRect();
    const src = img.currentSrc || img.src || '';
    return r.width >= 180 && r.height >= 100 && src && !/favicons|googleusercontent\.com\/a\//i.test(src);
  }).map((img) => img.currentSrc || img.src)
    .filter((src, i, all) => all.indexOf(src) === i).slice(0, 8),
  answerImageUrls: answers.flatMap((el) => Array.from(el.querySelectorAll('img'))
    .filter((img) => {
      const r = img.getBoundingClientRect();
      const src = img.currentSrc || img.src || '';
      return r.width >= 180 && src && !/favicons|googleusercontent\.com\/a\//i.test(src);
    })
    .map((img) => img.currentSrc || img.src))
    .filter((src, i, all) => all.indexOf(src) === i).slice(0, 8),
    answerTail: last ? (last.textContent || '').trim().slice(-80) : '',
    streaming: streaming,
    idle: !!composer && !streaming,
    submitReady: submit ? !submit.disabled : false,
    composerChars: composer ? (composer.innerText || '').trim().length : 0,
  };
}
"""

#: The finished answer: citation chips stripped, structure kept as text, sources returned.
#:
#: A detached clone's ``innerText`` is just ``textContent`` — Chrome only inserts block
#: breaks when the node is laid out — so cloning to drop citations silently flattened every
#: list into one run-on line. This walks the live DOM instead and puts the breaks in itself.
EXTRACT_ANSWER = r"""
() => {
  const BLOCK = new Set(['P', 'DIV', 'LI', 'UL', 'OL', 'PRE', 'BLOCKQUOTE', 'TABLE', 'THEAD',
    'TBODY', 'TR', 'H1', 'H2', 'H3', 'H4', 'H5', 'H6', 'SECTION', 'ARTICLE', 'FIGURE',
    'FIGCAPTION', 'HR', 'DL', 'DT', 'DD']);
  const SKIP = '.citation, [data-pplx-citation], script, style, svg, button';

  const answers = Array.from(document.querySelectorAll('[data-renderer="lm"]'))
    .filter((el) => (el.className || '').split(/\s+/).includes('prose'));
  if (!answers.length) return null;
  const root = answers[answers.length - 1];

  const sources = [];
  root.querySelectorAll('[data-pplx-citation-url]').forEach((n) => {
    const url = n.getAttribute('data-pplx-citation-url');
    if (url && !sources.includes(url)) sources.push(url);
  });

  const walk = (node) => {
    let text = '';
    for (const child of node.childNodes) {
      if (child.nodeType === 3) {
        text += child.textContent;
        continue;
      }
      if (child.nodeType !== 1) continue;
      if (child.matches(SKIP)) continue;
      const tag = child.tagName;
      if (tag === 'BR') {
        text += '\n';
        continue;
      }
      if (tag === 'LI') {
        // CSS draws the marker; in text it has to be written — hugging the item's first
        // line, which is why the child's own leading break is trimmed here.
        const parent = child.parentElement;
        const ordered = parent && parent.tagName === 'OL';
        const index = parent ? Array.from(parent.children).indexOf(child) + 1 : 1;
        text += '\n' + (ordered ? index + '. ' : '- ') + walk(child).replace(/^[ \t\n]+/, '');
        continue;
      }
      const block = BLOCK.has(tag);
      const inner = walk(child);
      text += block ? '\n' + inner + '\n' : inner;
      if (tag === 'TD' || tag === 'TH') text += '\t';
    }
    return text;
  };

  return {text: walk(root), sources, html_length: root.innerHTML.length};
}
"""

#: The last question on screen — what a follow-up is appended to.
LAST_QUESTION = r"""
() => {
  const nodes = Array.from(document.querySelectorAll('[data-renderer="lm"]'));
  const questions = nodes.filter((el) => !(el.className || '').split(/\s+/).includes('prose'));
  if (!questions.length) return '';
  return (questions[questions.length - 1].innerText || '').trim();
}
"""

#: Open the composer's model menu (it is the right-most menu trigger in the composer).
OPEN_MODEL_MENU = r"""
() => {
  const composer = document.querySelector('#ask-input');
  if (!composer) return {ok: false, error: 'no composer on screen'};
  let root = composer;
  for (let i = 0; i < 7; i++) root = root.parentElement || root;
  const NON = ['Add files or tools', 'Attach', 'Tools', 'Sources'];
  const triggers = Array.from(root.querySelectorAll('button[aria-haspopup="menu"][aria-label]'))
    .filter((b) => b.getBoundingClientRect().width > 0 && !NON.includes(b.getAttribute('aria-label')));
  if (!triggers.length) return {ok: false, error: 'no model picker in the composer'};
  triggers.sort((a, b) => a.getBoundingClientRect().x - b.getBoundingClientRect().x);
  const btn = triggers[triggers.length - 1];
  btn.setAttribute('data-navig-open', '1');
  return {ok: true, model: btn.getAttribute('aria-label')};
}
"""

#: Read the open menu. ``menuitemradio`` = selectable; ``menuitem`` = a submenu (gated tier).
LIST_MODELS = r"""
() => {
  const visible = (el) => {
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  };
  const items = Array.from(document.querySelectorAll('[role="menuitemradio"],[role="menuitem"]'))
    .filter(visible)
    .map((el) => {
      const lines = (el.innerText || '').split('\n').map((s) => s.trim()).filter(Boolean);
      // The renderer wraps a tier badge ("Max", "New", "Thinking") onto its own line. A
      // one-word second line is part of the NAME; anything longer is the subtitle
      // ("Selects the best available model"). Splitting on that keeps "Kimi K3 Thinking"
      // matchable as the operator wrote it, without glueing prose onto "Best".
      let label = lines[0] || '';
      let detail = lines.slice(1).join(' ');
      if (lines.length > 1 && !lines[1].includes(' ')) {
        label = (label + ' ' + lines[1]).trim();
        detail = lines.slice(2).join(' ');
      }
      return {
        label,
        detail,
        role: el.getAttribute('role'),
        current: el.getAttribute('aria-checked') === 'true',
      };
    })
    .filter((it) => it.label);
  return items;
}
"""

#: Mark the radio item whose label matches, then click it from Python (Radix needs a real
#: pointer). Matching is exact-first, then case-insensitive, then prefix — see ``extract``.
MARK_MODEL = r"""
(label) => {
  document.querySelectorAll('[data-navig-pick]').forEach((el) => el.removeAttribute('data-navig-pick'));
  // Same label composition as LIST_MODELS: name + a one-word tier badge.
  const nameOf = (el) => {
    const lines = (el.innerText || '').split('\n').map((s) => s.trim()).filter(Boolean);
    let label = lines[0] || '';
    if (lines.length > 1 && !lines[1].includes(' ')) label = (label + ' ' + lines[1]).trim();
    return label;
  };
  const norm = (s) => (s || '').trim().toLowerCase().replace(/[\s\-_.,]+/g, '');
  const want = norm(label);
  const radios = Array.from(document.querySelectorAll('[role="menuitemradio"]'))
    .filter((el) => el.getBoundingClientRect().width > 0);
  const hit =
    radios.find((el) => norm(nameOf(el)) === want) ||
    radios.find((el) => norm(nameOf(el)).startsWith(want)) ||
    radios.find((el) => norm(nameOf(el)).includes(want));
  if (!hit) {
    const gated = Array.from(document.querySelectorAll('[role="menuitem"]'))
      .filter((el) => el.getBoundingClientRect().width > 0)
      .map((el) => nameOf(el));
    return {ok: false, error: 'no selectable model matched', gated: gated};
  }
  hit.setAttribute('data-navig-pick', '1');
  return {ok: true, label: nameOf(hit)};
}
"""

MARK_NEW_CHAT = r"""
() => {
  document.querySelectorAll('[data-navig-new]').forEach((el) => el.removeAttribute('data-navig-new'));
  const hit = Array.from(document.querySelectorAll('button, a')).find((el) => {
    const r = el.getBoundingClientRect();
    if (r.width <= 0) return false;
    const first = (el.innerText || '').split('\n')[0].trim();
    return first === 'New' || first === 'New chat';
  });
  if (!hit) return false;
  hit.setAttribute('data-navig-new', '1');
  return true;
}
"""

#: The sidebar's recent conversations. Each row carries a "Session options" button nested
#: inside wrappers that hold no text of their own, so the row is the first ancestor with
#: text — walking by child-count finds the 27px icon wrapper instead and reads nothing.
_ROWS_JS = r"""
  const rows = [];
  const optBtns = Array.from(document.querySelectorAll('button[aria-label="Session options"]'))
    .filter((b) => b.getBoundingClientRect().width > 0);
  for (const btn of optBtns) {
    let row = btn.parentElement;
    for (let i = 0; i < 5 && row; i++) {
      if ((row.innerText || '').trim().length > 0) break;
      row = row.parentElement;
    }
    if (!row) continue;
    const text = (row.innerText || '').trim().split('\n')[0].trim();
    if (!text) continue;
    rows.push({row, title: text});
  }
"""

THREADS = "() => {\n" + _ROWS_JS + r"""
  return rows.map((r, i) => ({index: i, title: r.title}));
}
"""

MARK_THREAD = "(index) => {\n" + _ROWS_JS + r"""
  if (index < 0 || index >= rows.length) {
    return {ok: false, error: 'no such thread', count: rows.length};
  }
  document.querySelectorAll('[data-navig-thread]').forEach((el) => el.removeAttribute('data-navig-thread'));
  // Mark the row's own title button: clicking the wrapper around an icon is a no-op.
  const hit = Array.from(rows[index].row.querySelectorAll('button'))
    .find((b) => (b.innerText || '').trim().length > 0) || rows[index].row;
  hit.setAttribute('data-navig-thread', '1');
  return {ok: true, title: rows[index].title};
}
"""

# ────────────────────────── modes and reasoning ──────────────────────────

#: Which mode the composer is in, and whether a Deep Research chip is showing.
#:
#: Search/Computer are a two-button toggle; the pressed button names the mode. Deep Research is
#: a *menu item* inside a conversation, so it is detected as a visible control naming it rather
#: than guessed from a URL.
READ_MODE = r"""
() => {
  const vis = (el) => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const composer = document.querySelector('#ask-input');
  if (!composer) return {mode: 'unknown', research: false, reason: 'no composer'};
  let root = composer;
  for (let i = 0; i < 8; i++) root = root.parentElement || root;

  const buttons = Array.from(root.querySelectorAll('button,[role="button"]'))
    .filter(vis)
    .map((b) => ({
      text: (b.innerText || '').trim().toLowerCase(),
      aria: (b.getAttribute('aria-label') || '').trim().toLowerCase(),
      pressed: b.getAttribute('aria-pressed'),
    }));
  const byText = (want) => buttons.find((b) => b.text === want || b.aria === want);
  const pressedName = (name) => {
    const b = byText(name);
    return !!b && (b.pressed === 'true' || b.pressed === null);
  };
  let mode = 'unknown';
  if (pressedName('computer')) mode = 'computer';
  else if (pressedName('search')) mode = 'search';

  const research = Array.from(root.querySelectorAll('button,[data-testid]'))
    .filter(vis)
    .some((el) => {
      const label = ((el.getAttribute('aria-label') || '') + ' ' + (el.innerText || '')).trim();
      return /deep\s*research/i.test(label) && !el.getAttribute('aria-haspopup');
    });
  return {mode, research, buttons};
}
"""

#: Mark the composer's Search/Computer button so Python can click it with a real pointer.
MARK_MODE_BUTTON = r"""
(name) => {
  document.querySelectorAll('[data-navig-mode]').forEach((el) => el.removeAttribute('data-navig-mode'));
  const composer = document.querySelector('#ask-input');
  if (!composer) return {ok: false, error: 'no composer on screen'};
  let root = composer;
  for (let i = 0; i < 8; i++) root = root.parentElement || root;
  const want = String(name || '').toLowerCase();
  const vis = (el) => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const hit = Array.from(root.querySelectorAll('button,[role="button"]')).filter(vis).find((el) => {
    const text = (el.innerText || '').trim().toLowerCase();
    const aria = (el.getAttribute('aria-label') || '').trim().toLowerCase();
    return text === want || aria === want;
  });
  if (!hit) return {ok: false, error: 'no ' + want + ' button in the composer'};
  hit.setAttribute('data-navig-mode', '1');
  return {ok: true, pressed: hit.getAttribute('aria-pressed') === 'true'};
}
"""

#: Mark the chevron of the active mode button (its menu holds Deep Research and the others).
MARK_MODE_CHEVRON = r"""
() => {
  document.querySelectorAll('[data-navig-mode-open]').forEach((el) => el.removeAttribute('data-navig-mode-open'));
  const chev = document.querySelector('[data-testid="ask-input-mode-toggle-chevron-slot"]');
  if (!chev) return {ok: false, error: 'no mode menu on this screen'};
  const button = chev.closest('button') || chev;
  button.setAttribute('data-navig-mode-open', '1');
  return {ok: true};
}
"""

#: Mark a mode-menu entry by label prefix ("Deep Research", "Model Council", "Learn Step by Step").
MARK_MODE_ITEM = r"""
(label) => {
  document.querySelectorAll('[data-navig-mode-item]').forEach((el) => el.removeAttribute('data-navig-mode-item'));
  const want = String(label || '').trim().toLowerCase();
  const vis = (el) => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const hit = Array.from(document.querySelectorAll('[role="menuitem"],[role="menuitemradio"],[role="menuitemcheckbox"]'))
    .filter(vis)
    .find((el) => (el.innerText || '').trim().toLowerCase().startsWith(want));
  if (!hit) return {ok: false, error: 'no menu entry starting with ' + want};
  hit.setAttribute('data-navig-mode-item', '1');
  return {
    ok: true,
    disabled: hit.getAttribute('aria-disabled') === 'true' || hit.getAttribute('data-disabled') === '',
    checked: hit.getAttribute('aria-checked') || hit.getAttribute('data-state') || '',
  };
}
"""

#: A reasoning/thinking/effort control, if a future build ships one. Empty today — the account's
#: reasoning lives in the model names ("… Thinking"), so routing satisfies it by model choice.
REASONING_CONTROLS = r"""
() => {
  const vis = (el) => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  return Array.from(document.querySelectorAll('[role="switch"],[role="checkbox"],[aria-label]'))
    .filter(vis)
    .filter((el) => /^(reasoning|thinking|think|effort)\b/i.test(
      (el.getAttribute('aria-label') || '') + ' ' + (el.innerText || '')
    ))
    .map((el) => ({
      role: el.getAttribute('role') || el.tagName.toLowerCase(),
      label: (el.getAttribute('aria-label') || el.innerText || '').trim().slice(0, 40),
      checked: el.getAttribute('aria-checked') || el.getAttribute('data-state') || '',
    }));
}
"""

# ────────────────────────── cleaning up after a session ──────────────────────────

#: Every conversation in the app's sidebar: the row text (its first prompt), whether it is the
#: open one, and whether it can be acted on. This is the app's own history — the only place a
#: delegated conversation can be deleted from, since the app has no delete API.
SIDEBAR_ROWS = r"""() => {
  const vis = (el) => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const rows = [];
  for (const btn of Array.from(document.querySelectorAll('button[aria-label="Session options"]')).filter(vis)) {
    let row = btn.parentElement;
    for (let i = 0; i < 5 && row; i++) {
      if ((row.innerText || '').trim().length > 0) break;
      row = row.parentElement;
    }
    if (!row) continue;
    rows.push({
      title: (row.innerText || '').trim().split('\n')[0].trim(),
      active: row.getAttribute('aria-current') === 'page' || !!row.querySelector('[aria-current="page"]'),
    });
  }
  return rows;
}
"""

#: The conversation's first prompt — what the app's history shows for the row. Used when a
#: registry row predates the stored title: open the id, read the first question, delete by it.
FIRST_QUESTION = r"""
() => {
  const blocks = Array.from(document.querySelectorAll('[data-renderer="lm"]'))
    .filter((el) => !el.classList.contains('prose'));
  const first = blocks[0];
  return first ? (first.innerText || '').trim().replace(/\s+/g, ' ').slice(0, 200) : '';
}
"""

#: Mark the options trigger of the row the app shows as OPEN. This is the precise handle when
#: several conversations share a first prompt: open the one you mean by its id, then delete the
#: row the app marks as current.
MARK_ACTIVE_SESSION_OPTIONS = r"""
() => {
  document.querySelectorAll('[data-navig-row-options]').forEach((el) => el.removeAttribute('data-navig-row-options'));
  const vis = (el) => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const norm = (s) => String(s || '').toLowerCase().replace(/\s+/g, ' ').trim();
  for (const btn of Array.from(document.querySelectorAll('button[aria-label="Session options"]')).filter(vis)) {
    let row = btn.parentElement;
    for (let i = 0; i < 5 && row; i++) {
      if ((row.innerText || '').trim().length > 0) break;
      row = row.parentElement;
    }
    if (!row) continue;
    const active = row.getAttribute('aria-current') === 'page' || !!row.querySelector('[aria-current="page"]');
    if (!active) continue;
    btn.scrollIntoView({block: 'center'});
    btn.setAttribute('data-navig-row-options', '1');
    return {ok: true, title: norm((row.innerText || '').split('\n')[0])};
  }
  return {ok: false, error: 'no conversation is marked as open'};
}
"""

#: Mark the "Session options" trigger of the row whose title matches. The app has no ids in the
#: DOM, so the row text (the first prompt) is the handle — matched exactly on a normalised prefix,
#: never by position.
MARK_SESSION_OPTIONS = r"""
(title) => {
  document.querySelectorAll('[data-navig-row-options]').forEach((el) => el.removeAttribute('data-navig-row-options'));
  const norm = (s) => String(s || '').toLowerCase().replace(/\s+/g, ' ').trim();
  const want = norm(title);
  if (!want) return {ok: false, error: 'no title to look for'};
  const vis = (el) => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const candidates = [];
  for (const btn of Array.from(document.querySelectorAll('button[aria-label="Session options"]')).filter(vis)) {
    let row = btn.parentElement;
    for (let i = 0; i < 5 && row; i++) {
      if ((row.innerText || '').trim().length > 0) break;
      row = row.parentElement;
    }
    if (!row) continue;
    const text = norm((row.innerText || '').split('\n')[0]);
    if (!text) continue;
    const shared = Math.min(text.length, want.length);
    const prefix = text.slice(0, 40) === want.slice(0, 40) ||
                   (shared >= 24 && (text.startsWith(want.slice(0, 40)) || want.startsWith(text.slice(0, 40))));
    if (prefix) candidates.push({btn, text});
  }
  if (!candidates.length) return {ok: false, error: 'no sidebar row starts with ' + want.slice(0, 40)};
  if (candidates.length > 1) {
    return {ok: false, error: 'ambiguous', candidates: candidates.map((c) => c.text)};
  }
  candidates[0].btn.scrollIntoView({block: 'center'});
  candidates[0].btn.setAttribute('data-navig-row-options', '1');
  return {ok: true, title: candidates[0].text};
}
"""

#: Mark the title button of the row previously marked by :data:`MARK_SESSION_OPTIONS`, so a
#: click opens the conversation (the options button sits inside the same row).
MARK_ROW_TITLE = r"""
() => {
  document.querySelectorAll('[data-navig-row-title]').forEach((el) => el.removeAttribute('data-navig-row-title'));
  const options = document.querySelector('[data-navig-row-options]');
  if (!options) return {ok: false, error: 'no marked row'};
  let row = options.parentElement;
  for (let i = 0; i < 5 && row; i++) {
    if ((row.innerText || '').trim().length > 0) break;
    row = row.parentElement;
  }
  if (!row) return {ok: false, error: 'no row around the options button'};
  const title = Array.from(row.querySelectorAll('button'))
    .find((b) => (b.innerText || '').trim().length > 0);
  if (!title) return {ok: false, error: 'the row has no title button'};
  title.setAttribute('data-navig-row-title', '1');
  return {ok: true};
}
"""

#: Mark an entry of the open session menu by exact label (Pin / Rename / Delete).
MARK_SESSION_ITEM = r"""
(label) => {
  document.querySelectorAll('[data-navig-session-item]').forEach((el) => el.removeAttribute('data-navig-session-item'));
  const vis = (el) => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const want = String(label || '').trim().toLowerCase();
  const item = Array.from(document.querySelectorAll('[role="menuitem"],[role="menuitemradio"]'))
    .filter(vis)
    .find((el) => (el.innerText || '').trim().toLowerCase() === want);
  if (!item) {
    const labels = Array.from(document.querySelectorAll('[role="menuitem"]')).filter(vis)
      .map((el) => (el.innerText || '').trim());
    return {ok: false, error: 'no menu entry ' + want, labels};
  }
  item.setAttribute('data-navig-session-item', '1');
  return {ok: true};
}
"""

#: The delete confirmation: a dialog that says "Delete session?" with Delete / Cancel.
DELETE_DIALOG = r"""
() => {
  const vis = (el) => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const dialog = Array.from(document.querySelectorAll('[role="dialog"],[role="alertdialog"]'))
    .filter(vis)
    .find((d) => /delete\s*session/i.test(d.innerText || ''));
  if (!dialog) return {open: false};
  return {
    open: true,
    text: (dialog.innerText || '').replace(/\s+/g, ' ').trim().slice(0, 200),
    buttons: Array.from(dialog.querySelectorAll('button')).filter(vis).map((b) => (b.innerText || '').trim()),
  };
}
"""

#: Mark the confirmation dialog's own button (its "Delete", not the menu's).
MARK_DIALOG_ACTION = r"""
(label) => {
  document.querySelectorAll('[data-navig-dialog-action]').forEach((el) => el.removeAttribute('data-navig-dialog-action'));
  const vis = (el) => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const want = String(label || '').trim().toLowerCase();
  const dialog = Array.from(document.querySelectorAll('[role="dialog"],[role="alertdialog"]')).filter(vis)
    .find((d) => /delete\s*session/i.test(d.innerText || ''));
  if (!dialog) return {ok: false, error: 'no delete confirmation on screen'};
  const button = Array.from(dialog.querySelectorAll('button')).filter(vis)
    .find((b) => (b.innerText || '').trim().toLowerCase() === want);
  if (!button) return {ok: false, error: 'the confirmation has no ' + want + ' button'};
  button.setAttribute('data-navig-dialog-action', '1');
  return {ok: true};
}
"""



# ────────────────────────── capabilities: modes, connectors, attachments ────────────────────
#
# The composer's "Add files or tools" menu is the one place this build exposes its modes
# (Search / Deep research / Learn step by step / Model council), its connectors as checkboxes
# (Web, Academic, Figma, …) and the file-upload entry. Everything below reads or clicks that one
# menu — there is no second surface for these controls.

#: Mark the composer's tools trigger ("Add files or tools").
MARK_TOOLS_MENU = r"""
() => {
  document.querySelectorAll('[data-navig-tools]').forEach((el) => el.removeAttribute('data-navig-tools'));
  const vis = (el) => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const btn = [...document.querySelectorAll('button')].filter(vis)
    .find((b) => /add files or tools/i.test(b.getAttribute('aria-label') || ''));
  if (!btn) return {ok: false, error: 'no "Add files or tools" button in the composer'};
  btn.setAttribute('data-navig-tools', '1');
  return {ok: true};
}
"""

#: Every entry of the open tools menu, with the state the app reports for it.
TOOLS_ITEMS = r"""
() => {
  const vis = (el) => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const menu = document.querySelector('[role="menu"]');
  if (!menu) return {open: false, items: []};
  return {
    open: true,
    items: [...menu.querySelectorAll('[role="menuitem"],[role="menuitemradio"],[role="menuitemcheckbox"]')]
      .filter(vis)
      .map((el) => ({
        role: el.getAttribute('role'),
        text: (el.innerText || '').trim().replace(/\s+/g, ' ').slice(0, 60),
        checked: el.getAttribute('aria-checked'),
        disabled: el.getAttribute('aria-disabled') === 'true' || el.getAttribute('data-disabled') === '',
      })),
  };
}
"""

#: Mark one tools-menu entry by a case-insensitive exact-or-prefix label match.
MARK_TOOLS_ITEM = r"""
(label) => {
  document.querySelectorAll('[data-navig-tools-item]').forEach((el) => el.removeAttribute('data-navig-tools-item'));
  const vis = (el) => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const want = String(label || '').trim().toLowerCase();
  const menu = document.querySelector('[role="menu"]');
  if (!menu) return {ok: false, error: 'the tools menu is not open'};
  const items = [...menu.querySelectorAll('[role="menuitem"],[role="menuitemradio"],[role="menuitemcheckbox"]')]
    .filter(vis);
  const hit = items.find((el) => (el.innerText || '').trim().toLowerCase().startsWith(want));
  if (!hit) {
    return {ok: false, error: 'no tools entry starts with ' + want,
            labels: items.map((el) => (el.innerText || '').trim().slice(0, 40))};
  }
  hit.scrollIntoView({block: 'center'});
  hit.setAttribute('data-navig-tools-item', '1');
  return {
    ok: true,
    role: hit.getAttribute('role'),
    checked: hit.getAttribute('aria-checked'),
    disabled: hit.getAttribute('aria-disabled') === 'true' || hit.getAttribute('data-disabled') === '',
    text: (hit.innerText || '').trim(),
  };
}
"""

#: The hidden file input the composer uploads through (the menu simply opens its chooser).
FILE_INPUT = r"""
() => {
  const inputs = [...document.querySelectorAll('input[type="file"]')];
  const first = inputs[0];
  if (!first) return {found: false};
  return {
    found: true,
    multiple: !!first.multiple,
    accept: (first.getAttribute('accept') || '').slice(0, 400),
  };
}
"""

#: Files attached to the draft. The app renders each one as a chip whose remove/preview buttons
#: carry the file name in their aria-label — that, not the chip's visual text, is the handle.
ATTACHMENTS = r"""
() => {
  const vis = (el) => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const names = [];
  for (const el of document.querySelectorAll(
    '[data-testid="remove-uploaded-file"], button[aria-label^="Preview "]')) {
    if (!vis(el)) continue;
    const aria = el.getAttribute('aria-label') || '';
    const match = aria.match(/^(?:Remove|Preview)\s+(.+)$/i);
    if (match) names.push(match[1].trim());
  }
  return [...new Set(names)].slice(0, 10);
}
"""

#: Remove every attachment from the draft (so a failed request does not leave files attached).
CLEAR_ATTACHMENTS = r"""
() => {
  const vis = (el) => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const buttons = [...document.querySelectorAll('[data-testid="remove-uploaded-file"]')].filter(vis);
  for (const button of buttons) button.click();
  return {removed: buttons.length};
}
"""


#: Images the conversation shows: the answer's own images AND the image-result cards the app
#: renders beside it (they come from st.perplexity.ai). Citation favicons, the account avatar and
#: small chrome icons are excluded by URL and by size — a content image is large.
ANSWER_IMAGES = r"""
() => {
  const vis = (el) => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const skip = (src) => /favicons|googleusercontent\.com\/a\/|avatar|profile|logo|icon/i.test(src);
  const urls = [];
  for (const img of document.querySelectorAll('img')) {
    if (!vis(img)) continue;
    const src = img.currentSrc || img.src || '';
    const width = img.getBoundingClientRect().width;
    if (!src || src.startsWith('data:') || skip(src) || width < 120) continue;
    urls.push(src);
  }
  return [...new Set(urls)].slice(0, 20);
}
"""


#: The composer's active-mode chip: the app renders it inside the mode toggle as a button whose
#: text is the mode name ("Search", "Deep research", "Learn step by step", "Computer"). Reading
#: it does not depend on the tools menu being open.
MODE_CHIP = r"""
() => {
  const vis = (el) => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const composer = document.querySelector('#ask-input');
  if (!composer) return '';
  let root = composer;
  for (let i = 0; i < 8; i++) root = root.parentElement || root;
  const wrapper = root.querySelector('[data-testid="ask-input-mode-toggle-width-wrapper"]');
  const scope = wrapper ? (wrapper.parentElement || wrapper) : root;
  const labels = [];
  for (const btn of scope.querySelectorAll('button,[role="button"]')) {
    if (!vis(btn)) continue;
    const text = (btn.innerText || '').trim().replace(/\s+/g, ' ');
    if (!text || text.length > 30) continue;
    if (btn.closest('[data-testid="ask-input-mode-toggle-chevron-slot"]')) continue;
    labels.push(text);
  }
  return labels[0] || '';
}
"""


#: The three Computer surfaces are pages, not chat: each lists cards in <main>. Cards are
#: sometimes <button>s (skills), sometimes list items (artifacts) — read both, and drop the page
#: chrome so "Create skill" or "View all" never looks like a card.
SURFACE_CARDS = r"""
(kind) => {
  const vis = (el) => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const main = document.querySelector('main') || document.body;
  const CHROME = new Set(['create skill', 'create', 'all sources', 'all categories', 'view all',
                          'install', 'installed', 'grid view', 'list view', 'search artifacts',
                          'show previous skills', 'show next skills', 'filter by type',
                          'include system-managed automations', 'shuffle automation templates',
                          'add files or tools', 'standard', 'dictation', 'use voice mode']);
  const cards = [];
  for (const sel of ['[role="listitem"]', 'article', 'li', 'button']) {
    for (const el of main.querySelectorAll(sel)) {
      if (!vis(el)) continue;
      const text = (el.innerText || '').trim();
      if (text.length < 20) continue;
      if (CHROME.has(text.toLowerCase())) continue;
      cards.push(text);
    }
    if (cards.length) break;
  }
  const empty = /no artifacts yet|no automations|no skills yet|nothing here yet/i.test(
    (main.innerText || '').replace(/\s+/g, ' '));
  return {text: (main.innerText || '').replace(/\s+/g, ' ').slice(0, 600),
          cards: [...new Set(cards)].slice(0, 40), empty};
}
"""

#: The empty state and the "you need more credits" gate both live in the page body.
SURFACE_TEXT = r"""
() => {
  const main = document.querySelector('main') || document.body;
  return {
    text: (main.innerText || '').replace(/\s+/g, ' ').slice(0, 1200),
    title: document.title,
    url: location.href,
    body: (document.body ? document.body.innerText : '').replace(/\s+/g, ' ').slice(-1200),
  };
}
"""

#: Click the first visible element whose trimmed label equals ``label``.
CLICK_LABEL = r"""
(label) => {
  document.querySelectorAll('[data-navig-click]').forEach((el) => el.removeAttribute('data-navig-click'));
  const vis = (el) => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const wanted = String(label).trim().toLowerCase();
  const hit = [...document.querySelectorAll('button,a,[role="button"],[role="menuitem"]')]
    .filter(vis)
    .find((el) => (el.innerText || el.getAttribute('aria-label') || '').trim().toLowerCase() === wanted);
  if (!hit) return {ok: false};
  hit.setAttribute('data-navig-click', '1');
  return {ok: true};
}
"""

#: Mark the Install button inside the skill card whose name starts with ``name``.
MARK_INSTALL = r"""
(name) => {
  document.querySelectorAll('[data-navig-install]').forEach((el) => el.removeAttribute('data-navig-install'));
  const vis = (el) => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const wanted = String(name).trim().toLowerCase();
  let best = null;
  let bestLen = Infinity;
  for (const btn of document.querySelectorAll('button')) {
    if (!vis(btn)) continue;
    if (!/^install$/i.test((btn.innerText || '').trim())) continue;
    let scope = btn.parentElement;
    for (let i = 0; i < 8 && scope; i++) {
      const text = (scope.innerText || '').trim().toLowerCase();
      if (text.includes(wanted) && text.length < bestLen) { best = btn; bestLen = text.length; break; }
      scope = scope.parentElement;
    }
  }
  if (!best) return {ok: false};
  best.setAttribute('data-navig-install', '1');
  return {ok: true};
}
"""


#: Move the pointer onto the card whose text starts with ``name`` so its Install button renders.
HOVER_SKILL = r"""
(name) => {
  document.querySelectorAll('[data-navig-skill]').forEach((el) => el.removeAttribute('data-navig-skill'));
  const vis = (el) => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const wanted = String(name).trim().toLowerCase();
  const hit = [...document.querySelectorAll('button,[role="button"],article,li,div')]
    .filter(vis)
    .filter((el) => {
      const text = (el.innerText || '').trim().toLowerCase();
      return text.startsWith(wanted) && text.length < 400;
    })
    .sort((a, b) => (a.innerText || '').length - (b.innerText || '').length)[0];
  if (!hit) return {ok: false};
  hit.setAttribute('data-navig-skill', '1');
  return {ok: true};
}
"""


#: The composer's mode chip as a *button* (clicking it opens the mode menu).
MARK_MODE_CHIP = r"""
() => {
  document.querySelectorAll('[data-navig-mode-chip]').forEach((el) => el.removeAttribute('data-navig-mode-chip'));
  const vis = (el) => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const composer = document.querySelector('#ask-input');
  if (!composer) return {ok: false, why: 'no composer'};
  let root = composer;
  for (let i = 0; i < 8; i++) root = root.parentElement || root;
  const labels = ['search', 'computer', 'deep research', 'learn step by step'];
  for (const btn of root.querySelectorAll('button')) {
    if (!vis(btn)) continue;
    const text = (btn.innerText || '').trim().replace(/\s+/g, ' ').toLowerCase();
    if (!text || text.length > 25) continue;
    if (!labels.some((label) => text === label || text.startsWith(label))) continue;
    if (btn.closest('[data-testid="ask-input-mode-toggle-chevron-slot"]')) continue;
    btn.setAttribute('data-navig-mode-chip', '1');
    return {ok: true, label: text};
  }
  return {ok: false, why: 'no mode chip'};
}
"""


#: The model menu shows the selected model's own "Thinking" switch (a role="switch" with the
#: label "Thinking", aria-checked on/off). This program reports it; MARK_THINKING clicks it.
THINKING_STATE = r"""
() => {
  const vis = (el) => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const wanted = (el) => /thinking/i.test(
    ((el.getAttribute('aria-label') || '') + ' ' + (el.innerText || '')).trim());
  const candidates = [...document.querySelectorAll('[role="switch"],[role="checkbox"]')].filter(vis);
  const hit = candidates.find(wanted) || null;
  if (!hit) {
    // Some builds label the switch only by its row text.
    const row = [...document.querySelectorAll('button,div')].filter(vis)
      .find((el) => /^thinking\b/i.test((el.innerText || '').trim()) && el.querySelector('[role="switch"]'));
    if (!row) return {supported: false, on: false};
    const sw = row.querySelector('[role="switch"]');
    return {supported: true, on: sw.getAttribute('aria-checked') === 'true'};
  }
  return {supported: true, on: hit.getAttribute('aria-checked') === 'true'};
}
"""

MARK_THINKING = r"""
() => {
  document.querySelectorAll('[data-navig-thinking]').forEach((el) => el.removeAttribute('data-navig-thinking'));
  const vis = (el) => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const wanted = (el) => /thinking/i.test(
    ((el.getAttribute('aria-label') || '') + ' ' + (el.innerText || '')).trim());
  const hit = [...document.querySelectorAll('[role="switch"],[role="checkbox"]')].filter(vis).find(wanted);
  if (!hit) return {ok: false};
  hit.setAttribute('data-navig-thinking', '1');
  return {ok: true};
}
"""


#: A freshly installed app opens a 2-step welcome dialog (Continue / Skip / Close). It dims the
#: page and intercepts clicks, so the composer and the model menu are unusable until it is gone.
DISMISS_ONBOARDING = r"""
() => {
  const vis = (el) => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const dialog = [...document.querySelectorAll('[role="dialog"]')].filter(vis)[0];
  if (!dialog) return {open: false, clicked: ''};
  const labels = ['Continue', 'Skip', 'Close', 'Done', 'Get started'];
  for (const label of labels) {
    const button = [...dialog.querySelectorAll('button')].filter(vis)
      .find((el) => (el.innerText || el.getAttribute('aria-label') || '').trim() === label);
    if (button) {
      button.setAttribute('data-navig-dismiss', '1');
      return {open: true, clicked: label};
    }
  }
  return {open: true, clicked: ''};
}
"""
