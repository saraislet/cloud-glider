const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const assets = path.join(__dirname, 'plugin/local_consoleme');
const script = fs.readFileSync(path.join(assets, 'recent_errors.js'), 'utf8');
const html = fs.readFileSync(path.join(assets, 'recent_errors.html'), 'utf8');

class Element {
  children = [];
  textContent = '';
  append(...children) { this.children.push(...children); }
  replaceChildren(...children) { this.children = children; }
  insertCell() {
    const cell = new Element();
    this.append(cell);
    return cell;
  }
}

test('latest bootstrap errors page CloudWatch results and retain the window', async () => {
  const elements = new Map([...html.matchAll(/ id="([^"]+)"/g)].map(m => [m[1], new Element()]));
  const end = 1_798_000_000_000, hour = 3_600_000, requests = [];
  const document = {getElementById:id => elements.get(id), createElement:() => new Element(),
    createDocumentFragment:() => new Element()};
  vm.runInNewContext(script, {document, URLSearchParams, fetch:async path => {
    const url = new URL(path, 'http://localhost');
    const token = url.searchParams.get('cursor');
    requests.push(url.pathname + url.search);
    const to = Number(url.searchParams.get('to')) || end;
    const data = {from:to - hour, to, cursor:token || to !== end ? null : 'page-2',
      rows:to !== end ? [] : [{at_ms:end - (token ? 1 : 2), reason:'RuntimeError', run:token ? '42' : null,
        id:token || 'first', url:'https://example.test'}]};
    return {ok:true, headers:{get:()=>'application/json'}, json:async()=>data};
  }});
  await new Promise(resolve => setImmediate(resolve));
  const rendered = () => elements.get('errorRows').children[0].children;
  assert.equal(rendered()[0].children[2].textContent, 'Unassigned');
  await elements.get('moreErrors').onclick();
  assert.equal(rendered()[0].children[2].children[0].href, '/glider/runs?run=42');
  assert.equal(rendered()[1].children[2].textContent, 'Unassigned');
  elements.get('olderErrors').onclick();
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(requests, ['/api/v2/glider/recent-errors', '/api/v2/glider/recent-errors?to=' + end + '&cursor=page-2',
    '/api/v2/glider/recent-errors?to=' + (end - hour)]);
  assert.match(elements.get('errorStatus').textContent, /No archived errors/);
});

test('archived DynamoDB errors remain visible during an AWS outage', async () => {
  const elements = new Map([...html.matchAll(/ id="([^"]+)"/g)].map(m => [m[1], new Element()]));
  const document = {getElementById:id => elements.get(id), createElement:() => new Element(),
    createDocumentFragment:() => new Element()};
  vm.runInNewContext(script, {document, URLSearchParams, fetch:async () => ({
    ok:true, headers:{get:()=>'application/json'}, json:async()=>({
      from:1000, to:3601000, cursor:null, source_error:'ExpiredToken',
      rows:[{id:'stored',at_ms:2000,reason:'Cleanup failed',run:'37',source:'DynamoDB',url:'/glider/runs?run=37'}]
    })
  })});
  await new Promise(resolve => setImmediate(resolve));
  const row = elements.get('errorRows').children[0].children[0];
  assert.equal(row.children[1].textContent, 'Cleanup failed');
  assert.equal(row.children[3].children[0].textContent, 'Recorded run failure');
  assert.match(elements.get('errorStatus').textContent, /AWS unavailable: ExpiredToken.*showing archived evidence/);
});
