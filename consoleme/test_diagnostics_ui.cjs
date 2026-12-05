const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const assets = path.join(__dirname, 'plugin/local_consoleme');
const script = fs.readFileSync(path.join(assets, 'diagnostics.js'), 'utf8');
const html = fs.readFileSync(path.join(assets, 'diagnostics.html'), 'utf8');
class Element {
  children = [];
  value = '';
  textContent = '';
  append(...nodes) { this.children.push(...nodes); }
  replaceChildren(...nodes) { this.children = nodes; this.textContent = ''; }
  setAttribute(name, value) { this[name] = value; }
  text() { return [this.textContent, ...this.children.map(e => e.text())].join(' '); }
}

// Replay against the shipped markup IDs and script without a socket or AWS session.
async function replay(resource, rows, stale = false) {
  const elements = new Map([...html.matchAll(/ id="([^"]+)"/g)].map(m => [m[1], new Element()]));
  elements.get('region').value = 'us-west-2';
  const now = Date.now(), start = now - 200000;
  const model = {account:'123456789012', run:'7', runs:['7'], start, active:true, as_of_ms:now,
    evidence_end:now, fresh:!stale, checked:now / 1000, backfilled:now / 1000,
    events:[{phase:'DELETING', at_ms:start, pending:1, total:2}], status:{phase:'DELETING',
      entered:start, progress:start, threshold:125, possibly_stalled:true, pending:1, p95:null, samples:2}};
  const requests = [];
  const document = {getElementById:id => elements.get(id), createElement:() => new Element(),
    createDocumentFragment:() => new Element()};
  vm.runInNewContext(script, {document, location:{search:resource ? '?resource='+encodeURIComponent(resource) : ''},
    URLSearchParams, setInterval:()=>{}, fetch:async path => {
      const url = new URL(path, 'http://localhost');
      requests.push(url);
      const data = url.pathname.endsWith('/history') ? model :
        {rows:rows[url.searchParams.get('source')] || [], coverage:'Queried'};
      return {ok:true, headers:{get:()=>'application/json'}, json:async()=>data};
    }});
  await new Promise(resolve => setImmediate(resolve));
  return {elements, requests};
}
const event = (action, reason) => ({action, reason, id:action, url:'https://example.test',
  at:100, at_ms:100000, run:'7'});

test('recent runs read DynamoDB-backed pages and link to run evidence', async () => {
  const elements = new Map([...html.matchAll(/ id="([^"]+)"/g)].map(m => [m[1], new Element()]));
  const requests = [];
  const document = {getElementById:id => elements.get(id), createElement:() => new Element()};
  vm.runInNewContext(script, {document, location:{search:'?view=recent'}, URLSearchParams,
    fetch:async path => {
      const url = new URL(path, 'http://localhost');
      requests.push(url.pathname + url.search);
      const data = url.searchParams.get('before') ?
        {runs:[{run:'6', started_at:null}], before:null, audit_error:'AccessDenied'} :
        {runs:[{run:'7', started_at:7000}], before:'7'};
      return {ok:true, headers:{get:()=>'application/json'}, json:async()=>data};
    }});
  await new Promise(resolve => setImmediate(resolve));
  await elements.get('olderRuns').onclick();
  const rows = elements.get('recentRows').children;
  assert.deepEqual(rows.map(row => row.children[0].children[0].href), ['?run=7', '?run=6']);
  assert.deepEqual(requests, ['/api/v2/glider/recent-runs?before=', '/api/v2/glider/recent-runs?before=7']);
  assert.equal(elements.get('olderRuns').hidden, true);
  assert.match(rows[1].text(), /Start time unavailable/);
  assert.match(elements.get('recentStatus').text(), /Audit unavailable/);
});

test('run cleanup shows stalled, elapsed and stale states', async () => {
  const {elements, requests} = await replay('', {});
  assert.match(elements.get('phase').text(), /Possibly stalled/);
  assert.match(elements.get('elapsed').text(), /Last progress/);
  assert.deepEqual(requests.slice(1).map(r=>r.searchParams.get('source')), ['logs','cloudtrail']);
  const stale = await replay('', {}, true);
  assert.match(stale.elements.get('phase').text(), /Data stale/);
  assert.doesNotMatch(stale.elements.get('phase').text(), /Possibly stalled/);
});

for (const [resource, source, action, reason] of [
  ['arn:aws:iam::123456789012:role/operator','cloudtrail','AssumeRole','AccessDenied'],
  ['arn:aws:lambda:us-west-2:123456789012:function:cloud-glider-sandbox-bootstrap','logs','Lambda execution','Timeout'],
  ['arn:aws:cloudformation:us-west-2:123456789012:stack/cloud-glider-sandbox-bootstrap/abcd','stack','Seed · CREATE_FAILED','Launch failed']
]) {
  test('resource lookup renders ' + source + ' evidence', async () => {
    const {elements, requests} = await replay(resource, {[source]:[event(action, reason)]});
    assert(requests.some(r => r.searchParams.get('source') === source && r.searchParams.get('resource') === resource));
    assert(elements.get('sources').text().includes(reason));
    assert(elements.get('sources').text().includes('Run 7'));
    if (source === 'stack') assert.match(elements.get('sources').text(), /Earliest resource failure/);
  });
}
