/* Memory profiles of the signed-in owner: what the model is shown, every proposal with the
   rules' decision, and withdrawing an utterance. The service projects with FrameX; the
   browser only shows the result and sends a withdrawal. */
'use strict';
window.PraxisMemory = ({api, node}) => {
  const $ = id => document.getElementById(id);
  const state = {active: false, items: [], selected: null, preset: null, busy: false, flogic: null};
  const say = (text, kind = '') => { $('memory-notice').textContent = text; $('memory-notice').hidden = !text; $('memory-notice').dataset.kind = kind; };
  const REASON = FxI18n.lazy({"quote not found in the user's words": 'Zitat steht nicht wörtlich in der Anfrage',
                  'slot not in the memory profile': 'Feld gibt es im Profil nicht',
                  'person not in the memory profile': 'Person gehört nicht zum Profil',
                  'the message was forgotten': 'die Anfrage wurde vergessen'});
  const BASIS = FxI18n.lazy({stated: '', observation: 'Beobachtung', assessment: 'Einschätzung', assumption: 'Vermutung'});
  const reason = verdict => verdict.replace(/^rejected: /, '').split('; ').map(r => REASON[r] || r).join('; ');
  const STATE = FxI18n.lazy({forgotten: ['vergessen', ''], current: ['gilt', 'success'], superseded: ['ersetzt', ''], conflict: ['Widerspruch', 'attention'],
                 rejected: ['abgelehnt', 'problem'], accepted: ['angenommen', '']});
  function button(text, action, className) {
    const el = node('button', text, className); el.type = 'button'; el.addEventListener('click', action); return el;
  }
  function hide() {
    state.active = false; $('memory-panel').hidden = true; $('memory-toggle').removeAttribute('aria-current');
    $('memory-content').replaceChildren(); say('');
  }
  async function show() {
    state.active = true; $('memory-panel').hidden = false; $('memory-toggle').setAttribute('aria-current', 'page');
    say(L('Wird geladen…'));
    try {
      const listing = await api('/v1/memory');
      state.items = listing.memories; state.preset = listing.default;
      say(state.items.length ? '' : L('Diesem Zugang ist kein Gedächtnisprofil zugeordnet.'));
      const keep = state.selected?.profile || state.preset;
      state.selected = state.items.find(item => item.profile === keep) || state.items[0] || null;
      render();
    } catch (error) { say(error.message, 'error'); }
  }
  async function forget(entry, reason, place, purge) {
    if (state.busy) return;
    state.busy = true; place.replaceChildren(node('p', L('Wird zurückgenommen…'), 'hint'));
    try {
      await api('/v1/memory/' + encodeURIComponent(state.selected.profile) + '/forget', {source: entry.source, reason, purge: !!purge});
      await show();
    } catch (error) { place.replaceChildren(node('p', error.message, 'notice')); }
    finally { state.busy = false; }
  }
  function forgetControl(entry) {
    // Two steps instead of a browser dialog: first ask for the reason, then withdraw.
    const place = node('div', undefined, 'memory-forget');
    place.append(button(L('Vergessen…'), () => {
      const form = node('form', undefined, 'rules-param'), input = node('input');
      input.value = L('im Gedächtnis-Bereich zurückgenommen'); input.required = true; input.setAttribute('aria-label', L('Grund'));
      const go = node('button', L('Diese Aussage vergessen'), 'primary'); go.type = 'submit';
      // Stream 4: a hard forget deletes the text, quotes, values and embedding instead of only withdrawing them.
      const purge = node('input'); purge.type = 'checkbox'; purge.id = 'memory-purge-' + entry.source;
      const purgeLabel = node('label', L('Endgültig löschen (Text, Zitate und Einbettung)')); purgeLabel.htmlFor = purge.id;
      form.append(input, purge, purgeLabel, go, button(L('Abbrechen'), () => render(), 'quiet'));
      form.addEventListener('submit', event => { event.preventDefault(); forget(entry, input.value, place, purge.checked); });
      place.replaceChildren(form, node('p', L('Was daraus folgte, zählt danach nicht mehr. Ohne «Endgültig löschen» bleibt die Aufzeichnung in den lesbaren Dateien.'), 'hint'));
      input.focus();
    }, 'quiet'));
    return place;
  }
  function people(view) {
    const box = node('div', undefined, 'memory-people');
    const names = Object.keys(view.people || {}).sort((a, b) => (b === 'me') - (a === 'me') || a.localeCompare(b));
    if (!names.length) box.append(node('p', L('Noch nichts bekannt.'), 'hint'));
    for (const name of names) {
      const card = node('div', undefined, 'agent-card memory-person');
      const head = node('h3', name === 'me' ? L('me (du)') : name);
      // The types the rules derived from the relations (domain and range).
      for (const kind of (view.types || {})[name] || []) head.append(' ', node('span', kind, 'badge'));
      card.append(head);
      for (const [slot, values] of Object.entries(view.people[name]).sort()) {
        // Derived slots are computed by the profile's rules from what was said, never proposed.
        const derived = Object.hasOwn(view.derived || {}, slot);
        const basis = value => {
          const claim = (view.claims || []).find(c => c.about === name && c.key === slot && c.value === value);
          return claim && BASIS[claim.basis] ? ' [' + BASIS[claim.basis] + ']' : '';
        };
        const sensitive = (view.sensitive || []).includes(slot) ? L(' (sensibel)') : '';
        const marks = (derived ? L(' (abgeleitet)') : '') + sensitive;
        // One value inline; several as a list, one per line.
        const line = node('p', slot + ': ' + (values.length === 1 ? values[0] + basis(values[0]) : '') + marks, 'memory-slot');
        if (derived) line.title = view.derived[slot];
        card.append(line);
        if (values.length > 1) {
          const list = node('ul', undefined, 'memory-values');
          for (const v of values) list.append(node('li', v + basis(v)));
          card.append(list);
        }
      }
      box.append(card);
    }
    return box;
  }
  function claims(view) {
    const box = node('div', undefined, 'memory-people');
    if (!(view.claims || []).length) box.append(node('p', L('Noch nichts bekannt.'), 'hint'));
    for (const claim of view.claims || []) box.append(node('p', claim.key + ' = ' + claim.value + L('   (Zitat «') + claim.quote + '»)', 'memory-slot'));
    return box;
  }
  function utterance(entry) {
    const card = node('div', undefined, 'agent-card memory-utterance');
    const head = node('p', undefined, 'memory-head');
    head.append(node('span', L('Anfrage ') + entry.number, 'badge'), ...(entry.active ? [] : [node('span', L('vergessen'), 'badge attention')]));
    card.append(head, node('blockquote', entry.text, 'memory-quote'));
    const list = node('ul', undefined, 'memory-proposals');
    for (const p of entry.proposals) {
      const [label, kind] = STATE[p.state] || [p.state, ''];
      const item = node('li');
      item.append(node('span', label, 'badge ' + kind), node('span', (p.about ? p.about + ' · ' : '') + p.key + ' = ' + p.value +
        (BASIS[p.basis] ? ' [' + BASIS[p.basis] + ']' : '')),
        node('span', L('Zitat «') + p.quote + '»' + (p.state === 'rejected' ? L(' · Grund: ') + reason(p.verdict) : ''), 'hint'));
      list.append(item);
    }
    card.append(list);
    if (entry.active) card.append(forgetControl(entry));
    return card;
  }
  function ingest(item) {
    // Text import: one model call proposes the text's facts; the rules decide each one (as for any request).
    const box = node('details', undefined, 'memory-ingest'), summary = node('summary', L('Text ins Gedächtnis übernehmen'));
    const text = node('textarea'); text.rows = 6; text.setAttribute('aria-label', L('Text für das Gedächtnis'));
    const go = button(L('Übernehmen'), async () => {
      if (state.busy || !text.value.trim()) return;
      state.busy = true; go.disabled = true; out.replaceChildren(node('p', L('Das Modell liest den Text, die Regeln entscheiden…'), 'hint'));
      try {
        const result = await api('/v1/memory/' + encodeURIComponent(item.profile) + '/ingest', {text: text.value});
        state.busy = false; await show();
        say(L('Übernommen: ') + result.accepted + L(' von ') + result.proposed + L(' vorgeschlagenen Fakten (') + result.model +
          (result.tokens ? ', ' + result.tokens + ' Tokens' : '') + L('). Die Entscheidungen stehen unten.'), 'success');
      } catch (error) { out.replaceChildren(node('p', error.message, 'notice')); }
      finally { state.busy = false; go.disabled = false; }
    }, 'primary');
    const out = node('div');
    box.append(summary, node('p', L('Ein Modellaufruf liest den Text und schlägt seine Fakten vor; die FrameX-Regeln entscheiden jeden einzeln. Der Text geht dafür einmal an den Modellanbieter.'), 'hint'),
      text, go, out);
    return box;
  }
  function ask(item) {
    // System overview, part 2: interpretation (model) -> router (rules) -> route -> answer + trace.
    const box = node('details', undefined, 'memory-ingest'), summary = node('summary', L('Das Gedächtnis fragen'));
    const question = node('input'); question.type = 'text'; question.setAttribute('aria-label', L('Frage an das Gedächtnis'));
    const out = node('div');
    const go = button(L('Fragen'), async () => {
      if (state.busy || !question.value.trim()) return;
      state.busy = true; go.disabled = true; out.replaceChildren(node('p', L('Interpretation, dann entscheiden die Regeln die Route…'), 'hint'));
      try {
        const t = await api('/v1/memory/' + encodeURIComponent(item.profile) + '/ask', {question: question.value});
        const list = node('dl', undefined, 'memory-trace');
        const row = (k, v) => { if (v) list.append(node('dt', k), node('dd', v)); };
        row(L('Antwort'), t.answer);
        row(L('Route'), t.route);
        row(L('Ergebnis'), t.outcome);
        row(L('Quellen'), (t.sources || []).join(', '));
        row(L('Interpretation'), t.interpretation ? Object.entries(t.interpretation).filter(([, v]) => v).map(([k, v]) => k + ' ' + v).join(' · ') : '');
        row(L('Zitatprüfung'), t.citation ? t.citation + ((t.uncited || []).length ? ' (' + t.uncited.join(', ') + ')' : '') : '');
        const proof = node('details'); proof.append(node('summary', L('Regelbeweis')), node('pre', t.proof || ''));
        out.replaceChildren(list, proof);
      } catch (error) { out.replaceChildren(node('p', error.message, 'notice')); }
      finally { state.busy = false; go.disabled = false; }
    }, 'primary');
    box.append(summary, node('p', L('Ein Modell interpretiert die Frage; die FrameX-Regeln wählen die Route: exakt (die Regeln antworten), Schritte, Episoden oder Suche (ähnliche Nachrichten, von den Regeln markiert, ein Antwortmodell liest sie).'), 'hint'),
      question, go, out);
    return box;
  }
  function message(item) {
    // System overview, part 1: a message (date, speaker, text); the extraction model proposes, the rules decide.
    const box = node('details', undefined, 'memory-ingest'), summary = node('summary', L('Neue Nachricht (Datum, Sprecher, Text)'));
    const speaker = node('input'); speaker.type = 'text'; speaker.value = 'me'; speaker.setAttribute('aria-label', L('Sprecher'));
    const date = node('input'); date.type = 'date'; date.setAttribute('aria-label', L('Datum'));
    const text = node('textarea'); text.rows = 2; text.setAttribute('aria-label', L('Text der Nachricht'));
    const out = node('div');
    const go = button(L('Merken'), async () => {
      if (state.busy || !text.value.trim()) return;
      state.busy = true; go.disabled = true; out.replaceChildren(node('p', L('Das Modell schlägt vor, die Regeln entscheiden…'), 'hint'));
      try {
        const result = await api('/v1/memory/' + encodeURIComponent(item.profile) + '/message',
          {text: text.value, speaker: speaker.value.trim() || 'me', ...(date.value ? {date: date.value} : {})});
        state.busy = false; await show();
        say(result.message + ': ' + result.rows.filter(r => r.accepted).length + L(' von ') + result.rows.length + L(' Vorschlägen angenommen.'), 'success');
      } catch (error) { out.replaceChildren(node('p', error.message, 'notice')); }
      finally { state.busy = false; go.disabled = false; }
    }, 'primary');
    box.append(summary, speaker, date, text, go, out);
    return box;
  }
  function procedures(view) {
    // Procedural memory: the current steps of each procedure, as the rules decided (later descriptions replace earlier ones).
    const box = node('div', undefined, 'memory-people');
    for (const [name, entry] of Object.entries(view.procedures || {}).sort()) {
      const card = node('div', undefined, 'agent-card memory-person');
      const head = node('h3', name.replaceAll('_', ' '));
      if (entry.unclear) head.append(' ', node('span', L('unklar'), 'badge attention'));
      card.append(head);
      const list = node('ol', undefined, 'memory-values');
      for (const step of entry.steps) { const li = node('li', step.text); li.value = step.step; list.append(li); }
      card.append(list);
      if (entry.missing.length) card.append(node('p', L('Fehlender Schritt: ') + entry.missing.join(', '), 'hint'));
      box.append(card);
    }
    return box;
  }
  function episodes(view) {
    const list = node('ul', undefined, 'memory-values');
    for (const e of view.episodes || []) list.append(node('li', (e.said ? e.said + ' · ' : '') + e.about + ' · ' + e.topic + ': «' + e.quote + '» (' + e.source + ')'));
    return list;
  }
  function dream(item) {
    // Dreaming: the rules archive what is outdated or rejected; with episodes, a model reads the requests that hold no memory.
    const box = node('details', undefined, 'memory-ingest'), summary = node('summary', L('Träumen (Gedächtnis aufräumen)'));
    const withModel = node('input'); withModel.type = 'checkbox';
    const label = node('label', undefined, 'hint'); label.append(withModel, ' ' + L('Episoden vorschlagen lassen (die Anfragen gehen dafür an den Modellanbieter)'));
    const out = node('div');
    const go = button(L('Jetzt träumen'), async () => {
      if (state.busy) return;
      state.busy = true; go.disabled = true; out.replaceChildren(node('p', L('Die Regeln entscheiden…'), 'hint'));
      try {
        const result = await api('/v1/memory/' + encodeURIComponent(item.profile) + '/dream', {episodes: withModel.checked});
        state.busy = false; await show();
        say(L('Archiviert: ') + result.archived + L(' · Episoden: ') + result.episodes +
          (result.episodes_proposed !== undefined ? L(' (vorgeschlagen: ') + result.episodes_proposed + ')' : '') +
          L('. Was das Gedächtnis jetzt weiss, bleibt gleich.'), 'success');
      } catch (error) { out.replaceChildren(node('p', error.message, 'notice')); }
      finally { state.busy = false; go.disabled = false; }
    }, 'primary');
    box.append(summary, node('p', L('Ersetzte Werte und abgelehnte Vorschläge verlassen das aktive Gedächtnis (archive.fx). Vergessen setzt das Archiv zurück. Das Gedächtnis träumt auch von selbst, wenn die Regeln es sagen.'), 'hint'),
      label, go, out);
    return box;
  }
  function reset(item) {
    // Clean slate in two steps instead of a browser dialog: first say what happens, then withdraw everything.
    const active = item.utterances.filter(entry => entry.active).length, place = node('div', undefined, 'memory-reset');
    if (!active) return place;
    place.append(button(L('Neu anfangen (alles vergessen)…'), () => {
      const go = button(L('Alle ') + active + L(' Anfragen vergessen'), async () => {
        if (state.busy) return;
        state.busy = true; go.disabled = true;
        try {
          const result = await api('/v1/memory/' + encodeURIComponent(item.profile) + '/reset', {reason: L('Neu anfangen im Gedächtnis-Bereich')});
          state.busy = false; await show(); say(L('Neu angefangen: ') + result.withdrawn + L(' Anfragen zählen nicht mehr.'), 'success');
        } catch (error) { place.append(node('p', error.message, 'notice')); }
        finally { state.busy = false; go.disabled = false; }
      }, 'primary');
      place.replaceChildren(node('p', L('Danach zählt nichts mehr aus diesem Gedächtnis; das Modell sieht es leer. Die Aufzeichnung bleibt in den lesbaren Dateien (kein sicheres Löschen). Wer später etwas wieder sagt, wird wieder gemerkt.'), 'hint'),
        go, button(L('Abbrechen'), () => render(), 'quiet'));
      go.focus();
    }, 'quiet'));
    return place;
  }
  // Rules the agent drafted for this memory and those the owner applied (the agent drafts, the owner
  // approves). FrameX already checked each draft and previewed what it derives.
  async function ruleChange(item, payload, place) {
    if (state.busy) return;
    state.busy = true; place.append(node('p', L('Wird geprüft…'), 'hint'));
    try {
      const result = await api('/v1/memory/' + encodeURIComponent(item.profile) + '/rules', payload);
      state.busy = false; await show();
      const done = {applied: L('Regel übernommen: '), rejected: L('Regel verworfen: '), removed: L('Regel entfernt: ')};
      say((done[result.state] || '') + result.name + (result.added?.length ? ' · +' + result.added.length + L(' Fakten') : '') +
          (result.removed?.length ? ' · −' + result.removed.length + L(' Fakten') : ''), 'success');
    } catch (error) { place.append(node('p', error.message, 'notice')); }
    finally { state.busy = false; }
  }
  function code(text) {
    const pre = node('pre', undefined, 'memory-code');
    if (window.FxPaint) window.FxPaint(pre, text); else pre.textContent = text;
    return pre;
  }
  function rules(item) {
    const box = node('div', undefined, 'memory-rules'), rules = item.rules || {pending: [], approved: []};
    box.append(node('h3', L('Regeln dieses Gedächtnisses')),
      node('p', L('Der Agent entwirft Regeln, wenn Sie ihn darum bitten (etwa: «Schreib eine Regel, die an Geburtstage erinnert und Geschenkideen gibt»). FrameX prüft jeden Entwurf und zeigt, was er ableiten würde; erst Ihr Klick übernimmt ihn.'), 'hint'));
    if (!rules.pending.length && !rules.approved.length) box.append(node('p', L('Noch keine eigenen Regeln.'), 'hint'));
    for (const proposal of rules.pending) {
      const card = node('div', undefined, 'agent-card memory-utterance'), place = node('div');
      card.append(node('p', undefined, 'memory-head'));
      card.firstChild.append(node('span', L('Vorschlag'), 'badge attention'), ' ', node('strong', proposal.name));
      const slots = node('ul', undefined, 'memory-proposals');
      for (const [slot, text] of Object.entries(proposal.slots)) slots.append(node('li', slot + ': ' + text));
      const preview = node('ul', undefined, 'memory-proposals');
      for (const [about, key, value] of proposal.preview.added) preview.append(node('li', '+ ' + about + ' · ' + key + ' = ' + value));
      for (const [about, key, value] of proposal.preview.removed) preview.append(node('li', '− ' + about + ' · ' + key + ' = ' + value));
      if (!preview.children.length) preview.append(node('li', L('Leitet aus dem heutigen Gedächtnis noch nichts ab.')));
      card.append(node('p', L('Neue abgeleitete Felder:'), 'hint'), slots, code(proposal.rules),
        node('p', L('Vorschau von FrameX (heute):'), 'hint'), preview, place);
      if (rules.writable) place.append(
        button(L('Regel übernehmen'), () => ruleChange(item, {proposal: proposal.id, decision: 'apply'}, place), 'primary'), ' ',
        button(L('Verwerfen'), () => ruleChange(item, {proposal: proposal.id, decision: 'reject'}, place), 'quiet'));
      box.append(card);
    }
    for (const rule of rules.approved) {
      const card = node('div', undefined, 'agent-card memory-utterance'), place = node('div');
      card.append(node('p', undefined, 'memory-head'));
      card.firstChild.append(node('span', L('gilt'), 'badge success'), ' ', node('strong', rule.name), ' ', node('span', L('übernommen ') + rule.approved, 'hint'));
      card.append(code(rule.rules), place);
      if (rules.writable) place.append(button(L('Entfernen'), () => ruleChange(item, {remove: rule.name}, place), 'quiet'));
      box.append(card);
    }
    return box;
  }
  function flogic(item) {
    // On request: the memory as F-Logic (view.fx) and the program FrameX ran (journal.fx, profile.fx, policy.fx).
    const order = ['view.fx', 'journal.fx', 'profile.fx', 'policy.fx'];  // the service sorts keys alphabetically
    const files = Object.keys(item.flogic || {}).sort((a, b) => (order.indexOf(a) + 1 || 9) - (order.indexOf(b) + 1 || 9));
    const box = node('div', undefined, 'memory-flogic');
    if (!files.length) return box;
    const open = state.flogic !== null;
    box.append(button(open ? L('F-Logic ausblenden') : L('Als F-Logic anzeigen'), () => {
      state.flogic = open ? null : files[0]; render();
    }, 'quiet'));
    if (!open) return box;
    const shown = files.includes(state.flogic) ? state.flogic : files[0];
    const tabs = node('nav', undefined, 'rules-tabs'); tabs.setAttribute('aria-label', L('F-Logic-Dateien'));
    for (const name of files) {
      const tab = button(name, () => { state.flogic = name; render(); });
      tab.setAttribute('aria-pressed', String(name === shown)); tabs.append(tab);
    }
    const pre = node('pre', undefined, 'memory-code');
    if (window.FxPaint) window.FxPaint(pre, item.flogic[shown]); else pre.textContent = item.flogic[shown];
    const notes = {'view.fx': L('Was das Modell sieht, als F-Logic-Fakten.'),
                   'journal.fx': L('Jede Anfrage und jeder Vorschlag des Modells, mit Datum.'),
                   'profile.fx': L('Personen, Felder und die Regeln dieses Profils (z. B. das Alter).'),
                   'policy.fx': L('Die DreamRAG-Regeln: annehmen, ersetzen, Widerspruch, vergessen.')};
    box.append(tabs, node('p', notes[shown] || '', 'hint'), pre);
    return box;
  }
  function render() {
    const content = $('memory-content'); content.replaceChildren();
    if (!state.selected) return;
    const tabs = node('nav', undefined, 'rules-tabs'); tabs.setAttribute('aria-label', L('Gedächtnisprofile'));
    for (const item of state.items) {
      const tab = button(item.profile + (item.profile === state.preset ? L(' (voreingestellt)') : ''), () => { state.selected = item; render(); });
      tab.setAttribute('aria-pressed', String(item === state.selected)); tabs.append(tab);
    }
    const item = state.selected;
    content.append(tabs);
    if (item.error) { content.append(node('p', L('Nicht lesbar: ') + item.error, 'notice')); return; }
    const rag = (item.kind === 'dreamrag' || item.kind === 'dreamrag-lite'), view = item.view;
    const things = Object.keys(view.types || {}).length;
    const persons = !rag ? '' : view.persons === 'open' ? L(' · Personen: offen') + (things ? L(' · Dinge mit Typ: ') + things : '') : L(' · Personen: ') + view.persons.join(', ');
    content.append(node('p', (rag ? 'DreamRAG' : L('Klassisches Gedächtnis')) + L(' · Revision ') + view.revision + persons +
      L(' · Felder: ') + Object.keys(view.schema).join(', ') +
      (view.derived ? L(' · abgeleitet: ') + Object.keys(view.derived).join(', ') + L(' · heute ') + view.today : ''), 'hint'));
    content.append(flogic(item));
    if (rag) content.append(ingest(item));
    if (rag) content.append(ask(item));
    if (rag && item.rules && item.rules.writable) content.append(message(item), dream(item));
    if (item.files) content.append(node('p', L('Lesbare Dateien: ') + item.files + ' (report.md, view.json, policy.fx, profile.fx, journal.fx)', 'hint'));
    for (const c of view.clarify || []) content.append(node('p', L('Zu klären: ') + c.about + ' · ' + c.slot + L(' (zwei Werte in einer Aussage). Der nächste Auftrag fragt zuerst danach.'), 'badge attention'));
    content.append(node('h3', L('Was das Modell sieht')), rag ? people(view) : claims(view));
    if (rag && view.procedures) content.append(node('h3', L('Abläufe')), procedures(view));
    if (rag && view.episodes) content.append(node('h3', L('Episoden')), episodes(view));
    if (rag) content.append(rules(item));
    content.append(node('h3', L('Entscheidungen der Regeln')),
      node('p', L('Jede Anfrage, was das Modell sich merken wollte und was die FrameX-Regeln daraus gemacht haben. Neueste zuerst.'), 'hint'));
    // A forgotten request is gone from the list; the readable files keep it (journal.fx, report.md).
    const kept = item.utterances.filter(entry => entry.active), gone = item.utterances.length - kept.length;
    if (!kept.length) content.append(node('p', L('Noch keine Vorschläge.'), 'hint'));
    for (const entry of kept) content.append(utterance(entry));
    content.append(reset(item));
    if (gone) content.append(node('p', L('Vergessene Anfragen: ') + gone +
      L('. Sie zählen nicht mehr und sind ausgeblendet. Wer dasselbe später wieder sagt, wird wieder gemerkt.') +
      (item.files ? L(' Nachvollziehbar in report.md.') : ''), 'hint'));
  }
  return {show, hide, active: () => state.active};
};
