/* Recorded text stays data. A download never reads the current workspace file. */
'use strict';
window.PraxisArtifacts = ({api, node, human, guard}) => {
  const dialog = document.getElementById('artifact-dialog'), body = document.getElementById('artifact-body');
  const download = document.getElementById('download-artifact');
  let generation = 0, saved = null;
  const descriptions = FxI18n.lazy({matches: 'Die aktuelle Datei im Arbeitsordner entspricht dieser aufgezeichneten Version.',
    changed: 'Die aktuelle Datei im Arbeitsordner hat sich geändert. Der Text unten ist die aufgezeichnete Version.',
    missing: 'Die aktuelle Datei im Arbeitsordner fehlt. Die aufgezeichnete Version ist weiter verfügbar.',
    unavailable: 'Die aktuelle Datei im Arbeitsordner liess sich nicht vergleichen. Angezeigt wird die aufgezeichnete Version.',
    not_checked: 'Die aktuelle Datei im Arbeitsordner wurde nicht verglichen.', unknown: 'Es gibt keinen aktuellen Dateivergleich.'});
  function clear() {
    generation++; saved = null; download.disabled = true; body.replaceChildren();
    document.getElementById('artifact-title').textContent = '';
  }
  function hide() { if (dialog.open) dialog.close(); clear(); }
  dialog.addEventListener('close', () => { if (!dialog.open) clear(); });
  document.getElementById('close-artifact').addEventListener('click', hide);
  download.addEventListener('click', () => {
    if (!saved || !saved.valid()) return;
    const url = URL.createObjectURL(new Blob([saved.bytes], {type: 'text/plain;charset=utf-8'}));
    const link = node('a'); link.href = url; link.download = saved.filename;
    document.body.append(link); link.click(); link.remove();
    // The browser copies the selected bytes; no persistent object URL is kept.
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  });
  async function open(message, item) {
    clear(); const serial = generation, current = guard();
    const valid = () => current() && serial === generation && dialog.open;
    document.getElementById('artifact-title').textContent = item.path;
    body.append(node('p', L('Aufgezeichnete Datei und aktueller Vergleich werden geladen…'), 'hint'));
    if (!dialog.open) dialog.showModal();
    try {
      const route = '/v1/ui/messages/' + message + '/artifacts/' + item.artifact;
      const detail = await api(route);
      if (!valid()) return;
      body.replaceChildren(node('p', L('Ausführung: ') + human(detail.execution_status) + L(' · Auftrag: ') + human(detail.workflow_status), 'hint'));
      body.append(node('p', descriptions[detail.current_state] || descriptions.unknown, 'file-comparison'));
      body.append(node('p', L('Beobachtung: ') + new Date(detail.workspace_observation.observed_at * 1000).toLocaleString() + L('. Für einen neuen Vergleich erneut öffnen.'), 'hint'));
      body.append(node('p', L('Quittung: ') + human(detail.receipt_origin) + ' · ' + human(detail.operation), 'hint'));
      body.append(node('p', L('Eine aufgezeichnete Datei beweist weder, dass der Auftrag erledigt ist, noch dass der Inhalt stimmt.'), 'hint'));
      if (!detail.download_allowed) {
        body.append(node('p', L('Aufgezeichneter Text nicht verfügbar: ') + human(detail.state) + L('. Kein Download zulässig.'), 'notice'));
      } else {
        const bytes = await api(route + '/content', undefined, true);
        if (!valid()) return;
        const hash = [...new Uint8Array(await crypto.subtle.digest('SHA-256', bytes))].map(n => n.toString(16).padStart(2, '0')).join('');
        if (!valid()) return;
        if (bytes.byteLength !== detail.bytes || hash !== detail.sha256) throw new Error(L('Die aufgezeichneten Bytes passen nicht zur gewählten Version. Öffnen Sie die Datei erneut.'));
        const text = new TextDecoder('utf-8', {fatal: true, ignoreBOM: true}).decode(bytes);
        body.append(node('p', detail.bytes + L(' Bytes · SHA-256 ') + hash, 'artifact-hash'));
        const content = node('pre', text, 'artifact-text'); content.tabIndex = 0; body.append(content);
        saved = {bytes, filename: detail.filename, valid}; download.disabled = false;
      }
      const evidence = node('details'); evidence.append(node('summary', L('Dateibelege')), node('pre', JSON.stringify(detail, null, 2))); body.append(evidence);
    } catch (error) {
      if (valid()) { saved = null; download.disabled = true; body.append(node('p', L('Datei nicht verfügbar: ') + error.message, 'notice')); }
    }
  }
  function section(message) {
    const panel = node('details', undefined, 'files'), button = node('button', L('Dateien laden')), content = node('div', undefined, 'file-list');
    button.type = 'button'; panel.append(window.FxIcons ? FxIcons.add(node('summary', L('Dateien aus diesem Auftrag')), 'folder') : node('summary', L('Dateien aus diesem Auftrag')), button, content);
    let reading = 0;
    button.addEventListener('click', async () => {
      const serial = ++reading, current = guard(); button.disabled = true;
      const valid = () => current() && panel.isConnected && serial === reading;
      content.replaceChildren(node('p', L('Dateiquittungen werden geladen…'), 'hint'));
      try {
        const result = await api('/v1/ui/messages/' + message + '/artifacts');
        if (!valid()) return;
        content.replaceChildren(node('p', L('Jeder Eintrag ist eine aufgezeichnete Dateioperation. Herunterladen bewahrt genau diese Version.'), 'hint'));
        if (!result.artifacts.length) content.append(node('p', L('Für diesen Auftrag sind keine Dateiwirkungen aufgezeichnet.'), 'hint'));
        for (const item of result.artifacts) {
          const card = node('div', undefined, 'file-card');
          card.append(node('strong', item.path), node('span', human(item.operation) + ' · ' + human(item.state), 'hint'));
          const inspect = node('button', item.download_allowed ? L('Aufgezeichnete Datei öffnen') : L('Dateiquittung ansehen')); inspect.type = 'button';
          inspect.addEventListener('click', () => open(message, item)); card.append(inspect); content.append(card);
        }
        button.textContent = L('Dateien aktualisieren');
      } catch (error) { if (valid()) content.replaceChildren(node('p', L('Dateien nicht verfügbar: ') + error.message, 'notice')); }
      finally { if (valid()) button.disabled = false; }
    });
    return panel;
  }
  return {section, hide};
};
