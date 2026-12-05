'use strict';

const el = id => document.getElementById(id);
const fmt = ms => new Date(ms).toISOString().replace('T', ' ').replace('Z', ' UTC');
const status = el('errorStatus');
const more = el('moreErrors');
const older = el('olderErrors');
const newest = el('newestErrors');
const entries = new Map();
let end = '';
let start;
let cursor = '';

function link(text, url) {
  const a = document.createElement('a');
  a.href = url;
  a.textContent = text;
  return a;
}

function render() {
  const fragment = document.createDocumentFragment();
  const ordered = [...entries.values()].sort((a, b) => b.at_ms - a.at_ms);
  for (const entry of ordered) {
    const row = document.createElement('tr');
    row.insertCell().textContent = fmt(entry.at_ms);
    row.insertCell().textContent = entry.reason;
    const run = row.insertCell();
    if (entry.run)
      run.append(link('Run ' + entry.run, '/glider/runs?run=' + encodeURIComponent(entry.run)));
    else
      run.textContent = 'Unassigned';
    const evidence = row.insertCell();
    evidence.append(link(entry.source === 'DynamoDB' ? 'Recorded run failure' : 'CloudWatch log', entry.url));
    if (entry.request) {
      const request = document.createElement('small');
      request.textContent = ' Request ' + entry.request;
      evidence.append(request);
    }
    fragment.append(row);
  }
  el('errorRows').replaceChildren(fragment);
}

async function loadPage() {
  newest.disabled = older.disabled = more.disabled = true;
  status.textContent = 'Reading archived and current evidence…';
  try {
    const args = new URLSearchParams();
    if (end) args.set('to', end);
    if (cursor) args.set('cursor', cursor);
    const query = args.size ? '?' + args : '';
    const response = await fetch('/api/v2/glider/recent-errors' + query, {cache: 'no-store'});
    if (!response.headers.get('content-type')?.includes('json'))
      throw Error('Sign in to ConsoleMe to access diagnostics');
    const data = await response.json();
    if (!response.ok) throw Error(data.error || data.message || 'Request failed');
    end = data.to;
    start = data.from;
    cursor = data.cursor || '';
    el('errorWindow').textContent = fmt(data.from) + ' – ' + fmt(data.to);
    for (const row of data.rows) entries.set(row.id, row);
    render();
    status.textContent = entries.size ? entries.size + ' recorded errors' :
        cursor ? 'No matches on the loaded pages' : 'No archived errors in this window; coverage may be incomplete.';
    more.textContent = 'Load more events';
    if (data.source_error) status.textContent += ' · AWS unavailable: ' + data.source_error + ' · showing archived evidence';
    if (data.collecting) status.textContent += ' · collection continuing';
    more.hidden = !cursor && !data.collecting;
  } catch (err) {
    status.textContent = 'CloudWatch Logs unavailable · ' + err.message;
    more.textContent = 'Retry';
    more.hidden = false;
  } finally {
    newest.disabled = more.disabled = false;
    older.disabled = !end;
  }
}

function openWindow(nextEnd) {
  cursor = '';
  end = nextEnd;
  entries.clear();
  el('errorWindow').textContent = '';
  render();
  loadPage();
}

more.onclick = loadPage;
newest.onclick = () => openWindow('');
older.onclick = () => openWindow(start);
loadPage();
