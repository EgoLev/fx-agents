/* Read-only activity views and explicit idempotent controls over native schedules. */
'use strict';
window.PraxisActivity = ({api, node, human, describe, openConversation, openNew}) => {
  const $ = id => document.getElementById(id);
  const state = {active: false, generation: 0, read: 0, kind: 'schedules', id: null,
    items: [], cursor: null, busy: false, loading: false, timer: null, fingerprint: ''};
  const current = generation => state.active && state.generation === generation;
  const say = text => { $('activity-notice').textContent = text; $('activity-notice').hidden = !text; };
  function button(text, action, className) {
    const el = node('button', text, className); el.type = 'button'; el.addEventListener('click', action); return el;
  }
  function controls() {
    for (const id of ['schedules-tab', 'inbox-tab', 'inbox-filter', 'new-schedule']) {
      $(id).disabled = state.busy;
    }
    for (const id of ['refresh-activity', 'older-activity']) $(id).disabled = state.busy || state.loading;
    $('schedules-tab').setAttribute('aria-pressed', String(state.kind === 'schedules'));
    $('inbox-tab').setAttribute('aria-pressed', String(state.kind === 'inbox'));
    $('inbox-filter-label').hidden = state.kind !== 'inbox' || Boolean(state.id);
    $('older-activity').hidden = Boolean(state.id) || !state.cursor;
  }
  function hide() {
    clearTimeout(state.timer); state.generation++; state.read++; state.active = false;
    state.busy = false; state.loading = false; state.items = []; state.cursor = null; state.id = null;
    state.fingerprint = ''; $('activity-content').replaceChildren(); say('');
    $('activity-panel').hidden = true; $('activity-toggle').removeAttribute('aria-current');
    $('inbox-filter').value = 'pending'; $('inbox-tab').textContent = L('Eingang');
  }
  async function show(kind = 'schedules', id = null) {
    clearTimeout(state.timer); state.generation++; state.read++;
    Object.assign(state, {active: true, kind, id, items: [], cursor: null, busy: false, loading: false, fingerprint: ''});
    $('conversation-panel').hidden = true; $('activity-panel').hidden = false;
    $('activity-toggle').setAttribute('aria-current', 'page');
    $('sidebar').classList.remove('open'); $('history-toggle').setAttribute('aria-expanded', 'false');
    $('activity-title').lastChild.textContent = kind === 'schedules' ? L('Geplante Arbeit') : L('Ergebnis-Eingang');
    $('activity-content').replaceChildren(node('p', L('Aufgezeichnete Aktivität wird geladen…'), 'hint')); say('');
    $('activity-body').scrollTop = 0;
    const generation = state.generation;
    await load();
    if (current(generation)) { $('activity-title').focus(); poll(); }
  }
  function badges(parent, execution, workflow) {
    const row = node('div', undefined, 'statuses');
    row.append(node('span', L('Ausführung: ') + human(execution), 'badge'));
    if (workflow) row.append(node('span', L('Auftrag: ') + human(workflow), 'badge ' + (execution === 'finished' && workflow === 'completed' ? 'success' : 'attention')));
    parent.append(row);
  }
  async function action(route, label) {
    if (state.busy) return;
    const generation = state.generation;
    state.busy = true; state.read++; state.loading = false; controls(); say('');
    $('activity-content').querySelectorAll('button').forEach(el => { el.disabled = true; });
    try {
      await api(route, {});
      if (!current(generation)) return;
      state.fingerprint = '';
    } catch (error) {
      if (current(generation)) say(label + L(' nicht bestätigt. Aktualisieren Sie den Stand, bevor Sie es erneut versuchen. ') + error.message);
    } finally {
      if (current(generation)) {
        state.busy = false; controls();
        $('activity-content').querySelectorAll('button').forEach(el => { el.disabled = false; });
        await load(false, true);
      }
    }
  }
  async function openMessage(identifier) {
    const generation = state.generation;
    try {
      const message = await api('/v1/ui/messages/' + identifier);
      if (current(generation)) openConversation(message.conversation);
    } catch (error) { if (current(generation)) say(L('Der aufgezeichnete Lauf liess sich nicht öffnen: ') + error.message); }
  }
  function list() {
    const box = node('div', undefined, 'activity-list');
    for (const item of state.items) {
      const id = item.schedule && state.kind === 'schedules' ? item.schedule : item.notification;
      const card = button('', () => show(state.kind, id), 'activity-card');
      card.dataset.record = id;
      card.append(node('strong', item.title));
      if (state.kind === 'schedules') {
        card.append(node('small', (item.active ? L('Registriert') : L('Beendet')) + ' · ' + item.occurrences +
          (item.occurrences === 1 ? L(' Lauf · ') : L(' Läufe · ')) + item.unsettled + L(' offen oder ausgelöst')));
      } else {
        card.append(node('small', L('Lauf ') + item.occurrence + ' · ' + human(item.execution_status) +
          (item.workflow_status ? ' · ' + human(item.workflow_status) : '') + ' · ' + human(item.delivery_status)));
      }
      card.append(node('small', item.created_at || item.observed_at)); box.append(card);
    }
    if (!state.items.length) box.append(node('p', state.kind === 'schedules' ? L('Noch keine geplante Arbeit.') : L('Keine ') + $('inbox-filter').value + ' results.', 'hint'));
    $('activity-content').replaceChildren(box);
  }
  function schedule(result) {
    const box = node('article', undefined, 'activity-detail'); box.dataset.schedule = result.schedule;
    box.append(button(L('Zurück zu den Zeitplänen'), () => show('schedules')), node('h2', L('Geplanter Auftrag')), node('p', result.request, 'request-text'));
    box.append(node('p', L('Dauerrechte: ') + describe(result.options), 'selection-note'));
    box.append(node('p', L('Meldungen: ') + (result.notify === 'always' ? L('jedes Ergebnis') : L('erstes Ergebnis und geänderte Beobachtungen')) +
      '. ' + (result.delivery ? L('Registrierter Empfänger: ') + result.delivery + '.' : L('Nur lokaler Eingang.')), 'hint'));
    box.append(node('p', L('Feste Abstände. Jeder Lauf hat ein eigenes Gespräch. Der lokale Dienst muss laufen.'), 'hint'));
    box.append(node('p', L('Ergebnisse von Läufen sind aufgezeichnete Momentaufnahmen. Öffnen Sie einen Lauf für seinen aktuellen Stand.'), 'hint'));
    if (!result.active) box.append(node('p', L('Zeitplan beendet. Bereits zugelassene Wirkungen können bestehen bleiben; prüfen Sie die Laufprotokolle.'), 'notice'));
    if (result.active && result.occurrences.some(item => ['pending', 'issued'].includes(item.state))) {
      box.append(button(L('Zeitplan beenden'), () => action('/v1/schedules/' + result.schedule + '/cancel', L('Beendigung')), 'danger'));
    }
    const entries = node('div', undefined, 'occurrences');
    for (const item of result.occurrences) {
      const card = node('section', undefined, 'occurrence'); card.dataset.occurrence = item.number;
      card.append(node('strong', L('Lauf ') + item.number + ' · ' + human(item.state)),
        node('p', L('Start: ') + item.due_at), node('p', L('Start vor: ') + item.expires_at));
      if (item.outcome) badges(card, item.outcome.execution_status, item.outcome.workflow_status);
      if (item.waiting.length) card.append(node('p', item.waiting.join(' '), 'hint'));
      if (item.notified === 0 && item.outcome) card.append(node('p', L('Für dieses Ergebnis wurde keine neue Meldung aufgezeichnet.'), 'hint'));
      const links = node('div', undefined, 'record-actions');
      if (item.conversation) links.append(button(L('Lauf öffnen'), () => openConversation(item.conversation)));
      if (item.notification) links.append(button(L('Ergebnis ansehen'), () => show('inbox', item.notification)));
      if (links.children.length) card.append(links);
      entries.append(card);
    }
    box.append(entries); return box;
  }
  function notification(result) {
    const item = result.payload, box = node('article', undefined, 'activity-detail'); box.dataset.notification = item.notification;
    box.append(button(L('Zurück zum Eingang'), () => show('inbox')), node('h2', L('Aufgezeichnetes Ergebnis · Lauf ') + item.occurrence));
    box.append(node('p', L('Beobachtet: ') + item.observed_at + L(' · Fällig: ') + item.due_at, 'hint'));
    badges(box, item.outcome.execution_status, item.outcome.workflow_status);
    box.append(node('p', item.outcome.answer || L('Für diesen Lauf wurde keine Antwort aufgezeichnet.'), 'result-text'));
    box.append(node('p', L('Dies ist die ursprüngliche Momentaufnahme. Eine spätere Klärung kann den verknüpften Lauf ändern.'), 'hint'));
    if (item.outcome.execution_status === 'needs_resolution') box.append(node('p', L('Eine zugelassene Aktion hatte ein unsicheres Ergebnis. Prüfen Sie den Lauf und lassen Sie ihn vom Betrieb klären.'), 'notice'));
    const links = node('div', undefined, 'record-actions');
    if (item.message) links.append(button(L('Lauf öffnen'), () => openMessage(item.message)));
    links.append(button(L('Zeitplan ansehen'), () => show('schedules', item.schedule)));
    if (result.delivery_status === 'pending') links.append(button(L('Ergebnis bestätigen'), () => action('/v1/notifications/' + item.notification + '/ack', L('Bestätigung'))));
    box.append(links, node('p', result.delivery_status === 'acknowledged' ? L('Lokal bestätigt am ') + result.acknowledged_at : L('Lokale Bestätigung offen. Das Öffnen bestätigt das Ergebnis nicht.'), 'selection-note'));
    box.append(node('p', result.external_delivery ? L('Separate Zustellung: ') + human(result.external_delivery.state) : L('Keine Zustellung an einen externen Empfänger.'), 'hint'));
    const details = node('details'), title = node('summary', L('Aufgezeichnete Belege'));
    details.append(title, node('pre', JSON.stringify(result, null, 2))); box.append(details);
    return box;
  }
  async function load(older = false, preserveNotice = false) {
    if (!state.active || state.busy || state.loading) return;
    if (older && !state.cursor) return;
    const generation = state.generation, read = ++state.read, kind = state.kind, id = state.id;
    state.loading = true; controls();
    const base = kind === 'schedules' ? '/v1/ui/schedules' : '/v1/ui/notifications/' + $('inbox-filter').value;
    const route = id ? (kind === 'schedules' ? base : '/v1/notifications') + '/' + id : base + (older ? '/before/' + state.cursor : '');
    try {
      const result = await api(route);
      if (!current(generation) || read !== state.read) return;
      if (!preserveNotice) say('');
      $('activity-title').lastChild.textContent = kind === 'schedules' ? L('Geplante Arbeit') : L('Ergebnis-Eingang');
      if (id) {
        const fingerprint = JSON.stringify(result);
        if (state.fingerprint !== fingerprint) {
          const expanded = Boolean($('activity-content').querySelector('details')?.open);
          $('activity-content').replaceChildren(kind === 'schedules' ? schedule(result) : notification(result));
          const details = $('activity-content').querySelector('details'); if (details) details.open = expanded;
          state.fingerprint = fingerprint;
        }
      } else {
        const key = kind === 'schedules' ? 'schedule' : 'notification';
        state.items = [...new Map([...(older ? state.items : []), ...result[kind === 'schedules' ? 'schedules' : 'notifications']].map(item => [item[key], item])).values()];
        state.cursor = result.next_before; list();
        if (kind === 'inbox') $('inbox-tab').textContent = L('Eingang · ') + result.pending_count + ' pending';
      }
    } catch (error) {
      if (current(generation) && read === state.read) say(L('Angezeigt wird der zuletzt empfangene Stand. Aktivität nicht verfügbar: ') + error.message);
    } finally { if (current(generation) && read === state.read) { state.loading = false; controls(); } }
  }
  function poll() {
    clearTimeout(state.timer);
    if (!state.active || !state.id) return; // Paginated lists refresh explicitly, preserving the selected page.
    const generation = state.generation;
    state.timer = setTimeout(async () => { await load(); if (current(generation)) poll(); }, 2000);
  }
  $('schedules-tab').addEventListener('click', () => show('schedules'));
  $('inbox-tab').addEventListener('click', () => show('inbox'));
  $('inbox-filter').addEventListener('change', () => show('inbox'));
  $('refresh-activity').addEventListener('click', () => load());
  $('older-activity').addEventListener('click', () => load(true));
  $('new-schedule').addEventListener('click', openNew);
  return {show, hide};
};
