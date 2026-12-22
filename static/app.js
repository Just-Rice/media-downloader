'use strict';

const $ = (id) => document.getElementById(id);
const main = $('main'), urlInput = $('url');

const NAMES = { best_mp4: 'Best video', '1080p': '1080p', '720p': '720p', mp3: 'Audio only' };
const KINDS = { best_mp4: 'MP4, best quality', '1080p': 'MP4, 1080p', '720p': 'MP4, 720p', mp3: 'MP3, 320 kbps' };
const UPDATE = 'source venv/bin/activate && pip install -U yt-dlp';

// Everything on screen follows from these.
let link = '';        // the link being worked on
let found = null;     // what /look said about it
let job = null;       // the last snapshot of the download
let poll = null;      // timer for the next look at the job
let turn = 0;         // goes up when the user moves on, so late answers are ignored
let best = 0;         // furthest the title has filled, so it never runs backwards
let moved = { done: -1, at: 0 };

/* ---------- small helpers ---------- */

function weight(bytes) {
  if (bytes >= 1e9) return (bytes / 1e9).toFixed(1) + ' GB';
  if (bytes >= 1e6) return Math.round(bytes / 1e6) + ' MB';
  return Math.max(1, Math.round(bytes / 1e3)) + ' KB';
}

function wait(seconds) {
  if (seconds < 60) return Math.max(1, seconds) + ' s';
  if (seconds < 3600) return Math.round(seconds / 60) + ' min';
  return (seconds / 3600).toFixed(1) + ' h';
}

function looksLikeLink(text) {
  try {
    const url = new URL(text);
    return /^https?:$/.test(url.protocol) && url.hostname.length > 0;
  } catch (e) { return false; }
}

// Resolves to { ok, status, data }. Throws only when the app itself does not answer.
async function ask(path, method = 'GET', data) {
  const options = { method };
  if (method === 'POST') {
    options.headers = { 'Content-Type': 'application/json' };
    options.body = JSON.stringify(data || {});
  }
  const res = await fetch(path, options);
  let json = {};
  try { json = await res.json(); } catch (e) { /* an empty answer */ }
  return { ok: res.ok, status: res.status, data: json };
}

function remember() {
  try {
    if (link) sessionStorage.setItem('paste', JSON.stringify({ link, found, id: job && job.id }));
    else sessionStorage.removeItem('paste');
  } catch (e) { /* private mode: a reload just starts fresh */ }
}

/* ---------- the one frame every state is drawn in ---------- */

function setTitle(text, share) {
  const h1 = $('title');
  h1.hidden = !text;
  if (!text) return;
  const letters = Array.from(text);
  h1.dataset.length = letters.length > 80 ? 'long' : letters.length > 40 ? 'medium' : 'short';
  if (share === undefined) { h1.textContent = text; return; }
  const cut = Math.round(letters.length * share);
  const on = document.createElement('span'), off = document.createElement('span');
  on.className = 'on'; on.textContent = letters.slice(0, cut).join('');
  off.className = 'off'; off.textContent = letters.slice(cut).join('');
  h1.replaceChildren(on, off);
}

function show(state, { hint, big, share, say, sizes, facts = [], actions = [] }) {
  main.dataset.state = state;
  main.dataset.frame = ['empty', 'looking', 'found'].includes(state) ? 'link' : 'title';
  if ($('hint').textContent !== hint) $('hint').textContent = hint;
  setTitle(big, share);

  const progress = $('progress');
  progress.hidden = share === undefined;
  if (share !== undefined) progress.setAttribute('aria-valuenow', Math.round(share * 100));

  $('say').hidden = !say;
  if (say && $('say').dataset.text !== say) {
    // `backticks` mark something to type in the terminal
    $('say').dataset.text = say;
    $('say').replaceChildren(...say.split('`').map((part, i) => {
      if (i % 2 === 0) return document.createTextNode(part);
      const code = document.createElement('code');
      code.textContent = part;
      return code;
    }));
  }
  if (!say) $('say').dataset.text = '';

  $('sizes').hidden = !sizes;
  $('foot').hidden = !facts.length && !actions.length;
  $('facts').replaceChildren(...facts.map(([value, label]) => {
    const div = document.createElement('div'), dt = document.createElement('dt'), dd = document.createElement('dd');
    dt.textContent = label; dd.textContent = value;
    div.append(dt, dd);
    return div;
  }));
  drawActions(actions);
  $('history').hidden = !$('historyList').children.length || !['empty', 'saved'].includes(state);
  document.title = state === 'working' ? Math.round((share || 0) * 100) + '% ' + big
    : state === 'saved' ? 'Saved: ' + big : 'Paste';
}

// Buttons are only rebuilt when they change, so progress ticks never steal focus.
function drawActions(actions) {
  const box = $('actions'), key = actions.map((a) => a.label + !!a.off).join('|');
  if (box.dataset.key === key) {
    actions.forEach((a, i) => { box.children[i].onclick = a.run; });
    return;
  }
  const hadFocus = box.contains(document.activeElement);
  box.dataset.key = key;
  box.replaceChildren(...actions.map((a, i) => {
    const button = document.createElement('button');
    button.type = 'button'; button.textContent = a.label; button.onclick = a.run; button.disabled = !!a.off;
    if (i === 0 && a.main !== false) button.className = 'main';
    return button;
  }));
  if (hadFocus && box.firstChild) box.firstChild.focus();
}

/* ---------- link: empty, looking, found ---------- */

function startOver(keepText) {
  turn++;
  clearTimeout(poll);
  if (job) ask('/jobs/' + job.id, 'DELETE').catch(() => {});
  job = null; found = null; link = ''; best = 0;
  if (!keepText) urlInput.value = '';
  remember();
  show('empty', { hint: 'Video or audio, from almost any site' });
  if (!keepText) urlInput.focus();
}

async function look(text) {
  text = text.trim();
  if (!text) return;
  if (!looksLikeLink(text)) { fail('bad_link'); return; }
  const mine = ++turn;
  clearTimeout(poll);
  link = text; found = null; best = 0;
  urlInput.value = text;
  remember();
  show('looking', { hint: 'Looking it up', actions: [{ label: 'Cancel', main: false, run: () => startOver() }] });
  const slow = setTimeout(() => {
    if (mine === turn) $('hint').textContent = 'Still looking. Some sites take a while to answer.';
  }, 6000);
  try {
    const { ok, data } = await ask('/look', 'POST', { url: text });
    if (mine !== turn) return;
    if (!ok) { fail(data.error); return; }
    found = data;
    remember();
    showFound();
  } catch (e) {
    if (mine === turn) appGone();
  } finally { clearTimeout(slow); }
}

function showFound(hint) {
  const most = Math.max(...found.sizes.map((s) => s.bytes || 0));
  $('sizes').replaceChildren(...found.sizes.map((s) => {
    const button = document.createElement('button');
    button.type = 'button'; button.className = 'size';
    const what = document.createElement('span'); what.className = 'what'; what.textContent = NAMES[s.format];
    const note = document.createElement('small');
    note.textContent = s.format === 'mp3' ? 'MP3, 320 kbps' : s.height ? 'MP4, ' + s.height + 'p' : 'MP4';
    what.append(note);
    const track = document.createElement('span'); track.className = 'track'; track.setAttribute('aria-hidden', 'true');
    if (s.bytes) {
      const bar = document.createElement('span'); bar.className = 'bar';
      bar.style.width = (s.bytes / most * 100) + '%';
      track.append(bar);
    }
    const size = document.createElement('span'); size.className = 'weight' + (s.bytes ? '' : ' unknown');
    size.textContent = s.bytes ? weight(s.bytes) : 'Size not given';
    button.append(what, track, size);
    button.onclick = () => download(s.format);
    return button;
  }));
  show('found', { hint: hint || 'Found it. Pick a size and it starts.', big: found.title, sizes: true });
}

function pickAnother() {
  turn++;
  clearTimeout(poll);
  if (job) ask('/jobs/' + job.id, 'DELETE').catch(() => {});
  job = null; best = 0;
  remember();
  if (found) showFound('Pick another size.'); else look(link);
}

/* ---------- download: working, stopped, saved ---------- */

async function download(format) {
  const mine = ++turn;
  best = 0; moved = { done: -1, at: Date.now() };
  show('working', { hint: 'Starting', big: found.title, share: 0, facts: [['0%', NAMES[format]]] });
  try {
    const { ok, data } = await ask('/jobs', 'POST', { url: link, format });
    if (mine !== turn) { if (ok) ask('/jobs/' + data.id, 'DELETE').catch(() => {}); return; }
    if (!ok) { fail(data.error); return; }
    job = data;
    remember();
    follow(mine);
  } catch (e) { if (mine === turn) appGone(); }
}

async function follow(mine) {
  try {
    const { ok, data } = await ask('/jobs/' + job.id);
    if (mine !== turn) return;
    if (!ok) { job = null; look(link); return; }  // the app was restarted: begin again from the link
    job = data;
  } catch (e) { if (mine === turn) appGone(); return; }

  if (job.state === 'ready') { save(); return; }
  if (job.state === 'stopped') { showStopped(); return; }
  if (job.state === 'error') { fail(job.error); return; }
  showWorking();
  poll = setTimeout(() => follow(mine), 400);
}

function share() {
  if (job && job.total) best = Math.max(best, Math.min(0.99, job.done / job.total));
  return best;
}

function soFar() {
  return job.total ? weight(job.done) + ' of ' + weight(job.total) : weight(job.done) + ' so far';
}

function showWorking() {
  if (job.done !== moved.done) moved = { done: job.done, at: Date.now() };
  const stuck = job.state === 'downloading' && Date.now() - moved.at > 6000;
  const hint = job.stopping ? 'Stopping'
    : job.state === 'starting' ? 'Asking the site for the file'
    : job.state === 'converting' ? (job.format === 'mp3' ? 'Turning it into an MP3' : 'Joining picture and sound')
    : stuck ? 'The site has gone quiet. Still trying.' : 'Downloading';
  const part = share(), facts = [[Math.round(part * 100) + '%', job.done ? soFar() : NAMES[job.format]]];
  if (job.state === 'downloading' && job.eta !== null && !stuck) facts.push([wait(job.eta), 'To go']);
  show('working', {
    hint, big: found.title, share: part, facts,
    actions: [{ label: 'Stop', main: false, run: stop, off: job.stopping }],
  });
}

async function stop() {
  job.stopping = true;
  showWorking();
  try { await ask('/jobs/' + job.id + '/stop', 'POST'); } catch (e) { /* the next look at the job reports it */ }
}

async function carryOn() {
  const mine = ++turn;
  moved = { done: -1, at: Date.now() };
  try {
    const { ok, status, data } = await ask('/jobs/' + job.id + '/resume', 'POST');
    if (mine !== turn) return;
    if (status === 404) { job = null; look(link); return; }
    if (!ok) { fail(data.error); return; }
    job = data;
    showWorking();
    follow(mine);
  } catch (e) { if (mine === turn) appGone(); }
}

function showStopped() {
  show('stopped', {
    hint: 'Stopped', big: found.title, share: share(),
    say: job.done ? 'Your ' + weight(job.done) + ' is kept for an hour, so you can carry on from here.' : 'Nothing had downloaded yet.',
    actions: [{ label: 'Carry on', run: carryOn }, { label: 'Pick another size', run: pickAnother }, { label: 'Paste another', run: () => startOver() }],
  });
}

function sendFile() {
  const a = document.createElement('a');
  a.href = '/jobs/' + job.id + '/file';
  a.download = '';
  document.body.append(a);
  a.click();
  a.remove();
}

function save(quietly) {
  if (!quietly) {
    sendFile();
    const li = document.createElement('li'), name = document.createElement('span'), size = document.createElement('span');
    name.textContent = name.title = job.name; size.textContent = weight(job.size);
    li.append(name, size);
    $('historyList').prepend(li);
  }
  show('saved', {
    hint: 'Saved', big: found.title, share: 1,
    facts: [[weight(job.size), KINDS[job.format]], ['Downloads', 'Where your browser put it']],
    actions: [{ label: 'Paste another', run: () => startOver() }, { label: 'Save it again', run: saveAgain }, { label: 'Pick another size', run: pickAnother }],
  });
}

async function saveAgain() {
  const mine = turn;
  try {
    const { ok } = await ask('/jobs/' + job.id);
    if (mine !== turn) return;
    if (ok) sendFile();
    else { job = null; showFound('That copy was cleared after 10 minutes. Pick a size to get it again.'); }
  } catch (e) { if (mine === turn) appGone(); }
}

/* ---------- when it goes wrong: what happened, what was kept, what to do ---------- */

const PROBLEMS = {
  bad_link: ['That isn’t a full link.', 'It should start with https:// and come straight from the address bar or a Share button.', 'fix'],
  unsupported: ['No video at that link.', 'The page opened, but there was nothing on it to download. Try the link to the video’s own page.', 'fix'],
  playlist: ['That’s a whole playlist.', 'This takes one video at a time. Open the one you want and copy its link.', 'fix'],
  live: ['It’s still live.', 'A live stream has no end to download yet. Try this link again once it’s over.', 'retry'],
  sign_in: ['That one is behind a sign-in.', 'It’s private, or the site wants to know who’s asking. This app never signs in to anything, so only public videos work.', 'fix'],
  gone: ['The video isn’t there any more.', 'The site says it was removed or never existed. Check that the whole link was copied.', 'fix'],
  network: ['Couldn’t reach the site.', 'Check your internet and the start of the link, then try again.', 'retry'],
  busy: ['Two are already downloading.', 'That’s the most this app runs at once. Try again when one of them finishes.', 'retry'],
  disk_full: ['Your disk is full.', 'There’s no room left for this file. Free up some space, or pick a smaller size.', 'retry'],
  no_ffmpeg: ['One piece is missing.', 'This app uses ffmpeg to put picture and sound together. In Terminal, run `brew install ffmpeg`, then restart the app.', 'retry', 'brew install ffmpeg'],
  unknown: ['The site wouldn’t hand it over.', 'Try once more. If every link from this site fails, the site has changed and yt-dlp needs its update. In the app’s folder, run `' + UPDATE + '`, then restart the app.', 'retry', UPDATE],
};

function copyAction(text) {
  return { label: 'Copy the command', run: async (event) => {
    const button = event.currentTarget;
    try { await navigator.clipboard.writeText(text); button.textContent = 'Copied'; }
    catch (e) { button.textContent = 'Select it above to copy'; }
  } };
}

function fail(code) {
  const [big, say, kind, command] = PROBLEMS[code] || PROBLEMS.unknown;
  const kept = job && job.state === 'error' && job.done > 0;
  const actions = [];
  if (kept) actions.push({ label: 'Carry on', run: carryOn });
  else if (kind === 'retry') actions.push({ label: 'Try again', run: () => (job ? carryOn() : found ? showFound() : look(link)) });
  if (kind === 'fix') actions.push({ label: 'Fix the link', run: fixLink });
  if (command) actions.push(copyAction(command));
  if (found && (kept || job)) actions.push({ label: 'Pick another size', run: pickAnother });
  actions.push({ label: 'Paste another', run: () => startOver() });

  // Part-way through, the title stays where it stopped: nothing you had is lost.
  if (kept) {
    const dropped = code === 'network';
    show('failed', {
      hint: dropped ? 'The connection dropped' : big, big: found.title, share: share(), actions,
      say: 'Your ' + weight(job.done) + ' is safe. ' + (dropped ? 'Carry on when you’re back online and it picks up from here.' : say),
    });
    if (code === 'network') addEventListener('online', whenOnline, { once: true });
  } else {
    show('failed', { hint: link || urlInput.value.trim(), big, say, actions });
  }
}

function whenOnline() {
  if (main.dataset.state === 'failed' && job && job.error === 'network') carryOn();
}

function fixLink() {
  const text = link || urlInput.value;
  startOver(true);
  urlInput.value = text;
  urlInput.focus();
  urlInput.select();
}

// The page is open but the program behind it is not. Keep knocking, and pick up when it is back.
function appGone() {
  const mine = ++turn;
  clearTimeout(poll);
  show('failed', {
    hint: 'This page is waiting', big: 'The app has stopped.',
    say: 'The small program behind this page isn’t running. In its folder, run `./run.sh` and this page picks up where it can by itself.',
    actions: [copyAction('./run.sh')],
  });
  const knock = async () => {
    if (mine !== turn) return;
    try {
      await fetch('/', { method: 'HEAD' });
      if (mine !== turn) return;
      if (job) follow(mine); else if (link) look(link); else startOver();
    } catch (e) { poll = setTimeout(knock, 1500); }
  };
  poll = setTimeout(knock, 1500);
}

/* ---------- wiring ---------- */

$('form').addEventListener('submit', (event) => { event.preventDefault(); look(urlInput.value); });

// Pasting is the whole gesture: no button to press after it, and it works anywhere on the page.
document.addEventListener('paste', (event) => {
  const text = (event.clipboardData.getData('text') || '').trim();
  if (!['empty', 'looking', 'found', 'saved'].includes(main.dataset.state) && event.target !== urlInput) return;
  if (!looksLikeLink(text)) return;
  event.preventDefault();
  if (job) startOver();
  look(text);
});

// Editing the link takes you back to a blank page rather than leaving stale sizes under it.
urlInput.addEventListener('input', () => {
  if (main.dataset.state === 'empty') return;
  const text = urlInput.value;
  startOver(true);
  urlInput.value = text;
});

(function wake() {
  let saved = null;
  try { saved = JSON.parse(sessionStorage.getItem('paste')); } catch (e) { /* nothing kept */ }
  if (!saved || !saved.link) return;
  link = saved.link; found = saved.found; urlInput.value = link;
  if (!found) { look(link); return; }
  if (!saved.id) { showFound(); return; }
  const mine = ++turn;
  job = { id: saved.id };
  ask('/jobs/' + saved.id).then(({ ok, data }) => {
    if (mine !== turn) return;
    if (!ok) { job = null; showFound(); return; }
    job = data;
    if (job.state === 'ready' && job.sent) save(true); else follow(mine);
  }).catch(() => { if (mine === turn) appGone(); });
})();
