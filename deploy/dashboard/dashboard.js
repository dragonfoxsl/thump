const $ = id => document.getElementById(id);
const states = {up: 'Up', down: 'Down', pending: 'Pending', paused: 'Paused'};
let authorization = '', mode = '', selection = '', detailRequest, listRequest;
const theme = $('theme');
try { theme.value = localStorage.getItem('thump-theme') || 'system'; } catch { /* Storage optional. */ }
function applyTheme() {
  if (['light', 'dark'].includes(theme.value)) document.documentElement.dataset.theme = theme.value;
  else { theme.value = 'system'; delete document.documentElement.dataset.theme; }
}
applyTheme();
theme.addEventListener('change', () => {
  applyTheme();
  try { localStorage.setItem('thump-theme', theme.value); } catch { /* Storage optional. */ }
});
const time = value => value ? new Date(value).toLocaleString() : 'Never';
function node(tag, text, css = '') {
  const el = document.createElement(tag);
  el.textContent = text;
  el.className = css;
  return el;
}
async function read(path, signal) {
  const response = await fetch(`/api/checks${path}`, {
    headers: {Authorization: authorization}, cache: 'no-store', credentials: 'omit', signal,
  });
  if (!response.ok) throw new Error(({401: 'Sign-in rejected. Check your credentials.', 404: 'Check not found or admin API disabled.'})[response.status] || 'Cannot read Thump right now.');
  return response.json();
}
async function detail(name) {
  selection = name;
  for (const button of $('checks').querySelectorAll('button')) button.setAttribute('aria-pressed', String(button.dataset.name === name));
  detailRequest?.abort();
  const request = new AbortController();
  detailRequest = request;
  $('history-title').textContent = name;
  $('history-note').textContent = 'Loading events…';
  $('events').replaceChildren();
  try {
    const data = await read('/' + encodeURIComponent(name), request.signal);
    if (request.signal.aborted) return;
    $('history-note').textContent = `${data.consecutive_failures} consecutive failures · ${data.events.length} recorded events`;
    $('events').replaceChildren(...[...data.events].sort((a, b) => new Date(b.at) - new Date(a.at)).slice(0, 24).map(event => {
      const li = node('li', '');
      const failed = ['fail', 'probe_fail'].includes(event.kind);
      li.append(node('b', failed ? 'Failed' : 'Succeeded', failed ? 'down' : 'up'), node('small', time(event.at)), node('p', event.detail || 'No additional detail'));
      return li;
    }));
  } catch (error) {
    if (!request.signal.aborted) $('history-note').textContent = error.message;
  }
}
function signOut(message = '') {
  listRequest?.abort();
  detailRequest?.abort();
  authorization = selection = '';
  $('checks').replaceChildren();
  $('events').replaceChildren();
  $('history-title').textContent = 'Select a check';
  $('history-note').textContent = 'Recent observations will appear here.';
  $('dashboard').hidden = $('logout').hidden = true;
  $('access').hidden = false;
  $('message').textContent = message;
}
async function refresh() {
  listRequest?.abort();
  const request = new AbortController();
  listRequest = request;
  $('refresh').disabled = true;
  try {
    const checks = await read('', request.signal);
    if (request.signal.aborted) return false;
    const up = checks.filter(check => check.state === 'up').length;
    const down = checks.filter(check => check.state === 'down').length;
    for (const [id, n] of Object.entries({total: checks.length, up, down})) $(id).textContent = n;
    const ratio = checks.length ? 100 * up / checks.length : 0;
    $('ratio').textContent = checks.length ? `${Math.round(ratio)}%` : '—';
    $('health').value = ratio;
    $('coverage-note').textContent = `${checks.length - up - down} pending, paused, or unknown`;
    const focused = document.activeElement?.dataset.name;
    const sorted = [...checks].sort((a, b) => Number(b.state === 'down') - Number(a.state === 'down') || a.name.localeCompare(b.name));
    $('checks').replaceChildren(...sorted.map(check => {
      const li = node('li', '');
      const button = node('button', '');
      button.type = 'button'; button.dataset.name = check.name;
      const label = node('span', '');
      label.append(node('b', check.name), node('small', `${check.type} · Last success: ${time(check.last_seen)}`));
      button.append(label, node('strong', states[check.state] ?? 'Unknown', `pill ${Object.hasOwn(states, check.state) ? check.state : ''}`));
      button.addEventListener('click', () => detail(check.name));
      li.append(button);
      return li;
    }));
    $('dashboard').hidden = $('logout').hidden = false;
    $('access').hidden = true;
    $('message').textContent = checks.length ? `Updated ${new Date().toLocaleTimeString()}` : 'No checks configured.';
    for (const button of $('checks').querySelectorAll('button')) if (button.dataset.name === focused) button.focus();
    const next = checks.find(check => check.name === selection) ?? sorted[0];
    if (next) await detail(next.name);
    else {
      detailRequest?.abort(); selection = '';
      $('history-title').textContent = 'No check selected';
      $('history-note').textContent = 'Recent observations will appear here.';
      $('events').replaceChildren();
    }
    return !request.signal.aborted;
  } catch (error) {
    if (!request.signal.aborted) signOut(error.message);
    return false;
  } finally { if (request === listRequest) $('refresh').disabled = false; }
}
const loginField = () => $(mode === 'password' ? 'username' : 'token');
async function loadLogin() {
  $('retry').hidden = true;
  $('message').textContent = 'Loading sign-in…';
  try {
    const response = await fetch('/api/auth', {credentials: 'omit'});
    if (!response.ok) throw new Error();
    ({mode} = await response.json());
    if (!['password', 'token'].includes(mode)) throw new Error();
    $('account').hidden = mode !== 'password';
    $('token-field').hidden = mode !== 'token';
    $('username').required = $('password').required = mode === 'password';
    $('token').required = mode === 'token';
    $('login').hidden = false;
    $('message').textContent = '';
  } catch {
    $('message').textContent = 'Cannot load sign-in. Check that the dashboard service is running.';
    $('retry').hidden = false;
  }
}
loadLogin();
$('retry').addEventListener('click', loadLogin);
$('login').addEventListener('submit', async event => {
  event.preventDefault();
  $('signin').disabled = true;
  if (mode === 'password') {
    const bytes = new TextEncoder().encode(`${$('username').value}:${$('password').value}`);
    authorization = `Basic ${btoa(String.fromCharCode(...bytes))}`;
  } else {
    const token = $('token').value.trim();
    if (!/^[\x21-\x7e]+$/.test(token)) {
      $('message').textContent = 'Enter a valid Thump admin token.';
      $('signin').disabled = false;
      return;
    }
    authorization = `Bearer ${token}`;
  }
  $('token').value = $('password').value = '';
  const connected = await refresh();
  $('signin').disabled = false;
  (connected ? $('refresh') : loginField()).focus();
});
$('refresh').addEventListener('click', async () => { (await refresh() ? $('refresh') : loginField()).focus(); });
$('logout').addEventListener('click', () => { signOut('Signed out.'); loginField().focus(); });
