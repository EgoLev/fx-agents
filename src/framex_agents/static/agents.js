/* Agent specifications: what each agent does, what it may use, what it has cost so far,
   and a Run control. A run is an ordinary request; FrameX admits and governs it. */
'use strict';
window.PraxisAgents = ({api, node, human, openConversation, openRules, session}) => {
  const $ = id => document.getElementById(id);
  const state = {active: false, busy: false};
  const say = (text, kind = '') => { $('agents-notice').textContent = text; $('agents-notice').hidden = !text; $('agents-notice').dataset.kind = kind; };
  // Swiss German formats: 1.36 USD (4 decimals below one cent), 573’648, 18.11.2026, 16:17.
  const usd = value => value === null || value === undefined ? 'unbekannt'
    : value.toLocaleString(window.FxI18n.locale, {minimumFractionDigits: value < 0.01 && value > 0 ? 4 : 2, maximumFractionDigits: value < 0.01 && value > 0 ? 4 : 2}) + ' USD';
  const count = value => Number(value).toLocaleString(window.FxI18n.locale);
  const when = seconds => new Date(seconds * 1000).toLocaleString(window.FxI18n.locale, {day: '2-digit', month: '2-digit', year: 'numeric', hour: '2-digit', minute: '2-digit'});
  function button(text, action, className) {
    const el = node('button', text, className); el.type = 'button'; el.addEventListener('click', action); return el;
  }
  function chips(spec) {
    // Grouped by kind, so the label says what a chip is and the chips stay short.
    const o = spec.options || {}, groups = node('dl', undefined, 'agent-groups');
    const group = (title, items) => {
      if (!items.length) return;
      const values = node('dd'); values.append(...items); groups.append(node('dt', title), values);
    };
    const chip = (text, kind = '') => node('span', text, 'badge ' + kind);
    group(L('Rechte'), [['allow_write', L('Dateien anlegen')], ['allow_edit', L('Dateien ändern')], ['allow_search', L('Websuche')], ['allow_mcp', L('MCP lesen')]]
      .filter(([key]) => o[key]).map(([, text]) => chip(text)).concat([chip((o.steps || 12) + L(' Schritte · ') + (o.timeout || 180) + ' s')]));
    group(L('Werkzeuge'), (o.allow_commands || []).map(name => {
      const tool = chip(name); if (spec.tools?.[name]) tool.title = spec.tools[name]; return tool;
    }));
    group(L('Skill'), (o.skill_names || []).map(name => chip(name)));
    group(L('Regeln'), (spec.rules || []).map(name => {
      // A rule file of the operator folder opens in the Rules panel; library files stay plain labels.
      const stem = /^[a-z0-9-]+\/([a-z0-9-]+)\.fx$/.exec(name)?.[1];
      if (!stem) return chip(name, 'success');
      const link = button(name + ' ↗', () => openRules(stem), 'badge success rule-link');
      link.title = L('Regeldatei ') + stem + L(' öffnen und ändern'); return link;
    }));
    return groups;
  }
  // The card order is saved on the service (FRAMEX_AGENTS_HOME/agents/_order.json), so it
  // survives reloads, other browsers and cleared browser data; the server returns specs in it.
  function saveOrder() {
    const cards = [...$('agents-content').querySelectorAll('.agent-card[data-agent]')];
    const names = cards.map(card => card.dataset.agent);
    const collapsed = cards.filter(card => card.classList.contains('collapsed')).map(card => card.dataset.agent);
    // One save at a time, in click order, so the last click is the stored order.
    saving = saving.then(() => api('/v1/agents/order', {order: names, collapsed}))
      .catch(error => say(L('Reihenfolge nicht gespeichert: ') + error.message, 'error'));
  }
  let saving = Promise.resolve();
  const ordered = agents => agents;
  function move(box, step, which) {
    const cards = [...$('agents-content').querySelectorAll('.agent-card[data-agent]')], i = cards.indexOf(box), j = i + step;
    if (j < 0 || j >= cards.length) return;
    animateReorder(() => { if (step < 0) cards[j].before(box); else cards[j].after(box); });
    refreshOrderButtons(); saveOrder();
    const again = box.querySelector('.agent-move.' + which);  // keep the focus on the clicked arrow, or its partner at an end
    (again && !again.disabled ? again : box.querySelector('.agent-move:not(:disabled)'))?.focus();
  }
  function animateReorder(change, skip = null) {
    // FLIP: measure, change the DOM, then let each card glide from where it was (the dragged card follows the pointer).
    const cards = [...$('agents-content').querySelectorAll('.agent-card[data-agent]')].filter(card => card !== skip);
    const before = new Map(cards.map(card => [card, card.getBoundingClientRect().top]));
    change();
    if (matchMedia('(prefers-reduced-motion: reduce)').matches) return;
    for (const card of cards) {
      const delta = before.get(card) - card.getBoundingClientRect().top;
      if (!delta) continue;
      card.animate([{transform: `translateY(${delta}px)`}, {transform: 'translateY(0)'}],
        {duration: 260, easing: 'cubic-bezier(0.2, 0.8, 0.2, 1)'});
    }
  }
  // Up and down buttons: one step per click,
  // saved on the service at once; the first card has no "up", the last no "down".
  function orderButtons(box, spec) {
    const group = node('span', undefined, 'agent-order'), name = spec.title || spec.name;
    const up = button('▲', () => move(box, -1, 'up'), 'agent-move up'), down = button('▼', () => move(box, 1, 'down'), 'agent-move down');
    up.setAttribute('aria-label', L('Nach oben: ') + name); up.title = L('Nach oben');
    down.setAttribute('aria-label', L('Nach unten: ') + name); down.title = L('Nach unten');
    group.append(up, down);
    return group;
  }
  function refreshOrderButtons() {
    const cards = [...$('agents-content').querySelectorAll('.agent-card[data-agent]')];
    cards.forEach((card, i) => {
      const up = card.querySelector('.agent-move.up'), down = card.querySelector('.agent-move.down');
      if (up) up.disabled = i === 0;
      if (down) down.disabled = i === cards.length - 1;
    });
  }
  const live = run => ['queued', 'running'].includes(run.execution_status);
  const running = spec => (spec.stats.recent || []).filter(live);
  function details(spec) {
    // The specification in words; the raw file only on request.
    const o = spec.options || {}, box = node('div', undefined, 'agent-details');
    box.append(node('h3', L('Auftrag an den Agenten')), node('p', '«' + spec.request + '»', 'agent-request'));
    if ((o.allow_commands || []).length) {
      box.append(node('h3', L('Werkzeuge')));
      const list = node('ul', undefined, 'agent-tools');
      for (const name of o.allow_commands) { const li = node('li'); li.append(node('code', name), node('span', ' – ' + (spec.tools?.[name] || L('ohne Beschreibung')))); list.append(li); }
      box.append(list);
    }
    const rights = [o.allow_write && L('Dateien anlegen'), o.allow_edit && L('Dateien ändern'), o.allow_search && L('Websuche')].filter(Boolean);
    box.append(node('h3', L('Rechte und Grenzen')), node('p', (rights.length ? rights.join(', ') : L('nur Lesen')) + L(' · höchstens ') +
      (o.steps || 12) + L(' Schritte · höchstens ') + (o.timeout || 180) + L(' s pro Lauf')));
    if ((o.skill_names || []).length) box.append(node('h3', L('Skill')), node('p', o.skill_names.join(', ')));
    const raw = node('pre', JSON.stringify(spec, ['format', 'name', 'title', 'request', 'options', 'allow_write', 'allow_edit', 'allow_search',
      'allow_commands', 'skill_names', 'steps', 'timeout', 'model', 'rules', 'schedule_hint'], 2), 'agent-spec'); raw.hidden = true;
    const toggle = button(L('Als JSON anzeigen'), () => { raw.hidden = !raw.hidden; toggle.textContent = raw.hidden ? L('Als JSON anzeigen') : L('JSON ausblenden'); }, 'quiet agent-more');
    box.append(toggle, raw);
    return box;
  }
  function comparison(m) {
    // The measured cost comparison belongs to the agent it measured.
    const wrap = node('details', undefined, 'agent-comparison'); wrap.append(node('summary', m.title || L('Kostenvergleich')));
    wrap.append(measurements(m)); return wrap;
  }
  // Rename and delete. Delete moves the specification file to
  // agents/_deleted/; its runs and conversations stay. Both confirm inline, never with a browser dialog.
  function manage(spec, title) {
    const row = node('div', undefined, 'agent-manage');
    const rename = button(L('Agent umbenennen'), () => {
      const input = node('input'); input.type = 'text'; input.maxLength = 120; input.value = spec.title || spec.name;
      input.setAttribute('aria-label', L('Neuer Name für ') + (spec.title || spec.name));
      const save = button(L('Speichern'), async () => {
        try {
          const result = await api('/v1/agents/' + encodeURIComponent(spec.name) + '/title', {title: input.value});
          spec.title = result.title; title.firstChild.textContent = result.title; row.replaceChildren(rename, remove);
          say(L('Name gespeichert.'), 'success');
        } catch (error) { say(L('Name nicht gespeichert: ') + error.message, 'error'); }
      }, 'primary');
      const cancel = button(L('Abbrechen'), () => row.replaceChildren(rename, remove), 'quiet');
      input.addEventListener('keydown', event => { if (event.key === 'Enter') save.click(); if (event.key === 'Escape') cancel.click(); });
      row.replaceChildren(input, save, cancel); input.focus(); input.select();
    }, 'agent-manage-button');
    const remove = button(L('Agent löschen'), () => {
      const ask = node('span', L('Agent «') + (spec.title || spec.name) + L('» wirklich löschen? Bisherige Läufe bleiben erhalten.'), 'hint');
      const yes = button(L('Ja, löschen'), async () => {
        try {
          await api('/v1/agents/' + encodeURIComponent(spec.name) + '/delete', {});
          await show();
          say(L('Agent «') + (spec.title || spec.name) + L('» gelöscht. Die Datei liegt in agents/_deleted/ und lässt sich vom Betrieb zurückholen.'), 'success');
        } catch (error) { say(L('Nicht gelöscht: ') + error.message, 'error'); }
      }, 'danger');
      const no = button(L('Abbrechen'), () => row.replaceChildren(rename, remove), 'quiet');
      row.replaceChildren(ask, yes, no); no.focus();
    }, 'agent-manage-button danger');
    window.FxIcons?.add(rename, 'pencil'); window.FxIcons?.add(remove, 'trash');
    row.append(rename, remove);
    return row;
  }
  function card(spec) {
    const s = spec.stats, box = node('article', undefined, 'agent-card'); box.dataset.agent = spec.name;
    const head = node('div', undefined, 'agent-head'), title = node('h2', spec.title || spec.name);
    if (running(spec).length) title.append(node('span', L('läuft'), 'badge attention agent-live'));
    head.append(title, orderButtons(box, spec));
    box.append(head, node('p', spec.description || '', 'agent-description'), chips(spec));
    if (spec.notes) box.append(node('p', spec.notes, 'hint'));
    if (spec.schedule_hint) box.append(node('p', L('Vorgeschlagener Zeitplan: ') + spec.schedule_hint, 'hint'));
    const figures = node('div', undefined, 'agent-figures');
    const none = s.usd_mean === null && !s.cost_unknown_runs;
    for (const [label, value] of [[L('Kosten pro Lauf (alle Modelle)'), none ? '–' : usd(s.usd_mean)],
      [L('Dauer pro Lauf'), s.seconds_mean === null ? '–' : count(Math.round(s.seconds_mean)) + ' s'],
      [L('Tokens pro Lauf'), s.tokens_mean === null ? '–' : count(s.tokens_mean)]]) {
      const cell = node('div'); cell.append(node('span', label, 'hint'), node('strong', value)); figures.append(cell);
    }
    box.append(figures, node('p', s.runs + (s.runs === 1 ? L(' Lauf') : L(' Läufe')) + L(' · zusammen ') + usd(s.usd_total), 'hint agent-total'));
    const models = Object.entries(s.by_model || {}).sort((a, b) => a[1].usd_mean - b[1].usd_mean);
    if (models.length > 1) box.append(node('p', L('Pro Modell: ') + models.map(([m, e]) => m.split('/').pop() + ' ' + usd(e.usd_mean) +
      ' · ' + count(Math.round(e.seconds_mean)) + ' s (' + e.runs + (e.runs === 1 ? L(' Lauf') : L(' Läufe')) + ')').join('  ·  '), 'hint agent-total'));
    if (s.cost_unknown_runs) box.append(node('p', s.cost_unknown_runs + L(' Lauf/Läufe mit unbekannten Kosten werden nicht als null gezählt.'), 'hint'));
    if (s.recent.length) {
      const list = node('ul', undefined, 'agent-runs');
      for (const [index, run] of s.recent.entries()) {
        const item = node('li'); item.hidden = index >= 3;
        item.append(node('span', when(run.created), 'hint'),
          node('span', human(run.workflow_status || run.execution_status), 'badge ' + (run.workflow_status === 'completed' ? 'success' : 'attention')),
          node('span', [usd(run.usd), run.seconds === undefined || run.seconds === null ? '' : run.seconds + ' s', run.model || ''].filter(Boolean).join(' · '), 'hint'));
        list.append(item);
      }
      box.append(list);
      if (s.recent.length > 3) {
        const more = button(L('Letzte ') + s.recent.length + L(' Läufe anzeigen'), () => {
          const open = more.getAttribute('aria-expanded') !== 'true';
          [...list.children].forEach((item, index) => { item.hidden = !open && index >= 3; });
          more.textContent = open ? L('Weniger anzeigen') : L('Letzte ') + s.recent.length + L(' Läufe anzeigen');
          more.setAttribute('aria-expanded', String(open));
        }, 'quiet agent-more');
        more.setAttribute('aria-expanded', 'false'); box.append(more);
      }
    }
    const spec_view = details(spec); spec_view.hidden = true;
    const actions = node('div', undefined, 'rules-actions');
    const toggle = button(L('Spezifikation'), () => {
      spec_view.hidden = !spec_view.hidden;
      toggle.lastChild.textContent = spec_view.hidden ? L('Spezifikation') : L('Spezifikation ausblenden');
      toggle.setAttribute('aria-expanded', String(!spec_view.hidden));
    }, 'quiet');
    toggle.setAttribute('aria-expanded', 'false');
    const current = session().default_model || L('Standard');
    const choice = node('select', undefined, 'agent-model'); choice.setAttribute('aria-label', L('Modell für diesen Lauf'));
    choice.append(new Option(current + L(' (Standard)'), ''));
    const priced = model => { const e = (s.by_model || {})[model]; return e ? '  ·  ' + usd(e.usd_mean) + L(' pro Lauf (') + e.runs + ')' : ''; };
    choice.options[0].textContent = current + L(' (Standard)') + priced(current);
    for (const model of session().models || []) if (model !== current) choice.append(new Option(model + priced(model), model));
    // The last choice per agent is kept until changed (in this browser).
    const keep = 'framex-agents-model:' + spec.name;
    try { const kept = localStorage.getItem(keep); if (kept !== null && [...choice.options].some(o => o.value === kept)) choice.value = kept; } catch (_) {}
    choice.addEventListener('change', () => { try { localStorage.setItem(keep, choice.value); } catch (_) {} });
    const label = node('label', undefined, 'agent-model-label'); label.append(node('span', L('Modell'), 'hint'), choice);
    const runNow = button(L('Jetzt ausführen'), () => run(spec, choice.value), 'primary'); window.FxIcons?.add(runNow, 'play'); window.FxIcons?.add(toggle, 'code');
    actions.append(label, runNow, toggle);
    box.append(actions, spec_view);
    if (state.measurements && state.measurements.agent === spec.name) box.append(comparison(state.measurements));
    box.append(manage(spec, title));
    // Collapsible: the head and the run controls stay; everything else folds into the body.
    const body = node('div', undefined, 'agent-body');
    for (const child of [...box.children]) if (child !== head && child !== actions) body.append(child);
    // Cost per run for the model selected next to it, not the mean over all models.
    const summary = node('p', undefined, 'hint agent-summary');
    const describeModel = () => {
      const model = choice.value || current, e = (s.by_model || {})[model], name = model.split('/').pop();
      const runs = n => n + (n === 1 ? L(' Lauf') : L(' Läufe'));
      summary.textContent = e ? runs(e.runs) + L(' mit ') + name + ' · ' + (e.usd_mean === null ? L('Kosten unbekannt') : usd(e.usd_mean) + L(' pro Lauf'))
        : L('Noch keine Läufe mit ') + name + (s.runs ? L(' (insgesamt ') + runs(s.runs) + ')' : '');
    };
    describeModel(); choice.addEventListener('change', describeModel);
    box.append(body, summary, actions);
    const fold = button('▾', () => setCollapsed(box, !box.classList.contains('collapsed'), true), 'agent-fold');
    head.prepend(fold);
    toggle.addEventListener('click', () => { if (box.classList.contains('collapsed')) setCollapsed(box, false, true); });
    setCollapsed(box, Boolean(spec.collapsed), false);
    return box;
  }
  function setCollapsed(box, collapsed, save) {
    box.classList.toggle('collapsed', collapsed);
    const fold = box.querySelector('.agent-fold');
    fold.setAttribute('aria-expanded', String(!collapsed));
    fold.setAttribute('aria-label', (collapsed ? L('Aufklappen: ') : L('Zuklappen: ')) + box.querySelector('h2').firstChild.textContent);
    if (save) saveOrder();
  }
  function measurements(m) {
    const box = node('div', undefined, 'agent-measurements');
    const table = node('table', undefined, 'agent-table'), head = node('tr');
    for (const h of [L('Variante'), L('Modell'), L('Modellaufrufe'), L('Kosten'), L('Dauer'), L('Vollständig')]) head.append(node('th', h));
    table.append(head);
    for (const row of m.rows || []) {
      const tr = node('tr');
      for (const v of [row.variant, row.model, String(row.model_calls), usd(row.usd), row.seconds + ' s', row.complete ? 'ja' : 'nein']) tr.append(node('td', v));
      table.append(tr);
    }
    box.append(table);
    if (m.bike_without_rules) box.append(node('p', L('Velo-Entscheidung durch das Modell allein, Fälle mit Fehler von 20: ') +
      Object.entries(m.bike_without_rules).map(([k, v]) => k.split('/').pop() + ' ' + v).join(' · ') + L(' · Regeln 0 (0 Modellaufrufe, 0 USD).'), 'hint'));
    if (m.note) box.append(node('p', m.note, 'hint'));
    return box;
  }
  async function run(spec, model) {
    if (state.busy) return;
    state.busy = true; say(L('Starte ') + (spec.title || spec.name) + (model ? L(' mit ') + model : '') + '…');
    try {
      const accepted = await api('/v1/agents/' + encodeURIComponent(spec.name) + '/run', model ? {model} : {});
      hide(); await openConversation(accepted.conversation);
    } catch (error) { say(error.message, 'error'); }
    finally { state.busy = false; }
  }
  function hide() {
    clearTimeout(state.poll); state.active = false; $('agents-panel').hidden = true; $('agents-toggle').removeAttribute('aria-current');
    $('agents-content').replaceChildren(); say('');
  }
  async function show() {
    state.active = true; $('agents-panel').hidden = false; $('agents-toggle').setAttribute('aria-current', 'page');
    say(L('Wird geladen…'));
    try {
      const data = await api('/v1/agents'); state.measurements = data.measurements;
      say(data.agents.length ? '' : L('Noch keine Agenten. Ein Agent ist eine JSON-Datei in ~/.framex-agents/agents/ (Format framex-agents-spec-1).'));
      const total = data.agents.reduce((sum, a) => sum + (a.stats.usd_total || 0), 0);
      const runs = data.agents.reduce((sum, a) => sum + a.stats.runs, 0);
      const content = $('agents-content');
      const busy = data.agents.flatMap(spec => running(spec).map(run => ({spec, run})));
      const bar = node('div', undefined, 'agent-running');
      if (busy.length) {
        bar.append(node('strong', busy.length === 1 ? L('Läuft gerade:') : busy.length + L(' Agenten laufen gerade:')));
        for (const {spec, run} of busy) {
          const item = node('span', undefined, 'agent-running-item');
          item.append(node('span', (spec.title || spec.name) + ' · ' + human(run.execution_status) + L(' · seit ') +
            Math.max(0, Math.round(Date.now() / 1000 - run.created)) + ' s' + (run.model ? ' · ' + run.model : '')),
            button(L('Ansehen'), () => { hide(); openConversation(run.conversation); }, 'quiet agent-more'));
          bar.append(item);
        }
      } else bar.append(node('span', L('Gerade läuft kein Agent.'), 'hint'));
      clearTimeout(state.poll);
      if (busy.length) state.poll = setTimeout(() => { if (state.active) show(); }, 4000);
      content.replaceChildren(bar, node('p', runs + L(' Läufe dieser Agenten bisher · ') + usd(total) + L(' insgesamt gemeldet · ') +
        L('Spezifikationen sind Dateien des Betriebs (FRAMEX_AGENTS_HOME/agents/NAME.json); eine Spezifikation erlaubt nichts über die Rechte dieses Kontos hinaus.'), 'hint'),
        ...ordered(data.agents).map(card),
        ...(data.measurements && !data.agents.some(spec => spec.name === data.measurements.agent) ? [measurements(data.measurements)] : []));
      refreshOrderButtons();
    } catch (error) { say(error.message, 'error'); }
  }
  return {show, hide, active: () => state.active};
};
