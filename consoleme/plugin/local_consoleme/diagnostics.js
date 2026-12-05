
'use strict';
const el = id => document.getElementById(id);
const fmt = ms => new Date(ms).toISOString().replace('T', ' ').replace('Z', ' UTC');
function duration(ms) {
  const s = Math.max(0, Math.floor(ms / 1000));
  if (s < 60) return s + 's';
  if (s < 3600) return Math.floor(s / 60) + 'm ' + s % 60 + 's';
  return Math.floor(s / 3600) + 'h ' + Math.floor(s % 3600 / 60) + 'm';
}
function node(tag, value) {
  const n = document.createElement(tag);
  if (value !== undefined) n.textContent = value;
  return n;
}
function link(text, url) {
  const a = node('a', text);
  a.href = url;
  return a;
}
function query() {
  return new URLSearchParams(location.search);
}
function route(params) {
  location.search = new URLSearchParams(params);
}
async function api(path, args) {
  const response =
      await fetch('/api/v2/glider/' + path + '?' + new URLSearchParams(args), {cache: 'no-store'});
  if (!response.headers.get('content-type')?.includes('json'))
    throw Error('Sign in to ConsoleMe to access diagnostics');
  const json = await response.json();
  if (!response.ok) throw Error(json.error || json.message || 'Request failed');
  return json;
}
let model = null, inspected = false, loading = false, serial = 0;
const labels = {
  OBSERVED: 'Run observed',
  STARTED: 'Start accepted',
  REJECTED: 'Command rejected',
  SUBMITTED: 'Bootstrap submitted',
  STOPPED: 'Stop accepted',
  QUIESCING: 'Cleanup requested',
  DELETING: 'Deleting instances',
  VERIFYING: 'Verifying cleanup',
  COMPLETE: 'Cleanup verified',
  FAILED: 'Failure recorded',
  RETRY_SCHEDULED: 'Retry scheduled',
  RETRY_STARTED: 'Retry started',
  TERMINATED: 'Termination confirmed',
  TERMINATION_REQUESTED: 'Termination accepted by EC2',
  RESIDUAL_VOLUME: 'Residual volume found'
};
function logs(e) {
  const encode = s => encodeURIComponent(encodeURIComponent(s)).replace(/%/g, '$');
  return 'https://us-west-2.console.aws.amazon.com/cloudwatch/home?region=us-west-2#logsV2:log-groups/log-group/' +
      encode('/aws/lambda/cloud-glider-sandbox-bootstrap') + '/log-events/' + encode(e.stream);
}
function render(m) {
  model = m;
  el('recentRuns').replaceChildren(...m.runs.slice(0, 10).map(r => link('Run ' + r, '?run=' + r)));
  el('recent').replaceChildren(...m.runs.map(r => {
    const o = node('option');
    o.value = r;
    return o;
  }));
  el('runTitle').textContent = m.run ? 'Run ' + m.run : 'Run history';
  const fragment = document.createDocumentFragment();
  for (const e of m.events.slice().reverse()) {
    const tr = node('tr'), at = node('td', fmt(e.at_ms)),
          detail = node('td', labels[e.phase] || e.phase), source = node('td');
    const parts = [
      e.operation, e.code, e.reason, e.instance, e.volume, e.attempt ? 'Attempt ' + e.attempt : '',
      e.sequence ? 'Retry ' + e.sequence : '',
      e.pending !== undefined ? e.pending + ' of ' + e.total + ' pending' : '',
      e.retry_at ? 'Due ' + fmt(e.retry_at * 1000) : ''
    ].filter(Boolean);
    if (parts.length) detail.append(node('div', parts.join(' · ')));
    const stateSources = {control: 'DynamoDB · active command', current: 'DynamoDB · current owner',
                          bootstrap: 'DynamoDB · bootstrap request', cleanup: 'DynamoDB · cleanup target',
                          cleanup_complete: 'DynamoDB · completed cleanup', generation: 'DynamoDB · generation activity'};
    source.append(e.source === 'evidence_archive' || e.source === 'observer_archive' ? node('span', 'Archived evidence · ' + (e.evidence_id || e.source)) : e.stream ? link('Bootstrap log', logs(e)) : node('span', stateSources[e.ddb_source] || 'DynamoDB audit'));
    if (e.invocation || e.aws_request) {
      const d = node('details');
      d.append(
          node('summary', 'Request IDs'),
          node('small', [e.invocation, e.aws_request].filter(Boolean).join(' · ')));
      source.append(d);
    }
    tr.append(at, detail, source);
    fragment.append(tr);
  }
  el('events').replaceChildren(fragment);
  if (!m.events.length)
    el('phase').textContent = m.error || !m.backfilled ? 'History unavailable or incomplete' :
                                                         'No mirrored records for this run';
  tick();
}
function tick() {
  if (!model) return;
  const m = model, now = Date.now(), s = m.status, fresh = m.fresh && now - m.checked * 1000 <= 15000;
  const d = m.discovery || {};
  const sources = [['State', d.state_error], ['Generation snapshot', d.generation_error],
                   ['Generation stream', d.stream_error]].filter(([, error]) => error);
  el('sync').textContent = (d.state_checked ? 'DynamoDB state checked ' + duration(now - d.state_checked * 1000) + ' ago · ' : '') +
      (m.checked ? 'Audit checked ' + duration(now - m.checked * 1000) + ' ago' :
                                        'Audit history has not completed its first sync') +
      (m.error ? ' · Audit unavailable (' + m.error + ')' : '') +
      (m.backfilled ? ' · Full audit sync ' + fmt(m.backfilled * 1000) : '') +
      (m.legacy_error ? ' · Historical logs unavailable (' + m.legacy_error + ')' : '') +
      sources.map(([name, error]) => ' · ' + name + ' unavailable (' + error + ')').join('') +
      (d.stream_gap ? ' · Generation stream history has a gap' : '');
  if (!m.events.length) {
    el('elapsed').textContent = '';
    el('benchmark').textContent = '';
    return;
  }
  const active = s.threshold !== undefined && m.active, last = m.events[m.events.length - 1];
  const warning = active && fresh && s.possibly_stalled;
  el('phase').className = warning ? 'warn' : '';
  el('phase').textContent = [
    warning ? 'Possibly stalled' : '', labels[s.phase || last.phase] || last.phase,
    active && !fresh ? 'Data stale' : ''
  ].filter(Boolean).join(' · ');
  const bits = [];
  if (active) {
    bits.push(
        'Last progress ' + duration(now - s.progress) + ' ago', 'In phase ' + duration(now - s.entered));
    if (s.pending !== null) bits.push(s.pending + ' pending');
    if (s.retry_at) {
      const delta = s.retry_at * 1000 - now;
      bits.push(
          delta >= 0 ? 'Retry due in ' + duration(delta) :
                       (fresh ? 'Retry overdue by ' : 'Last known retry due ') + duration(-delta) +
                  (fresh ? '' : ' ago'));
    }
  }
  if (m.start && (m.active || m.end || s.phase === 'COMPLETE')) {
    bits.push(
        'Run elapsed ' + duration(((s.phase === 'COMPLETE' ? s.progress : m.end) || now) - m.start));
  } else
    bits.push(m.start ? 'Partial history · next run boundary unavailable' : 'Partial history · accepted start time unavailable');
  el('elapsed').textContent = bits.join(' · ');
  el('benchmark').textContent = active ?
      (s.p95 === null ?
           'Provisional threshold ' + duration(s.threshold * 1000) + ' · ' + s.samples +
               ' comparable completed runs' :
           'p95 gap ' + duration(s.p95 * 1000) + ' across ' + s.samples + ' comparable completed runs') :
      '';
}
async function load() {
  if (loading) return;
  loading = true;
  try {
    const m = await api('history', {run: query().get('run') || ''});
    render(m);
    if (!inspected) {
      inspected = true;
      if (el('resource').value || m.start) inspect(!el('resource').value);
    }
  } catch (err) {
    el('sync').textContent = err.message;
  } finally {
    loading = false;
  }
}
function inspect(byRun, from, to) {
  const generation = ++serial, box = el('sources');
  box.replaceChildren();
  let arn = byRun ? '' : el('resource').value.trim(), end = to ?? model?.as_of_ms ?? Date.now(),
      start = from ?? (end - 86400000);
  if (byRun) {
    if (!model?.start || !model.evidence_end) {
      el('window').textContent = 'Run window unavailable until its boundaries are verified.';
      return;
    }
    if (from === undefined) {
      start = model.start;
      end = Math.min(model.evidence_end, end, start + 86400000);
    }
  } else if (!arn) {
    el('window').textContent = 'Enter a resource ARN.';
    return;
  }
  el('window').textContent = fmt(start) + ' – ' + fmt(end);
  if (!byRun || start > model.start) {
    const prev = node('button', 'Previous 24 hours');
    prev.onclick = () => inspect(byRun, Math.max(byRun ? model.start : 0, start - 86400000), start);
    box.append(prev);
  }
  const upper = byRun ? model.evidence_end : (model?.as_of_ms ?? Date.now());
  if (end < upper) {
    const next = node('button', 'Next 24 hours');
    next.onclick = () => inspect(byRun, end, Math.min(upper, end + 86400000));
    box.append(next);
  }
  const sources = ['cloudtrail'];
  if (byRun || arn.includes(':function:')) sources.unshift('logs');
  if (arn.includes(':stack/')) sources.unshift('stack');
  for (const source of sources) {
    const div = node('div'), status = node('small'), list = node('ul'),
          more = node('button', 'Load more events');
    div.append(
        node('h3', ({
               cloudtrail: 'CloudTrail management errors',
               logs: 'Lambda execution errors',
               stack: 'CloudFormation stack events'
             })[source]),
        status, list, more);
    box.append(div);
    let cursor = '', count = 0, earliestFailure;
    const seen = new Set();
    const resource = (byRun && source === 'logs') ?
        'arn:aws:lambda:us-west-2:' + model.account + ':function:cloud-glider-sandbox-bootstrap' :
        arn;
    const args = {
      source,
      resource,
      from: start,
      to: end,
      region: source === 'cloudtrail' ? el('region').value : 'us-west-2'
    };
    async function page() {
      more.disabled = true;
      status.textContent = 'Reading AWS evidence…';
      try {
        const data = await api('evidence', {...args, cursor});
        if (generation !== serial) return;
        for (const e of data.rows) {
          if (seen.has(e.id)) continue;
          seen.add(e.id);
          const li = node('li');
          li.append(
              link(e.action, e.url),
              node('span', ' · ' + e.reason + ' · ' + fmt(e.at_ms || e.at * 1000)));
          if (e.actor || e.request || e.target || e.relation)
            li.append(
                node('div', [e.relation, e.actor, e.target, e.request].filter(Boolean).join(' · ')));
          if (source === 'stack' && /_FAILED$/.test(e.action) && !/cancel(?:l)?ed/i.test(e.reason) &&
              (!earliestFailure || e.at_ms < earliestFailure.at_ms)) earliestFailure = e;
          for (const target of (e.target || '').split(', ')) {
            if (/^arn:aws:(iam::[0-9]+:role\/|lambda:[^:]+:[0-9]+:function:cloud-glider-sandbox-|cloudformation:[^:]+:[0-9]+:stack\/cloud-glider-sandbox-)/.test(target))
              li.append(link('Inspect ' + target, '?resource=' + encodeURIComponent(target)));
          }
          if (e.run) li.append(link('Run ' + e.run, '?run=' + e.run));
          list.append(li);
          count++;
        }
        cursor = data.cursor || '';
        status.textContent =
            data.coverage + ' · ' + count + ' matches' + (cursor ? ' · More records available' : '');
        if (earliestFailure)
          status.textContent += ' · Earliest resource failure on loaded pages: ' + earliestFailure.action;
        more.textContent = 'Load more events';
        more.hidden = !cursor;
      } catch (err) {
        status.textContent = 'Source unavailable · ' + err.message;
        more.hidden = false;
        more.textContent = 'Retry';
      } finally {
        more.disabled = false;
      }
    }
    more.onclick = page;
    page();
  }
}
el('live').ontoggle = async () => {
  if (!el('live').open) return;
  const target = el('state');
  target.textContent = 'Reading DynamoDB…';
  try {
    const result = await api('state', {});
    target.replaceChildren(...Object.entries(result.state).map(([name, values]) => {
      const box = node('div');
      box.append(node('h3', name));
      for (const [key, value] of Object.entries(values)) box.append(node('div', key + ' · ' + value));
      return box;
    }));
  } catch (err) {
    target.textContent = 'Source unavailable · ' + err.message;
  }
};
el('search').onsubmit = e => {
  e.preventDefault();
  route({run: el('run').value});
};
el('latest').onclick = () => route({});
el('inspect').onsubmit = e => {
  e.preventDefault();
  inspect(false);
};
el('runEvidence').onclick = () => inspect(true);
el('region').onchange = () => inspect(!el('resource').value);
function showRecentRuns() {
  el('diagnosticsView').hidden = true;
  el('recentView').hidden = false;
  el('recentLink').setAttribute('aria-current', 'page');
  const status = el('recentStatus'), rows = el('recentRows'), more = el('olderRuns');
  let before = '', count = 0;
  async function loadPage() {
    more.disabled = true;
    status.textContent = 'Reading recent runs…';
    try {
      const data = await api('recent-runs', {before});
      for (const run of data.runs) {
        const row = node('tr'), name = node('td');
        name.append(link('Run ' + run.run, '?run=' + encodeURIComponent(run.run)));
        row.append(name, node('td', run.started_at ? fmt(run.started_at) : 'Start time unavailable'),
                   node('td', run.completed_at ? fmt(run.completed_at) : '—'));
        rows.append(row);
      }
      count += data.runs.length;
      before = data.before || '';
      const notes = [];
      if (!data.state_checked && !data.state_error) notes.push('State snapshot pending');
      for (const [name, error] of [['State', data.state_error], ['Generation snapshot', data.generation_error],
                                    ['Generation stream', data.stream_error], ['Audit', data.audit_error]]) {
        if (error) notes.push(name + ' unavailable (' + error + ')');
      }
      if (data.stream_gap) notes.push('Generation stream history has a gap');
      status.textContent = [count ? count + ' recorded runs' : 'No runs available yet', ...notes].join(' · ');
      more.textContent = 'Load older runs';
      more.hidden = !before;
    } catch (err) {
      status.textContent = 'DynamoDB run history unavailable · ' + err.message;
      more.textContent = 'Retry';
      more.hidden = false;
    } finally {
      more.disabled = false;
    }
  }
  more.onclick = loadPage;
  loadPage();
}
if (query().get('view') === 'recent') {
  showRecentRuns();
} else {
  el('run').value = query().get('run') || '';
  el('resource').value = query().get('resource') || '';
  load();
  setInterval(() => {
    if (!document.hidden) load();
  }, 5000);
  setInterval(tick, 1000);
}
