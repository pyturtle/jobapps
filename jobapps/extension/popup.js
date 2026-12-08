// Toolbar popup: the top of your list from your JobApps server, and a button to fill the current page.
const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
const VERDICT = { strong: 'Strong', good: 'Good', stretch: 'Stretch', 'long shot': 'Long shot' };

async function state() {
  const res = await fetch(`${JOBAPPS_SERVER}/api/state`);
  if (!res.ok) throw new Error(`the server answered ${res.status}`);
  return res.json();
}

function fitChip(pick) {
  if (!pick) return '';
  const fit = pick.screen && pick.screen.fit;
  const cls = pick.verdict === 'long shot' ? 'stretch' : pick.verdict;
  const text = fit != null ? `${fit} fit` : VERDICT[pick.verdict] || '';
  return text ? `<span class="fit ${esc(cls)}">${esc(text)}</span>` : '';
}

function render(s, error) {
  const app = document.getElementById('app');
  const head = `<header><img src="icons/icon-48.png" alt=""><h1>JobApps</h1>
    <span class="conn ${error ? 'off' : ''}"><i></i>${error ? 'Not connected' : 'Connected'}</span></header>`;
  const mod = /Mac/i.test(navigator.platform || navigator.userAgent) ? '⌥ Option' : 'Alt';
  const fill = `<div class="cta"><button class="btn" id="fill">Fill this page</button>
    <p class="hint">or press <kbd>${mod}</kbd> + <kbd>J</kbd> on any application</p></div>`;
  const foot = `<footer><a href="${esc(JOBAPPS_SERVER)}/" target="_blank" rel="noopener">Open dashboard</a></footer>`;
  if (error) {
    app.innerHTML = `${head}<p class="problem">Can't reach your JobApps server (${esc(error)}). Check that Tailscale is on, then reopen this.</p>${fill}${foot}`;
  } else {
    // Your list runs on from day to day: the server sends every job still waiting, best first, then today's finished ones.
    const jobs = s.jobs || [];
    const waiting = jobs.filter((j) => j.status === 'pending');
    const applied = jobs.filter((j) => j.status === 'applied').length;
    const next = waiting.slice(0, Math.max(1, Number(s.daily_count) || 10));
    const date = new Date(`${s.date}T12:00:00`).toLocaleDateString(undefined, { weekday: 'long', month: 'short', day: 'numeric' });
    const list = next.length
      ? `<ol>${next.map((j, i) => `<li><button class="job" data-url="${esc(j.url)}" title="Open the application">
          <span class="n">${i + 1}</span>
          <span><span class="co">${esc(j.company)}</span><span class="ti">${esc(j.title)}</span></span>${fitChip(j.pick)}</button></li>`).join('')}</ol>
          ${waiting.length > next.length ? `<p class="muted rest">and ${waiting.length - next.length} more after these, on the dashboard</p>` : ''}`
      : '<p class="muted pad">Nothing waiting on your list. New postings join each morning.</p>';
    const day = `<div class="day"><p>${esc(date)} &nbsp; <b>${waiting.length}</b> to apply to${applied ? `, <b>${applied}</b> applied today` : ''}</p></div>`;
    const tab = shownTab();
    const tabs = `<nav class="tabs" role="tablist">${Object.entries(TABS).map(([k, label]) =>
      `<button role="tab" data-tab="${k}" aria-selected="${k === tab}">${label}</button>`).join('')}</nav>`;
    app.innerHTML = `${head}${tabs}<section data-panel="jobs" ${tab === 'jobs' ? '' : 'hidden'}>${day}${list}</section>
      <section data-panel="hackathons" ${tab === 'hackathons' ? '' : 'hidden'}><p class="muted pad">Loading hackathons…</p></section>${fill}${foot}`;
    document.querySelectorAll('.tabs button').forEach((b) => b.addEventListener('click', () => showTab(b.dataset.tab)));
    if (tab === 'hackathons') loadHackathons();
  }
  offerSite();
  document.getElementById('fill').addEventListener('click', async () => {
    const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
    await chrome.runtime.sendMessage({ type: 'fill-tab', tabId: tab && tab.id });
    window.close();
  });
  document.querySelectorAll('.job').forEach((b) => b.addEventListener('click', () => {
    chrome.tabs.create({ url: b.dataset.url });
    window.close();
  }));
}

// Two tabs: your list, and the hackathons coming up in your places (the dashboard's Hackathons tab). The one you
// had open last time opens again.
const TABS = { jobs: 'Your list', hackathons: 'Hackathons' };
function shownTab() {
  try { return TABS[localStorage.getItem('tab')] ? localStorage.getItem('tab') : 'jobs'; } catch (e) { return 'jobs'; }
}
function showTab(tab) {
  try { localStorage.setItem('tab', tab); } catch (e) { /* only a convenience */ }
  document.querySelectorAll('.tabs button').forEach((b) => b.setAttribute('aria-selected', String(b.dataset.tab === tab)));
  document.querySelectorAll('[data-panel]').forEach((p) => { p.hidden = p.dataset.panel !== tab; });
  if (tab === 'hackathons') loadHackathons();
}

let hackathonsLoaded = false;
async function loadHackathons() {
  if (hackathonsLoaded) return;
  hackathonsLoaded = true;
  const panel = document.querySelector('[data-panel="hackathons"]');
  let v;
  try {
    const res = await fetch(`${JOBAPPS_SERVER}/api/hackathons`);
    if (!res.ok) throw new Error(`the server answered ${res.status}`);
    v = await res.json();
  } catch (e) {
    hackathonsLoaded = false;
    panel.innerHTML = `<p class="problem">Couldn't load hackathons (${esc(e.message)}).</p>`;
    return;
  }
  const open = (v.rows || []).filter((r) => !r.status && r.big !== false);  // the big ones; the rest are on the dashboard
  const soon = (r) => (r.expected ? 'not listed yet' : r.days == null ? '' : r.days < 0 ? 'on now' : r.days === 0 ? 'today' : r.days === 1 ? 'tomorrow' : `in ${r.days} days`);
  const shown = open.slice(0, 8);
  panel.innerHTML = shown.length
    ? `<div class="day"><p><b>${open.length}</b> big ${open.length === 1 ? 'one' : 'ones'} coming up</p></div>
       <ol>${shown.map((r) => {
         const d = new Date(`${r.starts}T12:00:00`);
         return `<li><button class="job hk" data-url="${esc(r.url)}" title="Open its page">
           <span class="cal"><b>${esc(d.toLocaleDateString(undefined, { month: 'short' }))}</b>${d.getDate()}</span>
           <span><span class="co">${esc(r.name)}</span><span class="ti">${esc(r.place || r.area)}</span></span>
           <span class="soon">${esc(soon(r))}</span></button></li>`;
       }).join('')}</ol>
       ${open.length > shown.length ? `<p class="muted rest">and ${open.length - shown.length} more on the dashboard</p>` : ''}`
    : '<p class="muted pad">No big hackathons to look at in your places right now. New ones are looked for each morning.</p>';
  panel.querySelectorAll('.job').forEach((b) => b.addEventListener('click', () => {
    chrome.tabs.create({ url: b.dataset.url });
    window.close();
  }));
}

// An application that continues on a company's own career site: offer to run there by itself, as on the job
// boards (fills each page and counts your time). Chrome asks you to allow that one site.
async function offerSite() {
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  let url = null;
  try { url = tab && tab.url ? new URL(tab.url) : null; } catch (e) { url = null; }
  if (!url || url.protocol !== 'https:') return;
  const origins = [`${url.origin}/*`];
  if (await chrome.permissions.contains({ origins }).catch(() => true)) return;
  const box = document.createElement('div');
  box.className = 'site';
  box.innerHTML = `<button class="btn ghost" id="site">Run JobApps on ${esc(url.hostname)}</button>
    <p class="hint">Fills and times applications on this site by itself, as on the job boards.</p>`;
  document.querySelector('.cta').after(box);
  box.querySelector('button').addEventListener('click', async () => {
    // background.js starts it on this tab once Chrome says yes (this popup may close while Chrome asks).
    if (await chrome.permissions.request({ origins }).catch(() => false)) window.close();
  });
}

state().then((s) => render(s, null), (e) => render(null, e.message));

// A newer build is on disk (kept in sync by mac-setup.sh) but this one is still running: offer the reload
// in case the automatic one hasn't happened yet.
fetch(chrome.runtime.getURL('manifest.json'), { cache: 'no-store' }).then((r) => r.json()).then((disk) => {
  const running = chrome.runtime.getManifest().version_name;
  if (!disk.version_name || disk.version_name === running) return;
  const bar = document.createElement('div');
  bar.className = 'update';
  bar.innerHTML = '<span>An update is ready.</span><button class="link">Reload JobApps</button>';
  bar.querySelector('button').addEventListener('click', () => chrome.runtime.reload());
  document.body.prepend(bar);
}).catch(() => {});
