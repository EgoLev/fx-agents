/* Conversation transport and presentation only. FrameX retains action authority. */
(() => {
  'use strict';
  const $ = id => document.getElementById(id);
  const terminal = new Set(['finished', 'stopped', 'failed', 'rejected', 'expired']);
  const labels = FxI18n.lazy({allow_write: 'Dateien anlegen', allow_edit: 'Dateien ändern und wiederherstellen',
    allow_delegation: 'Dateiprüfungen anfordern', allow_memory_write: 'Erinnerungen vorschlagen',
    allow_search: 'Im Web suchen, wenn nötig', require_citations: 'Quellenzitate verlangen', allow_mcp: 'MCP-Server lesen, wenn nötig'});
  const state = {epoch: 0, view: 0, session: null, conversation: null, tail: null,
    cache: new Map(), shown: 8, pending: null, sending: false, timer: null, refreshing: null,
    history: [], nextHistory: null, historyVersion: 0, renderKey: ''};
  class Stale extends Error {}
  const activity = window.PraxisActivity({api, node, human: text => human(text), describe,
    openConversation, openNew: newScheduled});
  const current = (epoch, view = state.view) => epoch === state.epoch && view === state.view;
  // Status words from the service, shown in German; unknown ones fall back to the raw word.
  const statusDe = FxI18n.lazy({finished: 'abgeschlossen', completed: 'erledigt', blocked: 'blockiert', running: 'läuft', queued: 'wartet',
    failed: 'fehlgeschlagen', stopped: 'gestoppt', rejected: 'abgelehnt', expired: 'abgelaufen', needs_resolution: 'Klärung nötig',
    awaiting_user: 'wartet auf Antwort', awaiting_review: 'wartet auf Prüfung', token_budget_exhausted: 'Token-Budget aufgebraucht',
    usage_unknown: 'Verbrauch unbekannt', repair_stalled: 'Reparatur festgefahren', cost_budget_exhausted: 'Kostenbudget aufgebraucht',
    cost_unknown: 'Kosten unbekannt', cost_bound_violated: 'Kostengrenze verletzt', execution_failed: 'Ausführung fehlgeschlagen',
    pending: 'offen', issued: 'ausgelöst', settled: 'erledigt', cancelled: 'beendet', acknowledged: 'bestätigt', delivered: 'zugestellt',
    interrupted: 'unterbrochen', quiescent: 'ruht', unavailable: 'nicht verfügbar', active: 'aktiv',
    execution_stopped: 'gestoppt', execution_failed: 'Ausführung fehlgeschlagen', execution_rejected: 'abgelehnt',
    execution_needs_resolution: 'Klärung nötig'});
  const human = text => statusDe[String(text || 'unavailable')] || String(text || 'unavailable').replaceAll('_', ' ');
  const rules = window.PraxisRules({api, node});
  const memoryView = window.PraxisMemory({api, node});
  // Load the history first, so the new run's conversation shows its request as title and in the list.
  const agentsView = window.PraxisAgents({api, node, human: text => human(text), session: () => state.session || {},
    openConversation: async id => { await history(); await openConversation(id); },
    openRules: name => openSettings('rules', name)});
  const artifacts = window.PraxisArtifacts({api, node, human, guard: () => {
    const epoch = state.epoch, view = state.view; return () => current(epoch, view);
  }});
  // Markdown of model answers, built as DOM nodes (never innerHTML): headings, lists,
  // tables, code, bold/italic/code spans and http(s) links. Anything else stays text.
  function inline(text) {
    const out = document.createDocumentFragment();
    const pattern = /(`[^`]+`|\*\*[^*]+\*\*|\*[^*\s][^*]*\*|\[[^\]]+\]\((https?:\/\/[^\s)]+)\)|https?:\/\/[^\s<>()]+[^\s<>().,;:!?])/g;
    let last = 0, m;
    while ((m = pattern.exec(text))) {
      if (m.index > last) out.append(text.slice(last, m.index));
      const t = m[0];
      let el;
      if (t.startsWith('`')) el = node('code', t.slice(1, -1));
      else if (t.startsWith('**')) { el = document.createElement('strong'); el.append(inline(t.slice(2, -2))); }
      else if (t.startsWith('*')) { el = document.createElement('em'); el.append(inline(t.slice(1, -1))); }
      else {
        const href = m[2] || t;
        el = node('a', m[2] ? t.slice(1, t.indexOf('](')) : t);
        el.href = href; el.target = '_blank'; el.rel = 'noopener noreferrer';
      }
      out.append(el);
      last = m.index + t.length;
    }
    if (last < text.length) out.append(text.slice(last));
    return out;
  }
  function markdown(source) {
    const box = node('div', null, 'answer md');
    const lines = String(source).replace(/\r\n?/g, '\n').split('\n');
    const cells = row => row.trim().replace(/^\||\|$/g, '').split('|').map(c => c.trim());
    let i = 0;
    while (i < lines.length) {
      const line = lines[i];
      if (!line.trim()) { i++; continue; }
      if (/^```/.test(line)) {
        const code = [];
        for (i++; i < lines.length && !/^```/.test(lines[i]); i++) code.push(lines[i]);
        i++;
        const pre = node('pre'); pre.append(node('code', code.join('\n'))); box.append(pre); continue;
      }
      const h = /^(#{1,4})\s+(.*)$/.exec(line);
      if (h) { const el = document.createElement('h' + Math.min(6, h[1].length + 2)); el.append(inline(h[2])); box.append(el); i++; continue; }
      if (/^\s*\|.*\|\s*$/.test(line) && i + 1 < lines.length && /^\s*\|?\s*:?-{2,}/.test(lines[i + 1])) {
        const table = node('table'), head = node('thead'), body = node('tbody'), tr = node('tr');
        for (const c of cells(line)) { const th = node('th'); th.append(inline(c)); tr.append(th); }
        head.append(tr);
        for (i += 2; i < lines.length && /^\s*\|.*\|\s*$/.test(lines[i]); i++) {
          const row = node('tr');
          for (const c of cells(lines[i])) { const td = node('td'); td.append(inline(c)); row.append(td); }
          body.append(row);
        }
        table.append(head, body);
        const wrap = node('div', null, 'md-table'); wrap.append(table); box.append(wrap); continue;
      }
      const bullet = /^\s*([-*•]|\d+[.)])\s+/;
      if (bullet.test(line)) {
        const list = node(/^\s*\d/.test(line) ? 'ol' : 'ul');
        for (; i < lines.length && bullet.test(lines[i]); i++) {
          const li = node('li'); li.append(inline(lines[i].replace(bullet, ''))); list.append(li);
        }
        box.append(list); continue;
      }
      const para = [];
      for (; i < lines.length && lines[i].trim() && !/^```|^#{1,4}\s/.test(lines[i]) && !bullet.test(lines[i])
             && !(/^\s*\|.*\|\s*$/.test(lines[i]) && /^\s*\|?\s*:?-{2,}/.test(lines[i + 1] || '')); i++) para.push(lines[i]);
      const p = node('p');
      para.forEach((text, n) => { if (n) p.append(document.createElement('br')); p.append(inline(text)); });
      box.append(p);
    }
    return box;
  }

  document.addEventListener('change', event => {
    if (event.target && event.target.id === 'model-choice') try { localStorage.setItem('framex-agents-model', event.target.value); } catch (_) {}
    // Ticked tools are kept for the next tasks of this browser;
    // each task still sends its own explicit selection, so the service grants nothing implicitly.
    if (event.target?.dataset?.command) try {
      localStorage.setItem('framex-agents-commands', JSON.stringify([...$('command-choices').querySelectorAll('input:checked')].map(el => el.value)));
    } catch (_) {}
  });
  function keptCommands() { try { return new Set(JSON.parse(localStorage.getItem('framex-agents-commands') || '[]')); } catch (_) { return new Set(); } }
  function node(tag, text, className) {
    const el = document.createElement(tag);
    if (text !== undefined) el.textContent = text;
    if (className) el.className = className;
    return el;
  }
  function notice(message = '', kind = '') { $('notice').textContent = message; $('notice').hidden = !message; $('notice').dataset.kind = kind; }
  async function api(path, payload, bytes = false) {
    const epoch = state.epoch, controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 10000);
    try {
      const response = await fetch(path, {method: payload === undefined ? 'GET' : 'POST',
        // No sign-in: the service runs on this computer only and admits its own page (same origin).
        headers: payload === undefined ? {} : {'Content-Type': 'application/json'},
        credentials: 'omit', cache: 'no-store', redirect: 'error', signal: controller.signal,
        ...(payload === undefined ? {} : {body: JSON.stringify(payload)})});
      const body = bytes && response.ok ? await response.arrayBuffer() : await response.json();
      if (epoch !== state.epoch) throw new Stale();
      if (!response.ok) {
        const error = new Error(body.error || L('Auftrag abgelehnt.'));
        error.status = response.status;
        throw error;
      }
      if (bytes && body.byteLength > 262144) throw new Error(L('Die aufgezeichnete Datei überschreitet die Download-Grenze.'));
      return body;
    } finally { clearTimeout(timeout); }
  }
  function selection() {
    const options = {steps: Number($('steps').value)};
    for (const input of $('permission-fields').querySelectorAll('input[data-flag]')) {
      if (input.checked && !input.disabled) options[input.dataset.flag] = true;
    }
    // Web search is offered as permitted-not-owed: the agent searches when the request needs it.
    if (options.allow_search) options.search_optional = true;
    if (options.allow_mcp) options.mcp_optional = true;
    for (const [key, selector] of [['web_sources', 'input[data-source]'], ['skill_names', 'input[data-skill]'], ['allow_commands', 'input[data-command]']]) {
      const values = [...$('permission-fields').querySelectorAll(selector)].filter(el => el.checked).map(el => el.value);
      if (values.length) options[key] = values;
    }
    if ($('memory-profile').value) options.memory_profile = $('memory-profile').value;
    if ($('model-choice').value) options.model = $('model-choice').value;
    if ($('token-limit').value) options.token_limit = Number($('token-limit').value);
    return options;
  }
  function describe(options) {
    const parts = Object.entries(labels).filter(([key]) => options[key]).map(([, text]) => text);
    if (options.web_sources?.length) parts.push(L('Quellen: ') + options.web_sources.join(', '));
    if (options.skill_names?.length) parts.push(L('Skills: ') + options.skill_names.join(', '));
    if (options.allow_commands?.length) parts.push(L('Werkzeuge: ') + options.allow_commands.join(', '));
    if (options.memory_profile) parts.push(L('Gedächtnis: ') + options.memory_profile);
    return parts.length ? parts.join(' · ') : L('Nur Lesen im Arbeitsordner');
  }
  function changedSelection() {
    const cited = $('permission-fields').querySelector('[data-flag="require_citations"]');
    const memory = $('permission-fields').querySelector('[data-flag="allow_memory_write"]');
    if (cited) {
      cited.disabled = !($('permission-fields').querySelector('[data-source]:checked') ||
        $('permission-fields').querySelector('[data-flag="allow_search"]:checked'));
      if (cited.disabled) cited.checked = false;
    }
    if (memory) { memory.disabled = !$('memory-profile').value; if (memory.disabled) memory.checked = false; }
    const options = selection();
    const count = Object.keys(labels).filter(key => options[key]).length + (options.web_sources?.length || 0) +
      (options.skill_names?.length || 0) + (options.allow_commands?.length || 0) + Number(Boolean(options.memory_profile));
    $('selection-count').textContent = count ? count + L(' ausgewählt') : L('Nur Lesen');
  }
  function resetSelections() {
    // Defaults: reading (web, MCP) permitted-not-owed and skills offered; other effects stay unticked.
    // Tools keep the user's own last ticks.
    const kept = keptCommands();
    for (const el of $('permission-fields').querySelectorAll('input[type="checkbox"]'))
      el.checked = el.dataset.flag === 'allow_search' || el.dataset.flag === 'allow_mcp' || el.dataset.skill === 'true'
        || el.dataset.command === 'true' && kept.has(el.value);
    // The operator's default memory (service.json memory_default) is preselected with permission to remember.
    const preset = state.session?.memory_default || '';
    $('memory-profile').value = [...$('memory-profile').options].some(o => o.value === preset) ? preset : '';
    const remember = $('permission-fields').querySelector('[data-flag="allow_memory_write"]');
    if (remember && $('memory-profile').value) remember.checked = true;
    $('steps').value = '12'; $('token-limit').value = '';
    changedSelection();
  }
  function timing() {
    let value = $('schedule-at').value;
    if (/^\d{4}-\d\d-\d\dT\d\d:\d\d$/.test(value)) value += ':00';
    if (!/^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d$/.test(value)) throw new Error(L('Wählen Sie Datum und Uhrzeit des ersten Starts in UTC.'));
    const date = new Date(value + 'Z');
    if (!Number.isFinite(date.getTime()) || date.toISOString().slice(0, 19) !== value) throw new Error(L('Wählen Sie ein gültiges Datum und eine gültige Uhrzeit in UTC.'));
    const count = Number($('schedule-count').value);
    return {at: date.toISOString(), count, interval_seconds: count > 1 ? Number($('schedule-interval').value) * 60 : 0,
      grace_seconds: Number($('schedule-grace').value)};
  }
  function timingChanged() {
    const scheduled = $('run-mode').value === 'schedule';
    $('timing-fields').hidden = !scheduled;
    $('schedule-interval').disabled = Number($('schedule-count').value) <= 1;
    $('composer-hint').textContent = scheduled ? L('Begrenzter Zeitplan · die Rechte gelten für jeden Lauf. Enter zum Planen, Umschalt + Enter für eine neue Zeile.') : L('Folgefragen werden eigene Aufträge. Enter zum Senden, Umschalt + Enter für eine neue Zeile.');
    if (scheduled) {
      try {
        const value = timing();
        $('schedule-preview').textContent = L('Erster Start: ') + value.at + L(' · Ihre Ortszeit: ') + new Date(value.at).toLocaleString() +
          '. ' + value.count + (value.count === 1 ? L(' Lauf.') : L(' Läufe, ') + value.interval_seconds / 60 + L(' Minuten Abstand. Zeitumstellungen verschieben diesen Abstand nicht.'));
      } catch (error) { $('schedule-preview').textContent = error.message; }
    }
    controls();
  }
  function resetTiming() {
    $('run-mode').value = 'now'; $('schedule-at').value = new Date(Date.now() + 300000).toISOString().slice(0, 19);
    $('schedule-count').value = '1'; $('schedule-interval').value = '60'; $('schedule-grace').value = '900';
    $('schedule-notify').value = 'changes'; timingChanged();
  }
  function checkbox(parent, text, data, value = '') {
    const label = node('label'), input = node('input'); input.type = 'checkbox'; input.value = value;
    Object.assign(input.dataset, data); label.append(input, node('span', text)); parent.append(label);
  }
  function configure(session) {
    $('permission-choices').replaceChildren(); $('source-choices').replaceChildren(); $('skill-choices').replaceChildren();
    $('command-choices').replaceChildren();
    for (const [key, text] of Object.entries(labels)) {
      if (session.permissions[key] || key === 'allow_search' && session.search_available ||
          key === 'allow_mcp' && (session.mcp_servers || []).length ||
          key === 'require_citations' && (session.search_available || session.web_sources.length)) {
        checkbox($('permission-choices'), text, {flag: key});
      }
    }
    for (const source of session.web_sources) checkbox($('source-choices'), source.name, {source: 'true'}, source.name);
    for (const skill of session.skills) checkbox($('skill-choices'), skill, {skill: 'true'}, skill);
    $('sources-group').hidden = !session.web_sources.length; $('skills-group').hidden = !session.skills.length;
    for (const command of session.commands || []) checkbox($('command-choices'), command, {command: 'true'}, command);
    $('commands-group').hidden = !(session.commands || []).length;
    // The web counterpart of the chat's /model: one model for this task, kept for the next ones.
    // Below the input, as in Claude: the short model name (gpt-6-sol), the provider in the tooltip.
    const name = model => model.includes('/') ? model.slice(model.indexOf('/') + 1) : model;
    const all = [session.default_model, ...(session.models || [])].filter(Boolean);
    const twice = new Set(all.map(name).filter((n, i, list) => list.indexOf(n) !== i));
    const short = model => twice.has(name(model)) && model.includes('/')  // the same name from two providers
      ? `${name(model)} (${model.startsWith('chatgpt/') ? 'ChatGPT' : 'API'})` : name(model);
    const option = (model, value) => Object.assign(new Option(short(model), value), {title: model});
    $('model-choice').replaceChildren(session.default_model ? option(session.default_model, '') : new Option(L('Standard'), ''));
    for (const model of session.models || []) if (model !== session.default_model) $('model-choice').append(option(model, model));
    try { const kept = localStorage.getItem('framex-agents-model'); if (kept && [...$('model-choice').options].some(o => o.value === kept)) $('model-choice').value = kept; } catch (_) {}
    $('model-group').hidden = !(session.models || []).length;
    $('memory-profile').replaceChildren(new Option(L('Keines'), ''));
    for (const name of session.memories) $('memory-profile').append(new Option(name, name));
    $('memory-group').hidden = !session.memories.length;
    $('workspace').textContent = session.workspace; $('settings-workspace').textContent = session.workspace;
    $('demo-notice').hidden = !session.authored_demo;
    resetSelections();
  }
  function controls() {
    const pending = Boolean(state.pending) || state.sending;
    $('request').disabled = pending;
    $('permission-fields').disabled = pending;
    $('send').disabled = pending || !state.session || Boolean(state.conversation && !state.tail);
    $('send').lastChild.textContent = state.sending ? L('Wird gesendet…') : $('run-mode').value === 'schedule' ?
      L('Planen ') + $('schedule-count').value + (Number($('schedule-count').value) === 1 ? L(' Lauf') : L(' Läufe')) : L('Auftrag senden');
    $('run-mode').disabled = pending || Boolean(state.conversation);
    $('timing-fields').disabled = pending || $('run-mode').value !== 'schedule';
    $('send').hidden = pending && !state.sending;
    $('retry').hidden = !pending || state.sending;
    for (const button of [$('activity-toggle'), $('chats-toggle'), $('new-conversation'), $('refresh-history'), $('older-conversations'), ...$('conversations').querySelectorAll('button')]) button.disabled = pending;
  }
  // Back to the startup screen (service not reachable): forget what this page showed; the journal keeps everything.
  function disconnect(message = '') {
    artifacts.hide();
    rules.hide(); memoryView.hide(); hideGeneral(); agentsView.hide(); activity.hide();
    clearTimeout(state.timer); state.epoch++; state.view++; state.historyVersion++;
    Object.assign(state, {session: null, conversation: null, lastChat: null, tail: null, pending: null, sending: false, refreshing: null});
    state.cache.clear(); state.history = []; state.renderKey = '';
    $('messages').replaceChildren(); $('conversations').replaceChildren(); $('request').value = '';
    resetSelections(); resetTiming(); $('permission-choices').replaceChildren(); $('source-choices').replaceChildren(); $('skill-choices').replaceChildren();
    $('command-choices').replaceChildren();
    $('memory-profile').replaceChildren(new Option(L('Keines'), '')); $('options').open = false;
    $('workspace').textContent = ''; $('settings-workspace').textContent = ''; $('conversation-title').textContent = L('Neues Gespräch');
    $('app').hidden = true; $('offline').hidden = false;
    $('offline-title').textContent = message ? L('Nicht erreichbar') : L('Wird verbunden…');
    $('offline-notice').textContent = message; $('offline-help').hidden = !message; $('reconnect').disabled = false;
  }
  function historyView() {
    $('conversations').replaceChildren();
    for (const item of state.history) {
      const button = node('button', undefined, 'conversation-link'); button.type = 'button';
      button.dataset.conversation = item.conversation;
      if (item.conversation === state.conversation) button.setAttribute('aria-current', 'page');
      button.append(node('span', item.title), node('small', L('Zuletzt: ') + human(item.execution_status)));
      button.addEventListener('click', () => openConversation(item.conversation));
      const remove = node('button', '×', 'conversation-remove'); remove.type = 'button';
      remove.title = L('Gespräch aus der Liste entfernen'); remove.setAttribute('aria-label', L('Gespräch entfernen: ') + item.title);
      remove.addEventListener('click', () => hideConversation(item));
      const row = node('div', undefined, 'conversation-row'); row.append(button, remove);
      $('conversations').append(row);
    }
    $('older-conversations').hidden = !state.nextHistory;
    if (!state.history.length) $('history-notice').textContent = L('Noch keine gespeicherten Gespräche.');
    else if (!$('history-notice').querySelector('button')) $('history-notice').textContent = '';
    controls();
  }
  // Remove from the list only: the journal (evidence, costs) stays. Undo instead of a confirmation dialog.
  async function hideConversation(item) {
    try {
      await api('/v1/conversations/' + item.conversation + '/hide', {});
      if (state.conversation === item.conversation) await openConversation(null);
      await history();
      const note = $('history-notice'); note.replaceChildren(node('span', L('Gespräch entfernt. ')));
      const undo = node('button', L('Rückgängig'), 'quiet'); undo.type = 'button';
      undo.addEventListener('click', async () => {
        await api('/v1/conversations/' + item.conversation + '/unhide', {}); note.replaceChildren(); await history();
      });
      note.append(undo);
      setTimeout(() => { if (note.contains(undo)) note.replaceChildren(); }, 8000);
    } catch (error) { $('history-notice').textContent = error.message; }
  }
  async function history(older = false) {
    const epoch = state.epoch, generation = older ? state.historyVersion : ++state.historyVersion;
    const cursor = older ? state.nextHistory : null;
    if (older && !cursor) return;
    try {
      const result = await api('/v1/ui/conversations' + (cursor ? '/before/' + cursor : ''));
      if (epoch !== state.epoch || generation !== state.historyVersion) return;
      const existing = older ? state.history : [];
      state.history = [...new Map([...existing, ...result.conversations].map(item => [item.conversation, item])).values()];
      state.nextHistory = result.next_before; historyView();
    } catch (error) { if (epoch === state.epoch && !(error instanceof Stale)) $('history-notice').textContent = L('Verlauf nicht verfügbar: ') + error.message; }
  }
  function sourceLink(url) {
    try {
      const parsed = new URL(url);
      if (!['https:', 'http:'].includes(parsed.protocol) || parsed.username || parsed.password) return node('span', url);
      const link = node('a', url); link.href = parsed.href; link.target = '_blank'; link.rel = 'noopener noreferrer'; return link;
    } catch { return node('span', url); }
  }
  const outcomeText = {
    completed: L('Der Agent hat den Auftrag erledigt.'),
    blocked: L('Der Agent konnte den Auftrag nicht erfüllen und hat das begründet (siehe Antwort).'),
    awaiting_user: L('Der Agent wartet auf eine Antwort von Ihnen.'),
    budget_exhausted: L('Die erlaubte Zahl an Schritten war aufgebraucht.'),
    token_budget_exhausted: L('Die Token-Grenze war erreicht.'),
    usage_unknown: L('Der Anbieter hat den Verbrauch nicht gemeldet; der Lauf wurde angehalten.'),
    repair_stalled: L('Der Agent kam bei einer Korrektur nicht weiter.'),
    execution_failed: L('Die Ausführung ist technisch fehlgeschlagen.')};
  const runText = {
    finished: L('Lauf beendet'), failed: L('Lauf fehlgeschlagen'), stopped: L('Lauf gestoppt'), rejected: L('Auftrag abgelehnt'),
    needs_resolution: L('Klärung nötig: ein Schritt mit unsicherer Wirkung'), running: L('läuft'), queued: L('wartet'), expired: L('abgelaufen')};
  function usageLine(u) {
    const line = node('p', undefined, 'usage-note'); window.FxIcons?.add(line, 'model');
    if (!u || !u.model_calls) { line.append(L('Noch kein Modellaufruf')); return line; }
    line.append((u.models || []).join(', ') + ' · ' + u.model_calls + (u.model_calls === 1 ? L(' Aufruf') : L(' Aufrufe')) + ' · '
      + (u.tokens || 0).toLocaleString(window.FxI18n.locale) + L(' Tokens · ') + (u.usd === null || u.usd === undefined ? L('Kosten unbekannt') : u.usd.toFixed(4) + ' USD'));
    return line;
  }
  // What FrameX did in the same run: admitted steps, the application rules' decisions and where the time went.
  function rulesLine(u) {
    const r = u?.rules; if (!r || !r.admitted) return null;
    const box = node('div', undefined, 'usage-note rules-note'), head = node('p'); window.FxIcons?.add(head, 'evidence');
    const t = r.seconds || {}, secs = v => (v ?? 0).toLocaleString(window.FxI18n.locale, {maximumFractionDigits: 1}) + ' s';
    head.append('FrameX: ' + r.admitted + (r.admitted === 1 ? L(' Schritt') : L(' Schritte')) + L(' zugelassen · ') + r.decisions.length
      + (r.decisions.length === 1 ? L(' Regelentscheid') : L(' Regelentscheide')) + L(' · Zeit: Modell ') + secs(t.model) + L(', Werkzeuge ')
      + secs(t.tools) + L(', FrameX-Steuerung ') + secs(t.framex) + L(' (gesamt ') + secs(t.total) + ')');
    box.append(head);
    for (const d of r.decisions) box.append(node('p', '→ ' + d.by + ': ' + d.decision + (d.mode === 'preview' ? L(' (Vorschau)') : '')
      + (d.problems.length ? ' – ' + d.problems.join(', ') : '')
      + (typeof d.usd === 'number' ? L(' · Modellaufruf im Befehl: ') + d.usd.toFixed(4) + ' USD' : ''), 'rules-decision'));
    return box;
  }
  function readable(result) {
    const box = node('div', undefined, 'run-summary'), s = result.summary || {};
    const facts = node('dl', undefined, 'run-facts');
    const fact = (term, value) => { if (value) facts.append(node('dt', term), node('dd', value)); };
    fact(L('Ergebnis'), outcomeText[result.workflow_status] || statusDe[result.workflow_status] || result.workflow_status);
    fact(L('Lauf'), runText[result.execution_status] || result.execution_status);
    const attempt = (result.attempts || []).at(-1);
    if (attempt?.started && attempt?.finished) fact(L('Dauer'), Math.round(attempt.finished - attempt.started) + ' s');
    if (s.model_calls) fact(L('Modell'), (s.models || []).join(', ') + ' · ' + s.model_calls + (s.model_calls === 1 ? L(' Aufruf') : L(' Aufrufe'))
      + ' · ' + (s.tokens || 0).toLocaleString(window.FxI18n.locale) + L(' Tokens · ') + (s.usd === null || s.usd === undefined ? L('Kosten unbekannt') : s.usd.toFixed(3) + ' USD'));
    if ((s.egress || []).length) fact(L('Daten gesendet an'), s.egress.map(e => e.host + ' (' + e.requests + '×)').join(', '));
    if ((result.web_searches || []).length) fact(L('Websuchen'), String(result.web_searches.length));
    if ((result.uncertain_calls || []).length) fact(L('Offen'), result.uncertain_calls.length + L(' Schritt(e) mit unsicherer Wirkung'));
    const control = result.control_evidence;
    if (control?.to) fact(L('Gesteuert von'), L('FrameX-Regeln: ') + (runText[control.from] || control.from) + ' → ' + (runText[control.to] || control.to) + L(' (Beweis im technischen Protokoll)'));
    if (result.error) fact(L('Fehler'), String(result.error));
    box.append(facts);
    if ((s.steps || []).length) {
      box.append(node('h4', L('Schritte')));
      const list = node('ol', undefined, 'run-steps');
      for (const step of s.steps) {
        const li = node('li', undefined, step.type === 'model' ? 'step-model' : 'step-tool');
        li.append(node('span', step.ok === false ? '✗' : step.ok ? '✓' : '·', 'step-mark'), ' ', node('strong', step.label));
        if (step.detail) li.append(' ', node('span', step.detail, 'step-detail'));
        if (step.result) li.append(' → ', node('span', step.result, 'step-result'));
        if (step.error) li.append(' → ', node('span', step.error, 'step-error'));
        if (typeof step.usd === 'number') li.append(node('span', step.usd.toFixed(4) + ' USD', 'step-cost'));
        list.append(li);
        if (step.inner) {  // a model call the command made itself (FrameX-first)
          const sub = node('li', undefined, 'step-model step-inner');
          sub.append(node('span', '↳', 'step-mark'), ' ', node('strong', step.inner.label), ' ', node('span', step.inner.detail, 'step-detail'));
          if (typeof step.inner.usd === 'number') sub.append(node('span', step.inner.usd.toFixed(4) + ' USD', 'step-cost'));
          list.append(sub);
        }
      }
      box.append(list);
    }
    if (!(result.citations || []).length) box.append(node('p', L('Keine Zitatnachweise für diesen Auftrag.'), 'hint'));
    return box;
  }
  async function evidence(message, content, button) {
    const epoch = state.epoch, view = state.view; button.disabled = true;
    content.replaceChildren(node('p', L('Aufgezeichnete Belege werden geladen…'), 'hint'));
    try {
      const result = await api('/v1/messages/' + message);
      if (!current(epoch, view) || !content.isConnected) return;
      content.replaceChildren();
      for (const item of result.citations || []) {
        const box = node('div', undefined, 'citation');
        box.append(node('strong', item.marker + ' · ' + (item.confirmed ? L('Zitat gefunden') : human(item.state) + L(' · nicht bestätigt'))));
        box.append(node('p', item.proposal.claim), node('blockquote', item.proposal.quote));
        if (item.result?.url) box.append(sourceLink(item.result.url));
        box.append(node('p', L('Erfasst: ') + (item.source_received || 'unavailable'), 'hint'));
        box.append(node('p', item.scope, 'hint')); content.append(box);
      }
      content.prepend(readable(result));
      // The technical record (JSON) only on request; the choice is kept in this browser.
      const toggle = node('label', undefined, 'json-toggle'), box = node('input'), pre = node('pre', JSON.stringify(result, null, 2), 'json-record');
      box.type = 'checkbox';
      try { box.checked = localStorage.getItem('framex-agents-json') === '1'; } catch (_) {}
      pre.hidden = !box.checked;
      box.addEventListener('change', () => { pre.hidden = !box.checked; try { localStorage.setItem('framex-agents-json', box.checked ? '1' : '0'); } catch (_) {} });
      toggle.append(box, L(' Technisches Protokoll (JSON) anzeigen'));
      content.append(toggle, pre);
    } catch (error) {
      if (current(epoch, view) && !(error instanceof Stale)) content.replaceChildren(node('p', L('Belege nicht verfügbar: ') + error.message, 'notice'));
    } finally { if (current(epoch, view) && button.isConnected) button.disabled = false; }
  }
  async function stop(message, button) {
    const epoch = state.epoch, view = state.view; button.disabled = true;
    try { await api('/v1/messages/' + message + '/stop', {}); if (current(epoch, view)) await refresh(); }
    catch (error) { if (current(epoch, view) && !(error instanceof Stale)) notice(L('Stopp nicht bestätigt. Prüfen Sie den Auftragsstand und stoppen Sie bei Bedarf erneut. ') + error.message); }
    finally { if (current(epoch, view) && button.isConnected) button.disabled = false; }
  }
  function render(ids, total, older = false) {
    const records = ids.map(id => state.cache.get(id)).filter(Boolean);
    const key = JSON.stringify(records);
    $('earlier-messages').hidden = ids.length >= total;
    $('earlier-messages').textContent = L('Frühere Nachrichten laden · ') + Math.max(0, total - ids.length) + L(' nicht angezeigt');
    $('empty').hidden = records.length > 0;
    if (key === state.renderKey) return;
    const feed = $('transcript'), oldHeight = feed.scrollHeight, top = feed.scrollTop;
    const follow = oldHeight - top - feed.clientHeight < 90 || !state.renderKey;
    const oldCards = new Map([...$('messages').children].map(el => [el.dataset.message, el]));
    for (const record of records) {
      let card = oldCards.get(record.message);
      const fingerprint = JSON.stringify(record);
      if (card?.dataset.fingerprint === fingerprint) { $('messages').append(card); continue; }
      const opened = Boolean(card?.querySelector('.evidence')?.open);
      const metaOpened = Boolean(card?.querySelector('.run-meta')?.open);
      const filesOpened = Boolean(card?.querySelector('.files')?.open);
      if (card) card.remove();
      card = node('article', undefined, 'message'); card.dataset.message = record.message; card.dataset.fingerprint = fingerprint;
      card.append(node('p', record.request, 'user-text'), node('span', 'FrameX-Agents', 'speaker')); // the user's text is already set apart by its background
      if (record.answer) card.append(markdown(record.answer));
      else if (terminal.has(record.execution_status)) card.append(node('p', L('Keine Antwort aufgezeichnet.'), 'hint'));
      else {
        const working = node('p', undefined, 'working'); working.dataset.since = String(record.created || Date.now() / 1000);
        working.append(node('span', undefined, 'working-dots'), node('span', record.execution_status === 'running' ? L('Arbeitet') : L('Wartet'), 'working-label'),
          node('span', '', 'working-time'));
        working.setAttribute('role', 'status'); card.append(working);
      }
      const statuses = node('div', undefined, 'statuses');
      const problem = ['failed', 'rejected', 'needs_resolution'].includes(record.execution_status);
      statuses.append(node('span', L('Ausführung: ') + human(record.execution_status), 'badge' + (problem ? ' problem' : '')));
      if (record.workflow_status) statuses.append(node('span', L('Auftrag: ') + human(record.workflow_status), 'badge ' +
        (record.execution_status === 'finished' && record.workflow_status === 'completed' ? 'success' : 'attention')));
      // Every run folds status, permissions, files and evidence into one line; a running task
      // keeps only the stop button in view, and notices always stay visible.
      if (!terminal.has(record.execution_status) && record.execution_status !== 'needs_resolution') {
        const button = node('button', record.stop_requested ? L('Stopp angefordert') : L('Auftrag stoppen'), 'danger'); button.type = 'button'; window.FxIcons?.add(button, 'stop');
        button.disabled = record.stop_requested; button.addEventListener('click', () => stop(record.message, button));
        card.append(node('div', undefined, 'run-controls')); card.lastChild.append(button);
      }
      const meta = node('details', undefined, 'run-meta'), metaSummary = node('summary');
      const good = record.execution_status === 'finished' && record.workflow_status === 'completed';
      metaSummary.append(node('span', good ? '✓' : problem ? '✗' : '•', 'meta-mark' + (good ? ' ok' : problem ? ' bad' : '')),
        ' ' + human(record.workflow_status || record.execution_status) + L(' · Details'));
      meta.append(metaSummary); meta.open = metaOpened;
      const place = meta;
      place.append(statuses, usageLine(record.usage), ...[rulesLine(record.usage)].filter(Boolean), node('p', describe(record.options), 'selection-note'));
      card.append(meta);
      if (record.execution_status === 'needs_resolution') card.append(node('p', L('Eine Aktion hat ein unsicheres Ergebnis. Vor weiterer Arbeit in diesem Arbeitsordner muss der Betrieb sie prüfen.'), 'notice message-notice'));
      if (record.error) card.append(node('p', record.error, 'notice message-notice'));
      if (record.waiting_reasons.length) card.append(node('p', record.waiting_reasons.join(' '), 'hint message-notice'));
      const files = artifacts.section(record.message); files.open = filesOpened; place.append(files);
      const details = node('details', undefined, 'evidence'), summary = node('summary', L('Belege & Ausführungsdetails')); window.FxIcons?.add(summary, 'evidence');
      const content = node('div', undefined, 'evidence-content'), button = node('button', L('Belege laden')); button.type = 'button';
      button.addEventListener('click', () => evidence(record.message, content, button));
      details.addEventListener('toggle', () => { if (details.open && !content.childElementCount && !button.disabled) evidence(record.message, content, button); });
      details.append(summary, button, content); details.open = opened; place.append(details); $('messages').append(card);
    }
    for (const [id, card] of oldCards) if (!ids.includes(id)) card.remove();
    state.renderKey = key;
    if (older) feed.scrollTop = top + feed.scrollHeight - oldHeight;
    else if (follow) feed.scrollTop = feed.scrollHeight;
  }
  async function refresh(older = false) {
    const epoch = state.epoch, view = state.view, conversation = state.conversation;
    if (!conversation || state.refreshing === view) return;
    state.refreshing = view;
    try {
      const summary = await api('/v1/conversations/' + conversation);
      if (!current(epoch, view)) return;
      const selected = summary.messages.slice(-state.shown);
      const needed = selected.filter(item => {
        const old = state.cache.get(item.id);
        return !old || !terminal.has(item.state) || item.state !== old.execution_status || Boolean(item.stop_requested) !== old.stop_requested;
      });
      for (let offset = 0; offset < needed.length; offset += 3) {
        if (!current(epoch, view)) return;
        const batch = await Promise.all(needed.slice(offset, offset + 3).map(item => api('/v1/ui/messages/' + item.id)));
        if (!current(epoch, view)) return;
        for (const item of batch) state.cache.set(item.message, item);
      }
      state.tail = summary.tail; $('connection').textContent = L('Verbunden');
      const entry = state.history.find(item => item.conversation === conversation);
      const latest = summary.messages.at(-1);
      if (entry && latest && entry.execution_status !== latest.state) {
        entry.execution_status = latest.state;
        const label = [...$('conversations').children].find(el => el.dataset.conversation === conversation)?.querySelector('small');
        if (label) label.textContent = L('Zuletzt: ') + human(latest.state);
      }
      if ($('notice').dataset.kind === 'transport') notice();
      render(selected.map(item => item.id), summary.messages.length, older); controls();
    } catch (error) {
      if (current(epoch, view) && !(error instanceof Stale)) {
        $('connection').textContent = L('Verbindung unterbrochen');
        if (!state.pending) notice(L('Angezeigt wird der zuletzt empfangene Stand. ') + error.message, 'transport');
      }
    } finally { if (current(epoch, view)) state.refreshing = null; }
  }
  setInterval(() => {
    for (const item of document.querySelectorAll('.working[data-since]')) {
      const seconds = Math.max(0, Math.floor(Date.now() / 1000 - Number(item.dataset.since)));
      item.querySelector('.working-time').textContent = ' · ' + seconds + ' s';
    }
  }, 500);
  function schedulePoll() {
    clearTimeout(state.timer);
    if (!state.session) return;
    const epoch = state.epoch, view = state.view;
    state.timer = setTimeout(async () => {
      await refresh();
      if (current(epoch, view)) schedulePoll();
    }, [...state.cache.values()].some(record => !terminal.has(record.execution_status)) ? 500 : 1800);
  }
  async function openConversation(id) {
    if (state.pending || state.sending || !state.session) return;
    artifacts.hide();
    rules.hide(); memoryView.hide(); hideGeneral(); agentsView.hide(); activity.hide(); $('conversation-panel').hidden = false;
    clearTimeout(state.timer); state.view++; state.conversation = id; state.lastChat = id; state.tail = null;
    const epoch = state.epoch, view = state.view;
    state.cache.clear(); state.shown = 8; state.renderKey = ''; state.refreshing = null;
    $('messages').replaceChildren(); $('empty').hidden = Boolean(id); $('earlier-messages').hidden = true;
    $('request').value = ''; resetSelections(); resetTiming(); notice(); $('options').open = false;
    $('conversation-title').textContent = state.history.find(item => item.conversation === id)?.title || (id ? L('Gespräch') : L('Neues Gespräch'));
    $('sidebar').classList.remove('open'); $('history-toggle').setAttribute('aria-expanded', 'false'); historyView();
    await refresh(); if (current(epoch, view)) { schedulePoll(); $('request').focus(); }
  }
  async function newScheduled() {
    if (state.pending || state.sending || !state.session) return;
    const epoch = state.epoch;
    await openConversation(null);
    if (epoch === state.epoch && state.session) { $('run-mode').value = 'schedule'; timingChanged(); }
  }
  function hideGeneral() { $('general-panel').hidden = true; $('general-toggle').removeAttribute('aria-current'); }
  // Settings opens on the tab used last (General at first); rules and memory keep their own views.
  function openSettings(tab = state.settingsTab || 'general', name = null) {
    if (state.pending || state.sending || !state.session) return;
    artifacts.hide(); activity.hide(); agentsView.hide(); clearTimeout(state.timer); state.view++;
    $('sidebar').classList.remove('open'); $('history-toggle').setAttribute('aria-expanded', 'false');
    $('conversation-panel').hidden = true; state.settingsTab = tab;
    if (tab !== 'rules') rules.hide();
    if (tab !== 'memory') memoryView.hide();
    $('general-panel').hidden = tab !== 'general';
    if (tab === 'general') $('general-toggle').setAttribute('aria-current', 'page'); else $('general-toggle').removeAttribute('aria-current');
    if (tab === 'rules') rules.show(name); else if (tab === 'memory') memoryView.show();
  }
  async function openActivity(identifier = null) {
    if (state.pending || state.sending || !state.session) return;
    artifacts.hide();
    clearTimeout(state.timer); state.view++; state.conversation = null; state.tail = null; state.refreshing = null;
    $('request').value = ''; resetSelections(); resetTiming(); historyView();
    rules.hide(); memoryView.hide(); hideGeneral(); agentsView.hide(); await activity.show('schedules', identifier);
  }
  async function transmit() {
    if (!state.pending || state.sending) return;
    const epoch = state.epoch, pending = state.pending;
    let view = state.view;
    state.sending = true; notice(); controls();
    try {
      const accepted = await api(pending.route, pending.payload);
      if (!current(epoch, view) || state.pending !== pending) return;
      artifacts.hide(); view = ++state.view; state.refreshing = null; clearTimeout(state.timer);
      if (pending.route === '/v1/schedules') {
        state.pending = null; state.sending = false; controls();
        await openActivity(accepted.schedule);
        return;
      }
      state.conversation = state.lastChat = accepted.conversation; state.tail = accepted.message; state.shown = Math.min(64, state.shown + 1);
      state.pending = null; $('request').value = ''; resetSelections(); $('options').open = false;
      $('conversation-title').textContent = state.history.find(item => item.conversation === accepted.conversation)?.title || pending.payload.request.slice(0, 120);
      await history(); await refresh(); schedulePoll();
    } catch (error) {
      if (!current(epoch, view) || error instanceof Stale) return;
      if (error.status && error.status < 500) {
        state.pending = null; notice(L('Auftrag nicht angenommen: ') + error.message); await refresh();
      } else notice(L('Keine Bestätigung erhalten. Der Auftrag ist vielleicht schon angenommen. Senden Sie denselben Auftrag erneut, um sein Ergebnis zu erhalten.'));
    } finally {
      if (current(epoch, view)) { state.sending = false; controls(); if (!state.pending) $('request').focus(); }
    }
  }
  // Startup: the page connects to its own local service at once. There is no sign-in.
  async function connect() {
    disconnect(''); const epoch = state.epoch;
    $('reconnect').disabled = true;
    try {
      const session = await api('/v1/ui/session');
      if (epoch !== state.epoch) return;
      state.session = session; configure(session);
      $('offline').hidden = true; $('app').hidden = false; $('connection').textContent = L('Verbunden');
      await history();
      if (epoch === state.epoch) await openConversation(null);
    } catch (error) {
      if (epoch === state.epoch && !(error instanceof Stale))
        disconnect(L('Der lokale FrameX-Agents-Dienst antwortet nicht: ') + (error.name === 'AbortError' ? L('Zeitüberschreitung') : error.message));
    }
  }
  $('reconnect').addEventListener('click', () => connect());
  $('composer').addEventListener('submit', event => {
    event.preventDefault();
    if (state.pending || state.sending || !state.session || state.conversation && !state.tail) return;
    const request = $('request').value;
    if (!request.trim() || new TextEncoder().encode(request).length > 16000) { notice(L('Der Auftrag darf nicht leer sein und höchstens 16’000 UTF-8-Bytes haben.')); return; }
    const payload = {idempotency_key: crypto.randomUUID(), request, options: selection()};
    const scheduled = $('run-mode').value === 'schedule';
    if (scheduled) {
      try { payload.timing = timing(); payload.notify = $('schedule-notify').value; }
      catch (error) { notice(error.message); return; }
    } else if (state.conversation) Object.assign(payload, {conversation: state.conversation, after: state.tail});
    state.pending = {route: scheduled ? '/v1/schedules' : '/v1/messages', payload};
    transmit();
  });
  // Enter sends, Shift+Enter starts a new line; Ctrl/⌘+Enter also sends. Not while an input method is composing.
  $('request').addEventListener('keydown', event => {
    if (event.key !== 'Enter' || event.shiftKey || event.isComposing || event.keyCode === 229) return;
    event.preventDefault(); $('composer').requestSubmit();
  });
  $('permission-fields').addEventListener('change', changedSelection);
  $('retry').addEventListener('click', transmit);
  $('new-conversation').addEventListener('click', () => openConversation(null));
  // The rail's Conversations item returns to the conversation that was open last.
  $('chats-toggle').addEventListener('click', () => openConversation(state.lastChat ?? null));
  const markChats = () => { if ($('conversation-panel').hidden) $('chats-toggle').removeAttribute('aria-current'); else $('chats-toggle').setAttribute('aria-current', 'page'); };
  new MutationObserver(markChats).observe($('conversation-panel'), {attributes: true, attributeFilter: ['hidden']}); markChats();
  $('activity-toggle').addEventListener('click', () => openActivity());
  $('settings-toggle').addEventListener('click', () => openSettings());
  $('general-toggle').addEventListener('click', () => openSettings('general'));
  $('rules-toggle').addEventListener('click', () => openSettings('rules'));
  $('memory-toggle').addEventListener('click', () => openSettings('memory'));
  const markSettings = () => {
    const open = ['general-panel', 'rules-panel', 'memory-panel'].some(id => !$(id).hidden);
    if (open) $('settings-toggle').setAttribute('aria-current', 'page'); else $('settings-toggle').removeAttribute('aria-current');
  };
  for (const id of ['general-panel', 'rules-panel', 'memory-panel']) new MutationObserver(markSettings).observe($(id), {attributes: true, attributeFilter: ['hidden']});
  $('agents-toggle').addEventListener('click', () => {
    if (state.pending || state.sending || !state.session) return;
    artifacts.hide(); activity.hide(); rules.hide(); memoryView.hide(); hideGeneral(); clearTimeout(state.timer); state.view++;
    $('sidebar').classList.remove('open'); $('history-toggle').setAttribute('aria-expanded', 'false');
    $('conversation-panel').hidden = true; agentsView.show();
  });
  $('run-mode').addEventListener('change', timingChanged);
  $('timing-fields').addEventListener('input', timingChanged);
  $('refresh-history').addEventListener('click', () => history());
  $('older-conversations').addEventListener('click', () => history(true));
  $('earlier-messages').addEventListener('click', async () => { state.shown = Math.min(64, state.shown + 8); await refresh(true); });
  $('history-toggle').addEventListener('click', () => {
    const open = $('sidebar').classList.toggle('open'); $('history-toggle').setAttribute('aria-expanded', String(open));
    if (open) $('sidebar').scrollTop = 0;  // a drawer from the left edge on narrow screens
  });
  document.addEventListener('click', event => {
    if ($('sidebar').classList.contains('open') && !$('sidebar').contains(event.target) && !$('history-toggle').contains(event.target)) {
      $('sidebar').classList.remove('open'); $('history-toggle').setAttribute('aria-expanded', 'false');
    }
  });
  window.addEventListener('fx-lang', () => {
    if (!state.session) return;
    changedSelection(); timingChanged(); historyView();
    if (state.settingsTab === 'rules' && !$('rules-panel').hidden) rules.show();
    if (state.settingsTab === 'memory' && !$('memory-panel').hidden) memoryView.show();
  });
  window.addEventListener('pageshow', event => { if (event.persisted) connect(); });  // back from the browser cache: reload from the journal
  connect();  // after every handler is in place
})();
