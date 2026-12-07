/* Deterministic runtime checks of the recovered UI, without AWS or browser credentials. */
const fs=require('fs'),vm=require('vm'),assert=require('assert');
const elements=new Map(),timers=[];
function element(id){if(!elements.has(id))elements.set(id,{id,children:[],value:'1',textContent:'',innerHTML:'',dataset:{},style:{},classList:{toggle(){},add(){}},addEventListener(){},append(child){child.remove();child.parent=this;this.children.push(child);},insertBefore(child,before){child.remove();child.parent=this;const index=this.children.indexOf(before);this.children.splice(index<0?this.children.length:index,0,child);},remove(){if(this.parent){this.parent.children.splice(this.parent.children.indexOf(this),1);this.parent=null;}},replaceChildren(){for(const child of [...this.children])child.remove();},setAttribute(){},click(){return this.onclick?.();}});return elements.get(id);}
function timingValues(id){return element(id).children.slice(1).map(cell=>cell.textContent);}
for(const id of ['creationTiming','generationTiming']){
 for(let column=0;column<5;column++)element(id).append(element(id+column));
}
const context={console,Map,Set,Date,Number,String,Math,Array,JSON,Error,URL,Blob,performance:{now:()=>0},location:{href:'http://127.0.0.1:8000/',origin:'http://127.0.0.1:8000'},
 document:{getElementById:element,createElement:()=>element('made'+Math.random()),createDocumentFragment:()=>({append(){}}),querySelectorAll:()=>[],documentElement:{style:{setProperty(){}}}},
 EventSource:class {close(){this.closed=true;}},setInterval:(fn,ms)=>timers.push({fn,ms}),
 fetch:async()=>({ok:true,json:async()=>({state:'connected',tables:{t:'snapshot polling'},warnings:[]})})};
vm.createContext(context);vm.runInContext(fs.readFileSync('observer/static/app.js','utf8'),context);
const run=s=>vm.runInContext(s,context);
(async()=>{
 run("changeMode('simulation');playing=false;time=45;rebuild();render()");
 assert.equal(run('items.size'),7,'simulation generations');
 assert.equal(run("items.get('sim-g0-000').state"),'TERMINATED');
 run("pinned='sim-g2-003';render()");
 assert.equal(run('lineage(pinned).size'),3,'pinned ancestry');
 run('time=200;rebuild();render()');
 assert.equal(run('items.size'),255,'bounded fan-out');
 assert.equal(run("[...items.values()].filter(e=>e.state!=='TERMINATED').length"),128);
 run("pinned='sim-g7-127';inspect(pinned)");
 assert(element('inspector').innerHTML.includes('Ancestor median'),'ancestor timing');
 run('time=14;rebuild();render()');
 assert.equal(run('items.size'),1,'replay rewind');
 assert.equal(run("items.get('sim-g0-000').state"),'READY');
 run('apply(events[0])');assert.equal(run('items.size'),1,'dedup');
 run("changeMode('replay')");
 const sample=[{event_id:'1',timestamp:'2026-10-03T00:00:00Z',instance_id:'fixture-a',generation:0,state:'BOOTING'},{event_id:'2',timestamp:'2026-10-03T00:00:13Z',instance_id:'fixture-a',generation:0,state:'READY'}];
 element('import').files=[];
 await element('import').onchange({target:{files:[{name:'fixture.jsonl',size:100,text:async()=>sample.map(x=>JSON.stringify(x)).join('\n')}]}});
 assert(element('notice').textContent.includes('Loaded 2 events'),'JSONL import: '+element('notice').textContent);
 run("changeMode('live');$('connect').click();stream.onopen();$('disconnect').click()");
 await timers.find(t=>t.ms===3000).fn();
 assert.equal(element('source').textContent,'LIVE · DISCONNECTED','disconnect must not report connected backend as connected feed');
 run("$('connect').click();stream.onmessage({data:JSON.stringify({instances:[]})})");
 assert.equal(run('items.size'),0,'empty snapshot resets state');
 const node={...sample[1],created_at:sample[0].timestamp,ready_at:sample[1].timestamp,history:sample.map(e=>({state:e.state,timestamp:e.timestamp}))};
 context.snapshot=JSON.stringify({instances:[node]});run('stream.onmessage({data:snapshot})');
 assert.equal(run("items.get('fixture-a').created_at"),sample[0].timestamp,'reconnect lifetime');
 assert.equal(run("items.get('fixture-a').history.length"),2,'reconnect history');
 run('stream.onerror()');await timers.find(t=>t.ms===3000).fn();
 assert.equal(element('source').textContent,'LIVE · RECONNECTING','backend status cannot mask SSE reconnect');
 run("items.clear();apply({instance_id:'11:a',request_id:'11',generation:0,state:'TERMINATED',timestamp:'2026-10-03T00:00:10Z',created_at:'2026-10-03T00:00:00Z',terminated_at:'2026-10-03T00:00:10Z'})");
 assert.equal(run('runDuration([...items.values()]).elapsed'),0,'a single launch has zero launch span');
 assert.equal(run("items.get('11:a').terminated_at"),'2026-10-03T00:00:10Z','preserve termination snapshot clock');
 assert.equal(run('runDuration([...items.values()]).completed'),true);
 assert.equal(run("runKey(items.get('11:a'))"),'11','run identity grouping');
 run("apply({instance_id:'12:a',request_id:'12',generation:0,state:'READY',timestamp:'2026-10-03T00:00:20Z'});render()");
 const picker=element('runSelect'),originalOptions=[...picker.children];
 for(let n=0;n<20;n++)run('render()');
 assert.deepEqual(picker.children,originalOptions,'refresh preserves native menu options');
 picker.value='11';picker.onchange();
 assert.equal(run('selectedRun'),'11','older run selected');
 for(let n=0;n<20;n++)run('render()');
 assert.equal(picker.value,'11','refresh preserves selected run');
 assert(element('runSummary').textContent.includes('0 active'),'selected run metrics');
 picker.value='12';picker.onchange();
 assert.equal(run('selectedRun'),'12','switch back to latest run');
 assert(element('runSummary').textContent.includes('1 active'),'latest run metrics');
 // Feed snapshots include timestamps for completed instances and may have gaps.
 const at=seconds=>new Date(Date.UTC(2026,9,3,0,0,seconds)).toISOString();
 const timed=(id,generation,created,ready,parent_id)=>({
   instance_id:'12:'+id,request_id:'12',generation,parent_id,
   timestamp:at(40),state:ready===undefined?'BOOTING':'TERMINATED',
   created_at:at(created),ready_at:ready===undefined?undefined:at(ready)
 });
 context.timingFeed=JSON.stringify({instances:[
   {instance_id:'11:a',request_id:'11',generation:1,state:'READY',timestamp:at(8)},
   timed('root',0,0,10),
   timed('left',1,12,22,'12:root'),
   timed('right',1,14,34,'12:root'),
   timed('pending',2,36,undefined,'12:left'),
   timed('reversed',2,30,20,'12:left'),
   timed('other-run-parent',2,18,28,'11:a'),
   {instance_id:'12:ready-only',request_id:'12',generation:2,state:'READY',timestamp:at(40)}
 ]});
 run("$('connect').click();stream.onmessage({data:timingFeed})");
 assert.deepEqual(timingValues('creationTiming'),['10.0s','10.0s','18.5s','4']);
 assert.deepEqual(timingValues('generationTiming'),['18.0s','12.6s','23.4s','2']);
 assert.equal(element('clock').textContent,'36.0s','launch span ends at the last launch in the highest generation');
 run("apply({instance_id:'12:pending',state:'TERMINATED',timestamp:'2026-10-03T00:03:00Z'});render()");
 assert.equal(element('clock').textContent,'36.0s','termination leaves the launch span fixed');

 picker.value='11';picker.onchange();
 assert.deepEqual(timingValues('creationTiming'),['—','—','—','0'],'missing run clears timing');
 assert.deepEqual(timingValues('generationTiming'),['—','—','—','0'],'no ready parent/child pair');
 // Exercise automatic selection through the real SSE handler, including reconnect snapshots.
 const liveNode=(id,state='READY')=>({event_id:'run-'+id,instance_id:id+':node',request_id:id,
   generation:0,state,timestamp:'2026-10-03T00:00:20Z'});
 const send=data=>{context.feedData=JSON.stringify(data);run('stream.onmessage({data:feedData})');};
 run("changeMode('live');$('connect').click()");
 send({instances:[liveNode('9','TERMINATED'),liveNode('10')]});
 assert.equal(picker.value,'10','initial snapshot selects numerically newest run');
 picker.value='9';picker.onchange();run("pinned='9:node';hover='9:node'");
 send({...liveNode('10'),event_id:'run-10-heartbeat'});
 assert.equal(picker.value,'9','ordinary live updates preserve manual history selection');
 send(liveNode('8','TERMINATED'));
 assert.equal(picker.value,'9','late older run does not steal selection');
 send(liveNode('11','BOOTING'));
 assert.equal(picker.value,'11','new live propagation run becomes selected');
 assert.equal(run('pinned'),null,'new run clears stale pinned inspector');
 assert.equal(run('hover'),null,'new run clears stale hover');
 assert(element('runSummary').textContent.includes('1 active'),'new run metrics are displayed');
 picker.value='9';picker.onchange();
 send({instances:[liveNode('9','TERMINATED'),liveNode('10'),liveNode('11','BOOTING')]});
 assert.equal(picker.value,'9','reconnect with known runs preserves history selection');
 send({instances:[liveNode('9','TERMINATED'),liveNode('10'),liveNode('11'),liveNode('12')]});
 assert.equal(picker.value,'12','reconnect discovers and selects a missed new run');
 picker.value='9';picker.onchange();
 send({...liveNode('12'),event_id:'run-12-ready'});
 assert.equal(picker.value,'9','same-run state changes do not override selection');
 // Replay can encounter a newer run without following it automatically.
 context.queuedLiveMessage=run('stream.onmessage');
 run("changeMode('replay');events=[...items.values()];base=Date.parse(events[0].timestamp);time=100;rebuild();render()");
 picker.value='9';picker.onchange();
 run("apply({instance_id:'13:node',request_id:'13',generation:0,state:'READY',timestamp:'2026-10-03T00:00:30Z'});render()");
 assert.equal(picker.value,'9','replay preserves manual selection when another run appears');
 context.feedData=JSON.stringify(liveNode('14'));run('queuedLiveMessage({data:feedData})');
 assert.equal(run("items.has('14:node')"),false,'queued SSE callback cannot replace replay');
 run("changeMode('live');$('connect').click()");
 send({instances:[liveNode('10')]});
 assert.equal(picker.value,'10','entering Live resets the previous feed run watermark');
 console.log('PASS: simulation, bounded fan-out, pinned lineage, ancestor and run timing, replay rewind, deduplication, JSONL import, disconnect state, SSE snapshot replacement, automatic live run selection');
})().catch(e=>{console.error(e);process.exitCode=1;});
