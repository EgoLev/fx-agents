/* Operator rule files: view, change a parameter, edit the text. The service installs a
   change only when it parses and its regression tests pass; the browser decides nothing. */
'use strict';
window.PraxisRules = ({api, node}) => {
  const $ = id => document.getElementById(id);
  const state = {active: false, items: [], selected: null, busy: false};
  const say = (text, kind = '') => { $('rules-notice').textContent = text; $('rules-notice').hidden = !text; $('rules-notice').dataset.kind = kind; };
  // F-Logic syntax colours: a coloured <pre> behind a transparent textarea, built from text
  // nodes (never innerHTML); the textarea stays the editor, so typing, undo and keys are native.
  const TOKENS = /(\/\/[^\n]*)|("(?:[^"\\\n]|\\.)*")|(\?[A-Za-z_][\w]*)|\b(world|open|closed|slot|import|module|prefix|external|using|with|expect|declare|cardinality|disjoint|in|AND|OR|NOT|true|false)\b|(<-|->|:-|\?-|:=|::)|([A-Za-z_]\w*#[A-Za-z_]\w*)|(-?\b\d+(?:\.\d+)?\b)/g;
  const KIND = [null, 'comment', 'string', 'variable', 'keyword', 'operator', 'name', 'number'];
  function paint(pre, source) {
    pre.replaceChildren(); let at = 0;
    for (const m of source.matchAll(TOKENS)) {
      if (m.index > at) pre.append(source.slice(at, m.index));
      const span = document.createElement('span'); span.className = 'fl-' + KIND[m.slice(1).findIndex(Boolean) + 1];
      span.textContent = m[0]; pre.append(span); at = m.index + m[0].length;
    }
    pre.append(source.slice(at) + '\n');
  }
  window.FxPaint = paint;  // the memory panel shows F-Logic with the same colours
  function highlighted(text) {
    const wrap = node('div', undefined, 'rules-editor'), pre = node('pre', undefined, 'rules-colours');
    pre.setAttribute('aria-hidden', 'true');
    const sync = () => { paint(pre, text.value); pre.scrollTop = text.scrollTop; pre.scrollLeft = text.scrollLeft; };
    text.addEventListener('input', sync);
    text.addEventListener('scroll', () => { pre.scrollTop = text.scrollTop; pre.scrollLeft = text.scrollLeft; });
    wrap.append(pre, text); sync(); return wrap;
  }
  function button(text, action, className) {
    const el = node('button', text, className); el.type = 'button'; el.addEventListener('click', action); return el;
  }
  function hide() {
    state.active = false; $('rules-panel').hidden = true; $('rules-toggle').removeAttribute('aria-current');
    $('rules-content').replaceChildren(); say('');
  }
  async function show(name = null) {
    state.active = true; $('rules-panel').hidden = false; $('rules-toggle').setAttribute('aria-current', 'page');
    say(L('Wird geladen…'));
    try {
      state.items = (await api('/v1/rules')).rules;
      say(state.items.length ? '' : L('Noch keine Regeldateien. Eine Regeldatei liegt unter ~/.framex-agents/apps/ANWENDUNG/NAME.fx (mit optionalen Prüffällen in NAME-test.fx); Ihre eigenen Werkzeuge lesen sie.'));
      state.selected = state.items.find(item => item.name === (name || state.selected)) || state.items[0] || null;
      render();
    } catch (error) { say(error.message, 'error'); }
  }
  function report(result) {
    const box = node('div', undefined, 'rules-report');
    if (!result.installed) {
      box.append(node('p', L('Nicht übernommen: ') + (result.message || result.reason), 'badge problem'));
      if (result.broken_expectations?.length) {
        box.append(node('p', L('Prüffälle, die diese Änderung verletzen würde:'), 'hint'));
        for (const item of result.broken_expectations) box.append(node('pre', item.expectation + '   (' + item.outcome + ')', 'rules-line'));
      } else {
        for (const line of [...(result.failures || []), ...(result.detail ? [result.detail] : [])]) box.append(node('pre', line, 'rules-line'));
      }
      return box;
    }
    box.append(node('p', L('✓ Übernommen · Prüffälle: ') + result.tests + L(' · Regeln ') + result.sha256.slice(0, 12) +
      L(' · vorherige Version aufbewahrt'), 'badge success'));
    for (const line of result.diff) box.append(node('pre', line, 'rules-line ' + (line.startsWith('+') ? 'added' : 'removed')));
    return box;
  }
  async function change(payload, result) {
    if (state.busy) return;
    state.busy = true; result.replaceChildren(node('p', L('Wird geprüft und getestet…'), 'hint'));
    result.scrollIntoView({block: 'nearest', behavior: 'smooth'});
    try {
      const outcome = await api('/v1/rules/' + encodeURIComponent(state.selected.name), {...payload, sha256: state.selected.sha256});
      const items = (await api('/v1/rules')).rules;
      state.items = items; state.selected = items.find(item => item.name === state.selected.name) || items[0];
      render(); $('rules-result').replaceChildren(report(outcome));
      $('rules-result').scrollIntoView({block: 'nearest', behavior: 'smooth'});
    } catch (error) { result.replaceChildren(node('p', error.message, 'notice')); }
    finally { state.busy = false; }
  }
  function render() {
    const content = $('rules-content'); content.replaceChildren();
    if (!state.selected) return;
    const tabs = node('nav', undefined, 'rules-tabs'); tabs.setAttribute('aria-label', L('Regeldateien'));
    for (const item of state.items) {
      const tab = button(item.application + ' · ' + item.name, () => { state.selected = item; render(); });
      tab.setAttribute('aria-pressed', String(item === state.selected)); tabs.append(tab);
    }
    const item = state.selected, result = node('div'); result.id = 'rules-result'; result.setAttribute('role', 'status');
    const meta = node('p', 'SHA-256 ' + item.sha256.slice(0, 12) + ' · ' + item.params.length + L(' Parameter · ') +
      (item.has_tests ? L('Prüffälle vorhanden') : L('keine Prüffälle')) + ' · ' + item.versions + L(' frühere Versionen'), 'hint');
    const table = node('div', undefined, 'rules-params');
    table.append(node('h3', L('Parameter')));
    const names = [...new Set(item.params.map(p => p.name))];
    for (const name of names) {
      const values = item.params.filter(p => p.name === name);
      const comment = values.map(p => p.comment).find(Boolean) || '';
      if (values.length === 1) {
        // A single parameter is changed in place.
        const param = values[0], row = node('form', undefined, 'rules-param'), input = node('input');
        input.value = param.value.replace(/^"(.*)"$/, '$1'); input.setAttribute('aria-label', name);
        const save = node('button', L('Setzen'), 'primary'); save.type = 'submit';
        row.append(node('code', name), input, save, node('span', comment.replace(/^\/\/\s*/, ''), 'hint'));
        row.addEventListener('submit', event => { event.preventDefault(); change({param: name, op: 'set', value: input.value}, result); });
        table.append(row);
        continue;
      }
      // A list: each value can be removed; one empty field adds a new value.
      for (const param of values) {
        const row = node('div', undefined, 'rules-param');
        row.append(node('code', name), node('span', param.value.replace(/^"(.*)"$/, '$1'), 'rules-value'),
          button(L('Entfernen'), () => change({param: name, op: 'remove', value: param.value}, result), 'quiet'));
        table.append(row);
      }
      const add = node('form', undefined, 'rules-param'), input = node('input');
      input.placeholder = L('neuer Wert'); input.required = true; input.setAttribute('aria-label', L('Neuer Wert für ') + name);
      const save = node('button', L('Hinzufügen'), 'primary'); save.type = 'submit';
      add.append(node('code', ''), input, save, node('span', comment.replace(/^\/\/\s*/, ''), 'hint'));
      add.addEventListener('submit', event => { event.preventDefault(); change({param: name, op: 'add', value: input.value}, result); });
      table.append(add);
    }
    const text = node('textarea', undefined, 'rules-text'); text.value = item.text; text.rows = 24; text.spellcheck = false; text.wrap = 'off';
    text.setAttribute('aria-label', L('Regeldatei ') + item.name);
    const editor = highlighted(text);
    const install = button(L('Prüfen, testen und übernehmen'), () => change({text: text.value}, result), 'primary'); window.FxIcons?.add(install, 'evidence');
    const reset = button(L('Änderungen verwerfen'), () => { text.value = item.text; text.dispatchEvent(new Event('input')); }, 'quiet');
    const users = node('p', (item.used_by || []).length
      ? L('Verwendet von: ') + item.used_by.join(', ') + L('. Die Regeln gehören zur Anwendung «') + item.application + L('»; Agenten benutzen sie, ändern sie aber nicht.')
      : L('Derzeit von keinem Agenten verwendet. Die Regeln gehören zur Anwendung «') + item.application + '».', 'hint');
    content.append(tabs, meta, users, result, table, node('h3', L('Regeltext')), editor, node('div', undefined, 'rules-actions'));
    content.querySelector('.rules-actions').append(install, reset,
      node('span', L('Eine Änderung wird nur übernommen, wenn FrameX sie lesen kann und alle Prüffälle bestehen.'), 'hint'));
  }
  return {show, hide, active: () => state.active};
};
