'use strict';
const $=id=>document.getElementById(id), shapes={CREATING:'○',BOOTING:'◐',READY:'●',REPRODUCING:'◆',WAITING:'◇',DRAINING:'▾',TERMINATED:'·',ERROR:'!',EMERGENCY_HOLD:'!'};
let feedState='disconnected',selectedRun=null,newestLiveRun=null;
let mode='simulation',playing=true,time=0,last=performance.now(),events=[],items=new Map(),cursor=0,pinned=null,hover=null,stream=null,seen=new Set(),base=Date.now();
const esc=s=>String(s??'—').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const secs=n=>Number.isFinite(n)?`${Math.max(0,n/1000).toFixed(1)}s`:'—';
function synthetic(){base=Date.now();let out=[];for(let g=0;g<8;g++)for(let k=0;k<2**g;k++){let born=g*22+(k%3)*.2,id=`sim-g${g}-${String(k).padStart(3,'0')}`,parent=g?`sim-g${g-1}-${String(Math.floor(k/2)).padStart(3,'0')}`:null,children=g<7?[0,1].map(n=>`sim-g${g+1}-${String(k*2+n).padStart(3,'0')}`):[];for(const [state,offset] of [['CREATING',0],['BOOTING',3],['READY',13],...(g<7?[['REPRODUCING',18],['WAITING',22],['DRAINING',36],['TERMINATED',38]]:[])])out.push({event_id:`${id}-${state}`,timestamp:new Date(base+(born+offset)*1000).toISOString(),instance_id:id,generation:g,parent_id:parent,child_ids:children,cleanup_owner_id:children[0],state,region:'us-west-2',ec2_state:state==='TERMINATED'?'terminated':state==='CREATING'?'pending':'running'});for(let h=3;h<(g<7?38:70);h+=5)out.push({event_id:`${id}-hb-${h}`,timestamp:new Date(base+(born+h)*1000).toISOString(),instance_id:id,generation:g,heartbeat_at:new Date(base+(born+h)*1000).toISOString()});}return out.sort((a,b)=>Date.parse(a.timestamp)-Date.parse(b.timestamp));}
function validate(e){if(!e||typeof e.instance_id!=='string'||!Number.isInteger(e.generation)||e.generation<0||!Number.isFinite(Date.parse(e.timestamp))||(e.state&&!shapes[e.state]))throw Error('Invalid event: instance_id, generation, ISO timestamp and a supported state are required.');return e;}
function apply(e) {
 if (e.event_id && seen.has(e.event_id)) return;
 if (e.event_id) seen.add(e.event_id);
 const existing = items.get(e.instance_id);
 const prior = existing || {history: [], created_at: e.timestamp};
 const item = {
  ...prior, ...e,
  history: Array.isArray(e.history) ? e.history.map(h => ({...h})) : prior.history
 };
 if (e.state && e.state !== prior.state) {
  if (item.history.at(-1)?.state !== e.state) {
   item.history.push({state: e.state, timestamp: e.timestamp});
  }
  if (e.state === 'READY' && !item.ready_at) item.ready_at = e.timestamp;
  if (e.state === 'TERMINATED' && !item.terminated_at) item.terminated_at = e.timestamp;
 }
 // A first observation at readiness cannot establish a startup duration.
 item.creationObserved = Boolean(e.created_at || prior.creationObserved ||
  (!existing && ['CREATING', 'BOOTING'].includes(e.state)));
 items.set(e.instance_id, item);
}
function rebuild(){items.clear();seen.clear();cursor=0;while(cursor<events.length&&Date.parse(events[cursor].timestamp)<=base+time*1000)apply(events[cursor++]);}
function now(){return mode==='live'?Date.now():base+time*1000;}
function lineage(id){let ids=new Set(),n=items.get(id);while(n&&!ids.has(n.instance_id)){ids.add(n.instance_id);n=items.get(n.parent_id);}return ids;}
function runKey(x){return String(x.request_id|| (x.instance_id.startsWith('sim-')?'Simulation':'Imported run'));}
// Follow each newer propagation cycle once; ordinary updates leave history browsing alone.
function followNewRun(batch){
 if(mode!=='live')return;
 let newest=newestLiveRun;
 for(const event of batch){
  const key=String(event.request_id||'');
  if(/^[1-9][0-9]*$/.test(key)&&(newest===null||key.localeCompare(newest,undefined,{numeric:true})>0))newest=key;
 }
 if(newest!==newestLiveRun){newestLiveRun=newest;selectedRun=newest;pinned=hover=null;}
}
function runDuration(nodes) {
 let start = Infinity;
 let end = -Infinity;
 let frontier = -1;
 for (const node of nodes) {
  if (node.generation > frontier) {
   frontier = node.generation;
   end = -Infinity;
  }
  const launch = node.creationObserved ? Date.parse(node.created_at) : NaN;
  if (!Number.isFinite(launch)) continue;
  start = Math.min(start, launch);
  if (node.generation === frontier) end = Math.max(end, launch);
 }
 return {
  completed: nodes.every(node => node.state === 'TERMINATED'),
  elapsed: end - start
 };
}
function observedInterval(start, end) {
 const elapsed = Date.parse(end) - Date.parse(start);
 return Number.isFinite(elapsed) && elapsed >= 0 ? elapsed : null;
}

function timingSamples(nodes) {
 const byId = new Map(nodes.map(node => [node.instance_id, node]));
 const creationToReady = [], generationToGeneration = [];
 for (const node of nodes) {
  const startup = observedInterval(node.created_at, node.ready_at);
  if (startup !== null && node.creationObserved) creationToReady.push(startup);

  const parent = byId.get(node.parent_id);
  if (parent?.generation === node.generation - 1) {
   const interval = observedInterval(parent.ready_at, node.ready_at);
   if (interval !== null) generationToGeneration.push(interval);
  }
 }
 return [creationToReady, generationToGeneration];
}

function renderRunTiming(nodes) {
 const rows = timingSamples(nodes);
 for (const [index, id] of ['creationTiming', 'generationTiming'].entries()) {
  const samples = rows[index].sort((a, b) => a - b);
  const cells = $(id).children;
  const values = [0.5, 0.05, 0.95].map(percentile => {
   if (!samples.length) return '—';
   const position = percentile * (samples.length - 1);
   const lower = Math.floor(position);
   return secs(samples[lower] +
    (samples[Math.ceil(position)] - samples[lower]) * (position - lower));
  });
  values.push(samples.length.toLocaleString());
  values.forEach((value, column) => {
   if (cells[column + 1].textContent !== value) cells[column + 1].textContent = value;
  });
 }
}

function render(){let list=[...items.values()],active=list.filter(x=>x.state!=='TERMINATED');$('activeCount').textContent=active.length.toLocaleString();$('deadCount').textContent=(list.length-active.length).toLocaleString();$('frontier').textContent=list.length?Math.max(...list.map(x=>x.generation)):'—';let latestKey=list.map(runKey).sort((a,b)=>b.localeCompare(a,undefined,{numeric:true}))[0];let latest=list.filter(x=>runKey(x)===latestKey);$('clock').textContent=latest.length?secs(runDuration(latest).elapsed):'—';$('eventCount').textContent=`${seen.size.toLocaleString()} events`;let lin=lineage(pinned);let runs=new Map();for(let x of list){let key=runKey(x);if(!runs.has(key))runs.set(key,[]);runs.get(key).push(x);}let orderedRuns=[...runs].sort((a,b)=>String(b[0]).localeCompare(String(a[0]),undefined,{numeric:true}));if(!runs.has(selectedRun))selectedRun=orderedRuns[0]?.[0]||null;let picker=$('runSelect');let options=new Map([...picker.children].map(option=>[option.value,option]));for(let option of options.values())if(!runs.has(option.value))option.remove();for(let [index,[key,nodes]] of orderedRuns.entries()){let option=options.get(key)||document.createElement('option');option.value=key;let duration=runDuration(nodes),label=`Run ${key} · ${duration.completed?'Complete':'In progress'} · ${nodes.length} instances`;if(option.textContent!==label)option.textContent=label;if(picker.children[index]!==option)picker.insertBefore(option,picker.children[index]||null);}if(picker.value!==selectedRun)picker.value=selectedRun;let selectedNodes=runs.get(selectedRun)||[];renderRunTiming(selectedNodes);let selectedActive=selectedNodes.filter(x=>x.state!=='TERMINATED');$('activeCount').textContent=selectedActive.length;$('deadCount').textContent=selectedNodes.length-selectedActive.length;$('frontier').textContent=selectedNodes.length?Math.max(...selectedNodes.map(x=>x.generation)):'—';$('clock').textContent=selectedNodes.length?secs(runDuration(selectedNodes).elapsed):'—';$('runSummary').textContent=selectedNodes.length?`${selectedNodes.length} observed instances · ${selectedActive.length} active · ${selectedNodes.length-selectedActive.length} terminated · ${orderedRuns.length} runs in history`:'No runs recorded yet';const fragment=document.createDocumentFragment();for(let [key,runNodes] of orderedRuns.filter(([key])=>key===selectedRun)){let panel=document.createElement('section');panel.className='runpanel';let heading=document.createElement('h3'),duration=runDuration(runNodes);heading.textContent=`Run ${key} · ${duration.completed?'Complete':'In progress'} · ${secs(duration.elapsed)}`;panel.append(heading);let groups=new Map();for(let x of runNodes){if(!groups.has(x.generation))groups.set(x.generation,[]);groups.get(x.generation).push(x);}for(let [g,nodes] of [...groups].sort((a,b)=>a[0]-b[0])){const row=document.createElement('div');row.className='generation';let label=document.createElement('span');label.className='genlabel';label.textContent=`Generation ${g}${nodes.length>1?` · ${nodes.length} instances`:""}`;row.append(label);let cells=document.createElement('div');cells.className='cells';for(let x of nodes.slice(0,4096)){let b=document.createElement('button');b.className=`cell ${(x.state||'CREATING').toLowerCase()} ${pinned===x.instance_id?'selected':lin.has(x.instance_id)?'lineage':''}`;if(x.heartbeat_at&&x.state!=='TERMINATED'&&now()-Date.parse(x.heartbeat_at)>15000)b.classList.add('stale');b.textContent=shapes[x.state]||'○';b.dataset.id=x.instance_id;b.setAttribute('aria-label',`${x.instance_id}, generation ${g}, ${x.state||'CREATING'}`);b.title=`${x.instance_id} · ${x.state||'CREATING'} · age ${secs((x.terminated_at?Date.parse(x.terminated_at):now())-Date.parse(x.created_at))}`;cells.append(b);}if(nodes.length>4096){let note=document.createElement('span');note.textContent=`+${nodes.length-4096} instances (display cap)`;cells.append(note);}row.append(cells);if(nodes.length===1){let stateLabel=document.createElement('span');stateLabel.className='rowstatus';stateLabel.textContent=nodes[0].state.replaceAll('_',' ').toLowerCase();row.append(stateLabel);}panel.append(row);}fragment.append(panel);}if(!list.length){let p=document.createElement('p');p.textContent=mode==='live'?'No generation observations in the current snapshot.':'No instances at this time.';fragment.append(p);}$('field').replaceChildren(fragment);inspect(pinned||hover);$('seek').value=time;}
function inspect(id){let x=items.get(id);if(!x){$('inspector').innerHTML='<p>Hover or focus a cell for details. Click to pin its lineage.</p>';return;}let children=(x.child_ids||[]).map(id=>items.get(id)),ready=children.filter(c=>c?.ready_at).length;const rows=[['Run',runKey(x)],['History source',x.history_basis||'Live observations'],['Creation time basis',x.created_at_basis],['Age / lifetime',secs((x.terminated_at?Date.parse(x.terminated_at):now())-Date.parse(x.created_at))],['Creation → ready',secs(Date.parse(x.ready_at)-Date.parse(x.created_at))],['Heartbeat age',secs(now()-Date.parse(x.heartbeat_at))],['Ready children',`${ready} / ${(x.child_ids||[]).length}`],['Readiness basis',x.readiness_basis],['Propagation demonstrated',x.propagation_demonstrated===undefined?'—':x.propagation_demonstrated?'Reported':'Pending'],['Propagation time',x.propagation_at],['Record visibility',x.record_removed?'Removed; physical state unknown':'Observed'],['Ownership time',x.ownership_at],['AWS identity',x.aws_instance_id],['Region',x.region],['EC2 state',x.ec2_state],['Parent',x.parent_id],['Cleanup owner',x.cleanup_owner_id],['Children',(x.child_ids||[]).join(', ')||'—']];let ancestors=[],a=x;while(a.parent_id&&ancestors.length<1000){let parent=items.get(a.parent_id);if(!parent)break;ancestors.push({g:parent.generation,d:Date.parse(a.ready_at)-Date.parse(parent.ready_at)});a=parent;}let vals=ancestors.map(a=>a.d).filter(Number.isFinite).sort((a,b)=>a-b);if(vals.length){rows.push(['Ancestor median',secs(vals[Math.floor(vals.length/2)])],['Ancestor p95',secs(vals[Math.ceil(vals.length*.95)-1])],['Lineage ready elapsed',secs(Date.parse(x.ready_at)-Date.parse(a.ready_at))]);}$('inspector').innerHTML=`<p>GENERATION ${x.generation} ${pinned?'· PINNED':''}</p><h2 class="${(x.state||'CREATING').toLowerCase()}">${esc(shapes[x.state])} ${esc(x.state||'CREATING')}</h2><p class="id">${esc(x.instance_id)}</p><dl>${rows.map(([k,v])=>`<div><dt>${esc(k)}</dt><dd>${esc(v)}</dd></div>`).join('')}</dl><h3>State transitions</h3>${x.history.map(h=>`<div class="history">${esc(h.state)} · ${secs(Date.parse(h.timestamp)-Date.parse(x.created_at))}</div>`).join('')}<h3>Ancestor readiness intervals</h3>${ancestors.map(a=>`<div class="history">G${a.g} → G${a.g+1} · ${secs(a.d)}</div>`).join('')||'<p>No ancestor timing available.</p>'}`;}
function reset(){time=0;pinned=hover=null;rebuild();render();}
function changeMode(next){stream?.close();stream=null;feedState='disconnected';mode=next;playing=next==='simulation';$('play').textContent=playing?'Pause':'Play';$('play').disabled=next==='live';$('reset').disabled=next==='live';$('replayControls').hidden=next!=='replay';$('liveControls').hidden=next!=='live';document.querySelectorAll('[data-mode]').forEach(b=>b.classList.toggle('active',b.dataset.mode===next));$('source').textContent=next==='simulation'?'SIMULATION · SYNTHETIC DATA':next==='replay'?(events.some(e=>e.instance_id.startsWith('sim-'))?'REPLAY · SYNTHETIC DATA':'REPLAY · RECORDED EVENTS'):'LIVE · DISCONNECTED';$('notice').textContent=next==='simulation'?'Synthetic binary fan-out · 5-second heartbeats · readiness after 2 healthy heartbeats · bounded to 8 generations.':next==='replay'?'Open a JSON/JSONL event log, or replay the synthetic run. Timing follows recorded timestamps.':'Connect a read-only observer feed to track AWS state. Local read-only AWS observer. Collection mode and controls are reported below.';if(next==='simulation')events=synthetic();if(next==='live'){events=[];base=Date.now();newestLiveRun=selectedRun=null;}else if(events.length)base=Date.parse(events[0].timestamp);$('seek').max=events.length?Math.ceil((Date.parse(events.at(-1).timestamp)-base)/1000):120;reset();}
$('runSelect').onchange=()=>{selectedRun=$('runSelect').value;pinned=hover=null;render();};
$('field').addEventListener('pointerover',e=>{const b=e.target.closest('[data-id]');if(b){hover=b.dataset.id;if(!pinned)inspect(hover);}});$('field').addEventListener('focusin',e=>{if(e.target.dataset.id){hover=e.target.dataset.id;if(!pinned)inspect(hover);}});$('field').addEventListener('click',e=>{const b=e.target.closest('[data-id]');if(b){pinned=b.dataset.id;render();}});$('unpin').onclick=()=>{pinned=hover=null;render();};document.querySelectorAll('[data-mode]').forEach(b=>b.onclick=()=>changeMode(b.dataset.mode));$('play').onclick=()=>{playing=!playing;$('play').textContent=playing?'Pause':'Play';};$('reset').onclick=reset;$('zoom').oninput=()=>document.documentElement.style.setProperty('--cell-size',$('zoom').value+'px');$('seek').oninput=()=>{time=+$('seek').value;rebuild();render();};$('export').onclick=()=>{let url=URL.createObjectURL(new Blob([JSON.stringify(events,null,2)],{type:'application/json'}));let a=document.createElement('a');a.href=url;a.download='cloud-glider-events.json';a.click();URL.revokeObjectURL(url);};$('import').onchange=async e=>{try{let f=e.target.files[0];if(!f)return;if(f.size>20*1024*1024)throw Error('Use an event log smaller than 20 MB.');let raw=await f.text(),data;try{data=JSON.parse(raw);}catch{data=raw.trim().split('\n').map(l=>JSON.parse(l));}if(!Array.isArray(data))throw Error('Expected an array or JSONL events.');data.forEach(validate);if(!data.length)throw Error('Event log is empty.');events=data.sort((a,b)=>Date.parse(a.timestamp)-Date.parse(b.timestamp));base=Date.parse(events[0].timestamp);$('seek').max=Math.ceil((Date.parse(events.at(-1).timestamp)-base)/1000);playing=false;$('play').textContent='Play';$('notice').textContent=`Loaded ${events.length} events from ${f.name}.`;$('source').textContent='REPLAY · IMPORTED EVENT LOG';reset();}catch(err){$('notice').textContent=err.message;}};
$('connect').onclick=()=>{try{let url=new URL($('endpoint').value || '/events', location.href);if(url.origin!==location.origin)throw Error('Use the same-origin local observer feed.');stream?.close();stream=new EventSource(url.href,{withCredentials:false});feedState='connecting';stream.onopen=()=>{feedState='connected';$('source').textContent='LIVE · CONNECTED';$('notice').textContent='Receiving observer events. Dashed cells have a heartbeat older than 15 seconds.';};stream.onmessage=e=>{if(mode!=='live')return;try{let data=JSON.parse(e.data),batch=data.instances||[data];if(!Array.isArray(batch))throw Error('Invalid snapshot');batch.forEach(validate);if(data.instances){items.clear();seen.clear();events=[];}batch.forEach(x=>{apply(x);events.push(x);});followNewRun(batch);render();}catch(err){$('notice').textContent=`Feed event rejected: ${err.message}`;}};stream.onerror=()=>{feedState='reconnecting';$('source').textContent='LIVE · RECONNECTING';$('notice').textContent='Feed unavailable. Displayed state may be stale; reconnecting automatically.';};}catch(err){$('notice').textContent=err.message;}};$('disconnect').onclick=()=>{stream?.close();stream=null;feedState='disconnected';$('source').textContent='LIVE · DISCONNECTED';$('notice').textContent='Disconnected. Displayed state is the last received snapshot.';};
changeMode('live');$('endpoint').value='/events';$('connect').click();setInterval(()=>{let n=performance.now(),delta=(n-last)/1000;last=n;if(mode==='live'){time=(Date.now()-base)/1000;render();}else if(playing){time+=delta*+$('speed').value;while(cursor<events.length&&Date.parse(events[cursor].timestamp)<=base+time*1000)apply(events[cursor++]);if(cursor===events.length){playing=false;$('play').textContent='Play';}render();}},250);

$('recorded').onclick=async()=>{try{stream?.close();changeMode('replay');let all=[],after=0;while(true){const response=await fetch('/api/replay?after='+after);if(!response.ok)throw Error('Replay unavailable');const page=await response.json();all.push(...page.events);if(page.events.length<1000)break;after=page.next;}events=[];reset();$('source').textContent='REPLAY · SQLITE RECORDING';if(!all.length)throw Error('No instance observations captured yet.');events=all.sort((a,b)=>Date.parse(a.timestamp)-Date.parse(b.timestamp));base=Date.parse(events[0].timestamp);$('seek').max=Math.ceil((Date.parse(events.at(-1).timestamp)-base)/1000);$('notice').textContent='SQLite recording · observed timestamps; unavailable history is not reconstructed.';reset();}catch(e){$('notice').textContent=e.message;}};
setInterval(async()=>{if(mode!=='live'||!stream)return;try{const status=await(await fetch('/api/status')).json();if(mode!=='live'||!stream)return;$('source').textContent='LIVE · '+(status.state==='connected'?feedState:status.state).toUpperCase();$('notice').textContent=Object.entries(status.tables).map(([k,v])=>k+': '+v).join(' · ')+(status.error?' · Read failure: '+status.error:'')+' · Propagation '+(status.propagation_enabled?'enabled':'disabled')+' · Hold '+(status.hold_active?'active':'clear')+' · CURRENT '+(status.current_status||'unknown')+' · '+(status.warnings||[]).join(' · ');}catch{if(mode==='live'&&stream)$('source').textContent='LIVE · BACKEND UNAVAILABLE';}},3000);

async function collectionStatus(){try{let status=await(await fetch('/api/status')).json();if(mode==='live'&&stream&&!status.collection_active)$('source').textContent='LIVE · OBSERVER STOPPED';$('startObserver').disabled=!!status.collection_active;$('stopObserver').disabled=!status.collection_active;$('collectionState').textContent=status.collection_active?'Observer active · AWS reads enabled':'Observer stopped · No AWS reads · Display is last recorded state';}catch{$('collectionState').textContent='Observer backend unavailable';}}
async function controlCollection(action){$('startObserver').disabled=$('stopObserver').disabled=true;$('collectionState').textContent=action==='stop'?'Stopping · waiting for in-flight reads…':'Starting observer…';try{let response=await fetch('/api/observer/'+action,{method:'POST'});if(!response.ok)throw Error('Request rejected');await collectionStatus();}catch(e){$('collectionState').textContent=e.message;$('startObserver').disabled=$('stopObserver').disabled=false;}}
$('startObserver').onclick=()=>controlCollection('start');$('stopObserver').onclick=()=>controlCollection('stop');setInterval(collectionStatus,3000);collectionStatus();
