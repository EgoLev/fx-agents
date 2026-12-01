/* Real browser -> HTTP service -> native FrameX -> synthetic local providers. */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const {spawn, execFileSync} = require('node:child_process');
const {chromium} = require(process.env.PLAYWRIGHT_MODULE || 'playwright');
const root = path.resolve(__dirname, '..');
// The project environment (uv sync) holds the pinned FrameX client.
const python = fs.existsSync(path.join(root, '.venv/bin/python')) ? path.join(root, '.venv/bin/python') : 'python3';
const output = process.env.PRAXIS_BROWSER_OUTPUT ? path.resolve(process.env.PRAXIS_BROWSER_OUTPUT)
  : fs.mkdtempSync(path.join(os.tmpdir(), 'praxis-browser-'));
if (process.env.PRAXIS_BROWSER_OUTPUT) fs.mkdirSync(output, {recursive: false});
const report = {scope: 'Native FrameX and real Chromium; synthetic local model and page data only',
  platform: process.platform + '/' + process.arch, cases: [], checks_passed: false, cleanup: []};
const errors = [];
const pause = ms => new Promise(resolve => setTimeout(resolve, ms));
async function until(check, label, timeout = 25000) {
  const deadline = Date.now() + timeout;
  while (Date.now() < deadline) { if (await check()) return; await pause(75); }
  throw new Error('Timed out: ' + label);
}
async function bounded(promise, milliseconds, label) {
  let timer;
  try { return await Promise.race([promise, new Promise((_, reject) => { timer = setTimeout(() => reject(new Error(label)), milliseconds); })]); }
  finally { clearTimeout(timer); }
}
const service = spawn(python, ['tests/helpers/browser_service.py', '--directory', output], {
  cwd: root, env: process.env,
  stdio: ['ignore', 'pipe', 'pipe']});
let stdout = '', stderr = '', url, browser, page;
service.stdout.on('data', data => { stdout = (stdout + data).slice(-32768); });
service.stderr.on('data', data => { stderr = (stderr + data).slice(-65536); });
const exited = new Promise(resolve => service.once('exit', (code, signal) => resolve({code, signal})));
const save = () => fs.writeFileSync(path.join(output, 'report.json'), JSON.stringify(report, null, 2));
async function check(name, run) {
  await run(); report.cases.push({name, passed: true}); save(); console.log('PASS ' + name);
}
// The service has no sign-in (one local user, 127.0.0.1 only): requests carry no credential.
async function api(route, payload) {
  const response = await fetch(url + route, {headers: payload ? {'Content-Type': 'application/json'} : {},
    ...(payload ? {method: 'POST', body: JSON.stringify(payload)} : {})});
  return {code: response.status, body: await response.json()};
}
// The page connects to its own service at once; ready means the composer can send.
async function ready() {
  await page.locator('#app').waitFor({state: 'visible'});
  await until(async () => await page.locator('#settings-workspace').textContent() === 'alice' && await page.locator('#send').isEnabled(), 'page readiness');
}
// Every run folds status, files and evidence into one line; open it before using them.
async function openRun(card) {
  if (!await card.locator('.run-meta').evaluate(el => el.open)) await card.locator('.run-meta > summary').click();
}
async function send(text, status = 'completed') {
  await page.locator('#request').fill(text);
  await page.locator('#request').press('Control+Enter');
  const card = page.locator('.message').filter({has: page.locator('.user-text', {hasText: text})});
  // Status badges sit in the folded run line (details.run-meta); they exist without being opened.
  await card.locator('.badge', {hasText: 'Task: ' + status}).waitFor({state: 'attached', timeout: 30000});
  await page.locator('#send').waitFor({state: 'visible'});
  return card;
}
async function layout(width, height) {
  await page.setViewportSize({width, height});
  await until(async () => await page.evaluate(() => innerWidth === document.documentElement.clientWidth), 'viewport');
  const measured = await page.evaluate(() => {
    const r = document.getElementById('send').getBoundingClientRect();
    return {overflow: document.documentElement.scrollWidth > innerWidth || document.body.scrollHeight > innerHeight,
      sendVisible: r.bottom <= innerHeight && r.left >= 0 && r.right <= innerWidth,
      transcript: document.getElementById('transcript').getBoundingClientRect().height};
  });
  assert.equal(measured.overflow, false, JSON.stringify(measured));
  assert.equal(measured.sendVisible, true, JSON.stringify(measured));
  assert.ok(measured.transcript > 70, JSON.stringify(measured));
}
async function scheduleForm(text, delay = 300000) {
  await page.locator('#activity-toggle').click();
  await page.locator('#new-schedule').click();
  await page.locator('#request').fill(text);
  // Chromium normalizes zero seconds away; Playwright requires the canonical
  // input value when filling a datetime-local control.
  await page.locator('#schedule-at').fill(new Date(Date.now() + delay).toISOString().slice(0, 19).replace(/:00$/, ''));
}
async function scheduled() {
  await page.locator('#send').click();
  const record = page.locator('.activity-detail[data-schedule]');
  await record.waitFor();
  return await record.getAttribute('data-schedule');
}
(async () => {
  try {
    await until(() => stdout.includes('\n') || service.exitCode !== null, 'fixture startup');
    assert.equal(service.exitCode, null, stderr);
    url = JSON.parse(stdout.split('\n')[0]).url;
    browser = await chromium.launch({headless: true});
    report.browser = browser.version();
    page = await browser.newPage({viewport: {width: 1280, height: 900}});
    page.on('pageerror', error => errors.push(error.message));
    page.setDefaultTimeout(10000);
    // The page is German by default; this test reads the English wording (i18n.js), chosen as a viewer would.
    await page.addInitScript(() => { try { if (!localStorage.getItem('framex-agents-lang')) localStorage.setItem('framex-agents-lang', 'en'); } catch (_) {} });
    await check('startup connects without sign-in; an unreachable service shows how to start it', async () => {
      // First load with the service unreachable: the startup screen says so and offers to connect again.
      const refuse = route => route.abort('connectionrefused');
      await page.route('**/v1/ui/session', refuse);
      await page.goto(url);
      await page.locator('#offline-help').waitFor({state: 'visible'});
      assert.equal(await page.locator('#offline-title').textContent(), 'Not reachable');
      assert.equal(await page.locator('#app').isHidden(), true);
      await page.screenshot({path: path.join(output, 'desktop-offline.png')});
      await page.unroute('**/v1/ui/session', refuse);
      await page.locator('#reconnect').click();
      await ready();
      assert.equal(await page.locator('#offline').isHidden(), true);
      for (const gone of ['#login', '#access-token', '#sign-out', '#account-dialog', '#identity'])
        assert.equal(await page.locator(gone).count(), 0, gone);
      assert.deepEqual(await page.evaluate(() => [Object.keys(localStorage), sessionStorage.length, document.cookie, location.search]), [['framex-agents-lang'], 0, '', '']);
      assert.equal((await page.context().cookies()).length, 0);
    });
    let conversation, lastMessage;
    await check('clarification, granted file creation and permission reset', async () => {
      await send('Help me choose a file.', 'awaiting your answer');
      await page.locator('#options > summary').click();
      await page.locator('[data-flag="allow_write"]').check();
      const card = await send('Use notes.txt and create summary.txt.');
      assert.equal(fs.readFileSync(path.join(output, 'alice/summary.txt'), 'utf8'), 'A synthetic workshop summary.');
      lastMessage = await card.getAttribute('data-message');
      conversation = (await api('/v1/messages/' + lastMessage)).body.conversation;
      assert.equal(await page.locator('[data-flag="allow_write"]').isChecked(), false);
      assert.equal(await page.locator('#selection-count').textContent(), 'Read only');
      const blocked = await send('Create another file.', 'blocked');
      assert.equal(fs.existsSync(path.join(output, 'alice/another.txt')), false);
      assert.ok((await blocked.locator('.answer').textContent()).includes('not granted'));
      assert.equal((await api('/v1/conversations/' + conversation)).body.messages.length, 3);
      const contexts = fs.readFileSync(path.join(output, 'model-inputs.jsonl'), 'utf8').trim().split('\n').map(JSON.parse);
      assert.ok(contexts.some(c => c.request === 'Use notes.txt and create summary.txt.' && JSON.stringify(c.conversation).includes('Which file should I read?')));
    });
    let fileMessage, fileItem, originalFile;
    await check('recorded artifact preview and byte-exact text download', async () => {
      await page.locator('#new-conversation').click();
      await page.locator('#options > summary').click();
      await page.locator('[data-flag="allow_write"]').check();
      const card = await send('Create a file for inspection.');
      fileMessage = await card.getAttribute('data-message');
      originalFile = fs.readFileSync(path.join(output, 'alice/report.html'));
      await openRun(card);
      await card.locator('.files > summary').click();
      await card.getByRole('button', {name: 'Load files', exact: true}).click();
      await card.getByRole('button', {name: 'Open recorded file', exact: true}).click();
      await page.locator('#download-artifact:enabled').waitFor();
      assert.equal(await page.locator('.artifact-text').textContent(), originalFile.toString('utf8'));
      assert.equal(await page.locator('#artifact-body script').count(), 0);
      assert.equal(await page.evaluate(() => window.fileInjected), undefined);
      assert.ok((await page.locator('.file-comparison').textContent()).includes('matches'));
      const downloading = page.waitForEvent('download');
      await page.locator('#download-artifact').click();
      const download = await downloading;
      assert.equal(download.suggestedFilename(), 'report.html.recorded.txt');
      const downloaded = path.join(output, 'downloaded-recorded.txt');
      await download.saveAs(downloaded);
      assert.deepEqual(fs.readFileSync(downloaded), originalFile);
      fileItem = (await api('/v1/ui/messages/' + fileMessage + '/artifacts')).body.artifacts[0];
      await page.screenshot({path: path.join(output, 'desktop-file.png')});
      await page.locator('#close-artifact').click();
      assert.equal(await page.locator('#artifact-body').textContent(), '');
    });
    await check('changed and missing workspace files retain the selected historical version', async () => {
      const openFile = page.getByRole('button', {name: 'Open recorded file', exact: true});
      fs.writeFileSync(path.join(output, 'alice/report.html'), 'Later independent change');
      await openFile.click(); await page.locator('#download-artifact:enabled').waitFor();
      assert.ok((await page.locator('.file-comparison').textContent()).includes('has changed'));
      assert.equal(await page.locator('.artifact-text').textContent(), originalFile.toString('utf8'));
      await page.locator('#close-artifact').click();
      fs.unlinkSync(path.join(output, 'alice/report.html'));
      await openFile.click(); await page.locator('#download-artifact:enabled').waitFor();
      assert.ok((await page.locator('.file-comparison').textContent()).includes('missing'));
      for (const [width, height] of [[390, 844], [320, 700]]) {
        await page.setViewportSize({width, height});
        const measured = await page.locator('#artifact-dialog').evaluate(el => {
          const r = el.getBoundingClientRect(), button = document.getElementById('download-artifact').getBoundingClientRect();
          return {fits: r.left >= 0 && r.right <= innerWidth && r.top >= 0 && r.bottom <= innerHeight,
            button: button.bottom <= innerHeight, overflow: document.documentElement.scrollWidth > innerWidth};
        });
        assert.deepEqual(measured, {fits: true, button: true, overflow: false});
      }
      assert.ok(await page.locator('#artifact-body').evaluate(el => el.scrollHeight > el.clientHeight));
      await page.locator('#artifact-body').evaluate(el => { el.scrollTop = el.scrollHeight; });
      assert.ok((await page.locator('.artifact-text').textContent()).endsWith('FINAL FILE LINE'));
      await page.screenshot({path: path.join(output, 'mobile-file.png')});
      await page.keyboard.press('Escape');
      await page.locator('#artifact-dialog').waitFor({state: 'hidden'});
      await page.setViewportSize({width: 1280, height: 900});
    });
    await check('mismatched download bytes cannot be shown or saved as a confirmed version', async () => {
      const pattern = '**/v1/ui/messages/' + fileMessage + '/artifacts/' + fileItem.artifact + '/content';
      const route = route => route.fulfill({status: 200, contentType: 'text/plain', body: 'Incorrect bytes'});
      await page.route(pattern, route);
      await page.getByRole('button', {name: 'Open recorded file', exact: true}).click();
      await page.locator('#artifact-body .notice', {hasText: 'do not match'}).waitFor();
      assert.equal(await page.locator('#download-artifact').isDisabled(), true);
      assert.equal(await page.locator('.artifact-text').count(), 0);
      await page.locator('#close-artifact').click(); await page.unroute(pattern, route);
    });
    await check('late file content cannot survive closing the viewer and starting a new conversation', async () => {
      let release, admitted = false, finished;
      const held = new Promise(resolve => { release = resolve; });
      const done = new Promise(resolve => { finished = resolve; });
      const pattern = '**/v1/ui/messages/' + fileMessage + '/artifacts/' + fileItem.artifact + '/content';
      const route = async route => { const response = await route.fetch(); admitted = true;
        await held; await route.fulfill({response}); finished(); };
      await page.route(pattern, route);
      await page.getByRole('button', {name: 'Open recorded file', exact: true}).click();
      await until(() => admitted, 'held file body');
      await page.locator('#close-artifact').click();
      await page.locator('#new-conversation').click();
      const received = page.waitForResponse(response => response.url().endsWith('/artifacts/' + fileItem.artifact + '/content'));
      release(); await bounded(done, 5000, 'held file response'); await (await received).finished();
      await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
      await page.unroute(pattern, route);
      assert.equal(await page.locator('#artifact-body').textContent(), '');
      assert.equal(await page.locator('#download-artifact').isDisabled(), true);
      assert.ok(!(await page.locator('body').textContent()).includes('FINAL FILE LINE'));
    });
    await check('lost acknowledgement retries the identical message once', async () => {
      await page.locator('#new-conversation').click();
      let committed, firstPayload, retryPayload;
      const route = async route => {
        if (route.request().method() !== 'POST') return route.continue();
        if (!committed) {
          firstPayload = route.request().postData();
          const response = await route.fetch(); committed = await response.json();
          await route.abort('connectionreset');
        } else { retryPayload = route.request().postData(); await route.continue(); }
      };
      await page.route('**/v1/messages', route);
      await page.locator('#request').fill('Recover a lost acknowledgement.');
      await page.locator('#send').dblclick();
      await page.locator('#retry').waitFor({state: 'visible'});
      assert.equal(await page.locator('#request').isDisabled(), true);
      assert.equal(await page.locator('#new-conversation').isDisabled(), true);
      await page.locator('#retry').click();
      await page.locator('.badge', {hasText: 'Task: completed'}).first().waitFor({state: 'attached', timeout: 30000});
      assert.equal(firstPayload, retryPayload);
      assert.equal((await api('/v1/conversations/' + committed.conversation)).body.messages.length, 1);
      assert.equal(await page.locator('.message').getAttribute('data-message'), committed.message);
      await page.unroute('**/v1/messages', route);
    });
    let citationConversation;
    await check('source quotations and model markup remain data', async () => {
      await page.locator('#new-conversation').click();
      await page.locator('#options > summary').click();
      await page.locator('[data-source]').check();
      await page.locator('[data-flag="require_citations"]').check();
      const card = await send('Read the reference with evidence.');
      citationConversation = (await api('/v1/messages/' + await card.getAttribute('data-message'))).body.conversation;
      // The list shows the state as of its last load; refresh it after the run finished.
      await page.locator('#refresh-history').click();
      await page.locator(`[data-conversation="${citationConversation}"] small`, {hasText: 'Last: finished'}).waitFor();
      assert.ok((await card.locator('.answer').textContent()).includes('<img src=x'));
      assert.equal(await card.locator('img').count(), 0);
      assert.equal(await page.evaluate(() => window.injected), undefined);
      await openRun(card);
      await card.locator('.evidence > summary').click();
      await card.getByRole('button', {name: 'Load evidence'}).click();
      await card.locator('.citation').waitFor();
      assert.ok((await card.locator('.citation').textContent()).includes('Quote found'));
      assert.ok((await card.locator('.citation blockquote').textContent()).includes('09:00'));
      assert.equal(await card.locator('.citation a').getAttribute('rel'), 'noopener noreferrer');
      await layout(1280, 900);
      await page.screenshot({path: path.join(output, 'desktop-evidence.png')});
    });
    await check('complete long answers and reconnect from the journal', async () => {
      await page.locator('#new-conversation').click();
      const card = await send('Show the complete long answer.');
      assert.ok((await card.locator('.answer').textContent()).endsWith('FINAL LINE'));
      // Answers render as Markdown (line breaks become <br>), so lines are counted in the rendered text.
      assert.equal((await card.locator('.answer').innerText()).split('\n').length, 751);
      await layout(1280, 900);
      assert.ok(await page.locator('#transcript').evaluate(el => el.scrollHeight > el.clientHeight));
      await page.reload();
      await ready();
      await page.locator('#conversations button', {hasText: 'Show the complete long answer.'}).click();
      await page.locator('.answer', {hasText: 'FINAL LINE'}).waitFor();
      assert.equal((await page.locator('.answer').innerText()).split('\n').length, 751);
    });
    await check('acknowledgement processing keeps the composer locked', async () => {
      await page.locator('#new-conversation').click();
      let release, admitted = false, finished;
      const held = new Promise(resolve => { release = resolve; });
      const done = new Promise(resolve => { finished = resolve; });
      const route = async route => {
        const response = await route.fetch(); admitted = true;
        await held; await route.fulfill({response}); finished();
      };
      await page.route('**/v1/ui/conversations', route);
      await page.locator('#request').fill('Keep the accepted submission stable.');
      await page.locator('#send').click();
      await until(() => admitted, 'history after acknowledgement');
      assert.equal(await page.locator('#send').isDisabled(), true);
      assert.equal(await page.locator('#request').isDisabled(), true);
      assert.equal(await page.locator('#new-conversation').isDisabled(), true);
      release(); await bounded(done, 5000, 'acknowledgement processing');
      await page.unroute('**/v1/ui/conversations', route);
      await until(() => page.locator('#send').isEnabled(), 'unlocked composer');
      await page.locator('.badge', {hasText: 'Task: completed'}).first().waitFor({state: 'attached'});
    });
    await check('desktop and mobile layout, history and keyboard focus', async () => {
      await page.locator(`[data-conversation="${citationConversation}"]`).click();
      await page.locator('.answer').waitFor();
      await layout(390, 844);
      await page.locator('#history-toggle').click();
      await page.locator('#sidebar').waitFor({state: 'visible'});
      await page.screenshot({path: path.join(output, 'mobile-history.png')});
      await page.locator(`[data-conversation="${citationConversation}"]`).click();
      await page.locator('#sidebar').waitFor({state: 'hidden'});
      await until(() => page.locator('#request').evaluate(el => el === document.activeElement), 'composer focus');
      await page.screenshot({path: path.join(output, 'mobile-conversation.png')});
      await page.locator('#options > summary').click();
      await layout(390, 844);
      await page.screenshot({path: path.join(output, 'mobile-permissions.png')});
      await page.locator('#options > summary').click();
      await layout(320, 700);
      await layout(1280, 900);
    });
    await check('earlier messages load explicitly without losing context', async () => {
      await page.locator('#new-conversation').click();
      for (let n = 1; n <= 10; n++) await send('History entry ' + String(n).padStart(2, '0'));
      await page.reload(); await ready();
      await page.locator('#conversations button', {hasText: 'History entry 01'}).click();
      await until(async () => await page.locator('.message').count() === 8, 'latest message page');
      assert.ok((await page.locator('#earlier-messages').textContent()).includes('2 not shown'));
      await page.locator('#earlier-messages').click();
      await until(async () => await page.locator('.message').count() === 10, 'earlier message page');
      assert.equal(await page.locator('#earlier-messages').isVisible(), false);
    });
    await check('finite browser schedule pins standing grants and cancels all pending runs', async () => {
      await scheduleForm('Review my notes three times.');
      const minute = new Date(Date.now() + 300000).toISOString().slice(0, 16);
      await page.locator('#schedule-at').fill(minute);
      await page.locator('#schedule-count').fill('3');
      await page.locator('#schedule-interval').fill('1');
      await page.locator('#options > summary').click();
      await page.locator('[data-flag="allow_write"]').check();
      const id = await scheduled();
      const record = (await api('/v1/ui/schedules/' + id)).body;
      assert.equal(record.options.allow_write, true);
      assert.equal(record.occurrences.length, 3);
      assert.equal(record.timing.interval_seconds, 60);
      assert.ok(record.timing.at.endsWith('Z'));
      assert.equal(record.timing.at, minute + ':00.000Z');
      assert.ok(!(record.options.conversation));
      assert.equal(await page.locator('[data-flag="allow_write"]').isChecked(), false);
      assert.equal(await page.locator('#run-mode').inputValue(), 'now');
      await page.screenshot({path: path.join(output, 'desktop-schedule.png')});
      await page.getByRole('button', {name: 'End schedule', exact: true}).click();
      await page.getByText('Schedule ended.', {exact: false}).waitFor();
      assert.ok((await api('/v1/ui/schedules/' + id)).body.occurrences.every(item => item.state === 'cancelled' && !item.message));
    });
    await check('lost schedule acknowledgement preserves key, dates and grants', async () => {
      await scheduleForm('Keep the original planned request.');
      let committed, firstPayload, retryPayload;
      const route = async route => {
        if (route.request().method() !== 'POST') return route.continue();
        if (!committed) {
          firstPayload = route.request().postData();
          const response = await route.fetch(); committed = await response.json();
          await route.abort('connectionreset');
        } else { retryPayload = route.request().postData(); await route.continue(); }
      };
      await page.route('**/v1/schedules', route);
      await page.locator('#send').click();
      await page.locator('#retry').waitFor({state: 'visible'});
      assert.equal(await page.locator('#run-mode').isDisabled(), true);
      assert.equal(await page.locator('#schedule-at').isDisabled(), true);
      assert.equal(await page.locator('#schedule-count').isDisabled(), true);
      assert.equal(await page.locator('#activity-toggle').isDisabled(), true);
      await page.locator('#retry').click();
      await page.locator(`[data-schedule="${committed.schedule}"]`).waitFor();
      assert.equal(firstPayload, retryPayload);
      await page.unroute('**/v1/schedules', route);
      const jobs = (await api('/v1/ui/schedules')).body.schedules;
      assert.equal(jobs.filter(item => item.title === 'Keep the original planned request.').length, 1);
      await page.getByRole('button', {name: 'End schedule', exact: true}).click();
      await page.getByText('Schedule ended.', {exact: false}).waitFor();
    });
    let inboxId;
    await check('scheduled native result is read without acknowledgement and survives explicit ack and reconnect', async () => {
      await scheduleForm('Hello from the scheduled inbox.', 0);
      const id = await scheduled();
      await page.locator('.occurrence .badge', {hasText: 'Task: completed'}).waitFor({timeout: 30000});
      await page.getByRole('button', {name: 'View result', exact: true}).click();
      await page.locator('.result-text', {hasText: 'Recorded: Hello from the scheduled inbox.'}).waitFor();
      inboxId = await page.locator('[data-notification]').getAttribute('data-notification');
      assert.equal((await api('/v1/notifications/' + inboxId)).body.delivery_status, 'pending');
      const before = (await api('/v1/ui/schedules/' + id)).body.occurrences[0].message;
      await page.locator('#refresh-activity').click();
      assert.equal((await api('/v1/notifications/' + inboxId)).body.delivery_status, 'pending');
      await page.screenshot({path: path.join(output, 'desktop-inbox.png')});
      const route = async route => { await route.fetch(); await route.abort('connectionreset'); };
      await page.route('**/v1/notifications/*/ack', route);
      await page.getByRole('button', {name: 'Acknowledge result', exact: true}).click();
      await page.getByText('Acknowledged locally on', {exact: false}).waitFor();
      await page.unroute('**/v1/notifications/*/ack', route);
      assert.equal((await api('/v1/ui/schedules/' + id)).body.occurrences[0].message, before);
      await page.reload(); await ready();
      await page.locator('#activity-toggle').click();
      await page.locator('#inbox-tab').click();
      await page.locator('#inbox-filter').selectOption('acknowledged');
      await page.locator(`[data-record="${inboxId}"]`).click();
      await page.getByText('Acknowledged locally on', {exact: false}).waitFor();
      await page.getByRole('button', {name: 'Open run', exact: true}).click();
      await page.locator('.answer', {hasText: 'Recorded: Hello from the scheduled inbox.'}).waitFor();
      assert.equal(await page.locator('#run-mode').isDisabled(), true);
      assert.equal(await page.locator('#selection-count').textContent(), 'Read only');
    });
    await check('expired start windows remain visible without a fabricated successful task', async () => {
      await scheduleForm('This window has already closed.', -60000);
      await page.locator('#schedule-grace').fill('1');
      await scheduled();
      await page.locator('.occurrence .badge', {hasText: 'Execution: expired'}).waitFor();
      await page.getByRole('button', {name: 'View result', exact: true}).click();
      await page.locator('.activity-detail .badge', {hasText: 'Execution: expired'}).waitFor();
      assert.equal(await page.getByRole('button', {name: 'Open run', exact: true}).count(), 0);
      assert.equal(await page.locator('.badge', {hasText: 'Task: completed'}).count(), 0);
      assert.ok((await page.locator('.result-text').textContent()).includes('No answer'));
    });
    await check('late schedule reads cannot replace the selected inbox view', async () => {
      let release, admitted = false, finished;
      const held = new Promise(resolve => { release = resolve; });
      const done = new Promise(resolve => { finished = resolve; });
      const route = async route => {
        const response = await route.fetch(); admitted = true;
        await held; await route.fulfill({response}); finished();
      };
      await page.route('**/v1/ui/schedules', route);
      await page.locator('#activity-toggle').click();
      await until(() => admitted, 'held schedule list');
      assert.equal(await page.locator('#inbox-tab').isEnabled(), true);
      await page.locator('#inbox-tab').click();
      await page.locator('.activity-card', {hasText: 'This window has already closed.'}).waitFor();
      const received = page.waitForResponse(response => response.url().endsWith('/v1/ui/schedules'));
      release(); await bounded(done, 5000, 'late schedule list response');
      await (await received).finished();
      await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
      await page.unroute('**/v1/ui/schedules', route);
      assert.equal(await page.locator('#activity-title').textContent(), 'Result inbox');
      assert.ok((await page.locator('#activity-content').textContent()).includes('This window has already closed.'));
    });
    await check('activity pages and schedule controls remain usable on mobile', async () => {
      for (let n = 0; n < 33; n++) {
        const result = await api('/v1/schedules', {idempotency_key: 'page-' + n, request: 'Schedule history ' + n,
          timing: {at: new Date(Date.now() + 600000).toISOString()}});
        assert.equal(result.code, 202);
        await api('/v1/schedules/' + result.body.schedule + '/cancel', {});
      }
      await page.locator('#activity-toggle').click();
      await until(async () => await page.locator('.activity-card').count() === 32, 'first schedule page');
      await page.locator('#older-activity').click();
      await until(async () => await page.locator('.activity-card').count() > 32, 'older schedule page');
      await page.setViewportSize({width: 390, height: 844});
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth || document.body.scrollHeight > innerHeight), false);
      await page.screenshot({path: path.join(output, 'mobile-schedules.png')});
      await page.locator('#new-schedule').click();
      await page.locator('#schedule-count').fill('3');
      await layout(390, 844);
      await page.screenshot({path: path.join(output, 'mobile-schedule-form.png')});
      await page.locator('#options > summary').click();
      await layout(320, 700);
      await layout(1280, 900);
      await page.locator('#new-conversation').click();
      assert.equal(await page.locator('#run-mode').inputValue(), 'now');
    });
    await check('stop preserves the uncertain admitted model call', async () => {
      await page.locator('#new-conversation').click();
      await page.locator('#request').fill('Keep working until I stop.');
      await page.locator('#send').click();
      await until(() => fs.existsSync(path.join(output, 'slow-started')), 'admitted model call');
      await page.locator('.badge', {hasText: 'Execution: running'}).waitFor({state: 'attached'});
      assert.equal(await page.locator('.message-notice', {hasText: 'The operator must check it'}).count(), 0);
      await page.getByRole('button', {name: 'Stop task', exact: true}).click();
      await page.locator('.badge', {hasText: 'Execution: needs resolution'}).waitFor({state: 'attached', timeout: 30000});
      await page.locator('.message-notice', {hasText: 'The operator must check it'}).waitFor();
      const id = await page.locator('.message').getAttribute('data-message');
      const result = (await api('/v1/messages/' + id)).body;
      assert.ok(result.uncertain_calls.length > 0);
      assert.equal(result.attempts.length, 1);
      await page.screenshot({path: path.join(output, 'desktop-stopped.png')});
    });
    assert.deepEqual(errors, []);
    report.checks_passed = true;
  } catch (error) {
    report.error = error.stack; process.exitCode = 1;
    console.error(error.stack);
    if (page) {
      try { await page.screenshot({path: path.join(output, 'failure.png')}); }
      catch (captureError) { report.capture_error = captureError.message; }
    }
  } finally {
    report.browser_errors = errors; save(); // Preserve the result before attempting cleanup.
    if (browser) {
      try { await bounded(browser.close(), 8000, 'Browser cleanup exceeded 8 seconds'); }
      catch (error) { report.cleanup.push(error.message); process.exitCode = 1; }
    }
    service.kill('SIGTERM');
    try { report.service_exit = await bounded(exited, 10000, 'Service cleanup exceeded 10 seconds'); }
    catch (error) {
      report.cleanup.push(error.message); service.kill('SIGKILL'); process.exitCode = 1;
      try { report.service_exit = await bounded(exited, 3000, 'Service did not exit after SIGKILL'); }
      catch (killError) { report.cleanup.push(killError.message); }
    }
    fs.writeFileSync(path.join(output, 'service.stderr'), stderr);
    if (report.service_exit?.code !== 0) process.exitCode = 1;
    try {
      report.journal = JSON.parse(execFileSync('python3', ['-c',
        'import json,sqlite3,sys; c=sqlite3.connect(sys.argv[1]); print(json.dumps({"messages":c.execute("select count(*) from service_messages").fetchone()[0],"tasks":c.execute("select count(*) from tasks").fetchone()[0],"uncertain_calls":c.execute("select count(*) from calls where reply is null").fetchone()[0]}))',
        path.join(output, 'state.sqlite')], {encoding: 'utf8'}));
    } catch (error) { report.cleanup.push('Journal inspection: ' + error.message); }
    save(); console.log('Browser evidence: ' + output);
  }
})();
