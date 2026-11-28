import {executable,openBrowser} from './browser.mjs';
import {createServer as freePort} from 'node:net';
import {randomBytes} from 'node:crypto';
import test from 'node:test';
import assert from 'node:assert/strict';
import {spawn, spawnSync} from 'node:child_process';
import {mkdtempSync, mkdirSync, writeFileSync, readFileSync, readdirSync, rmSync, existsSync} from 'node:fs';
import {once} from 'node:events';
import {createInterface} from 'node:readline';
import {join, dirname} from 'node:path';
import {fileURLToPath} from 'node:url';
const here=dirname(fileURLToPath(import.meta.url)), script=join(here,'../sidecar/main.mjs');

const browserMissing = !executable || typeof WebSocket !== 'function';
if (process.env.TRI_REQUIRE_BROWSER === '1') assert.ok(!browserMissing, 'Required browser or WebSocket unavailable');
function fixture(t) {
  const home=mkdtempSync(join(here,'board-'));
  t.after(()=>rmSync(home,{recursive:true,force:true,maxRetries:5,retryDelay:50}));
  const config=join(home,'tri-bridge.json'), state=join(home,'state'), dsh=join(home,'dsh');
  mkdirSync(join(state,'spool'),{recursive:true}); mkdirSync(dsh);
  writeFileSync(config,JSON.stringify({state_dir:state,dsh_bridge_dir:dsh,members:{antigravity:'Board',codex:'Desk',dsh:'Harness'}}));
  const env={...process.env,HOME:home,USERPROFILE:home,TRI_BRIDGE_CONFIG:config,TRI_BRIDGE_STATE_DIR:state,
    TRI_BRIDGE_DSH_DIR:dsh,ANTIGRAVITY_APP_DATA_DIR:join(home,'agy'),ANTIGRAVITY_SIDECAR_WEB_PORT:'',TRI_BRIDGE_BOARD_PORT:'0'};
  function event(i,extra={}) {
    const id='evt-fixture'+i;
    const row={event_id:id,time:new Date(5000+i).toISOString(),message_id:'mid-one',sender:'codex',receiver:'dsh',
      audience:['codex','dsh'],status:'accepted',body_preview:'only for recipients',trace_id:'trace-only',
      body_sha256:'a'.repeat(64),evidence:{request_echo_seen:null,msg_id_echoed:false},...extra};
    writeFileSync(join(state,'spool',id+'.json'),JSON.stringify(row));
  }
  return {home,state,dsh,env,event};
}
async function server(t,f,args=[script,'--serve']) {
  const child=spawn(process.execPath,args,{env:f.env,stdio:['ignore','pipe','pipe']});
  t.after(async()=>{if(child.exitCode===null && child.signalCode===null){const closed=once(child,'close');child.kill();await closed;}});
  const reader=createInterface({input:child.stdout});
  const msg=await Promise.race([once(reader,'line').then(([line])=>line),once(child,'exit').then(([code])=>{throw Error('Early exit '+code);})]);
  reader.close();
  const info = JSON.parse(msg);
  return info.url || 'http://127.0.0.1:'+info.port;
}
test('durable ordered replay, malformed inputs, duplicate ID and torn tail',t=>{
  const f=fixture(t);
  f.event(2); f.event(1);
  writeFileSync(join(f.state,'spool','bad.json'),'{');
  const run=()=>{const p=spawnSync(process.execPath,[script,'--once'],{env:f.env,encoding:'utf8'});assert.equal(p.status,0,p.stderr);return JSON.parse(p.stdout);};
  assert.equal(run().boot_stats.appended,2);
  const ledger=join(f.state,'events.jsonl');
  const first=readFileSync(ledger,'utf8');
  assert.ok(first.indexOf('fixture1')<first.indexOf('fixture2'));
  writeFileSync(ledger,first+'{"torn"');
  f.event(1);assert.equal(run().boot_stats.skipped,1);
  assert.equal(readFileSync(ledger,'utf8'),first);
  assert.ok(existsSync(join(f.state,'spool','bad.json')));
});
test('GET-only panel with custom names, whole-event filtering and strict metadata projection',async t=>{
  const f=fixture(t); f.event(1);f.event(2,{status:'answered',evidence:{request_echo_seen:true,msg_id_echoed:false}});
  f.event(3,{message_id:'empty',audience:[],body_preview:'empty audience'});
  writeFileSync(join(f.dsh,'bridge.log.jsonl'),JSON.stringify({requestId:'fixture-id',ok:true,text:'omit-body',
    sessionId:'omit-session',token:'omit-key',reason:'omit-reason'})+'\n');
  const address=new URL(await server(t,f)),origin=address.origin;
  const headers={'x-sidecar-token':address.searchParams.get('token')};
  assert.equal((await fetch(origin+'/api/state')).status,401);
  assert.equal((await fetch(origin+'/api/config?token=invalid')).status,401);
  const second=new URL(await server(t,f));
  assert.notEqual(second.searchParams.get('token'),headers['x-sidecar-token']);
  const get=async path=>(await fetch(origin+path,{headers})).json();
  const conf=await get('/api/config');assert.equal(conf.members.dsh,'Harness');assert.equal(conf.access,'operator');
  const defaultView=await get('/api/state');assert.deepEqual(defaultView.messages,[]);
  assert.deepEqual(defaultView.traces,[]);assert.equal(defaultView.total_events,0);
  const allowed=await get('/api/state?viewer=Harness&pair=codex:dsh');
  assert.equal(allowed.messages.length,1);const [m]=allowed.messages;
  assert.equal(m.event_count,2);assert.equal(m.evidence.request_echo_seen,true);assert.equal(m.evidence.msg_id_echoed,false);
  assert.equal(allowed.dsh_bridge_meta.length,1);assert.doesNotMatch(JSON.stringify(allowed),/omit-|empty audience/);
  const hidden=await get('/api/state?viewer=antigravity');
  assert.doesNotMatch(JSON.stringify(hidden),/only for recipients|trace-only|fixture-id|mid-one/);
  for(const method of ['POST','PUT','DELETE','PATCH'])assert.equal((await fetch(origin+'/api/state',{method})).status,405);
  assert.equal((await fetch(origin+'/api/state?viewer=unknown',{headers})).status,400);
});

test('config precedence and relative state across working directories',t=>{
  const f=fixture(t);
  delete f.env.TRI_BRIDGE_STATE_DIR;
  const explicit=join(f.home,'explicit.json'), host=join(f.home,'host.json');
  for(const [path,name] of [[explicit,'explicit'],[host,'host']])writeFileSync(path,JSON.stringify({state_dir:name}));
  for(const cwd of [f.home,f.dsh]){
    for(const [args,env,expected] of [
      [['--host-config',host,'--config',explicit],f.env,join(f.home,'explicit')],
      [['--host-config',host],f.env,f.state],
      [['--host-config',host],{...f.env,TRI_BRIDGE_CONFIG:''},join(f.home,'host')],
    ]){
      const p=spawnSync(process.execPath,[script,'--once',...args],{cwd,env,encoding:'utf8'});
      assert.equal(p.status,0,p.stderr);assert.equal(JSON.parse(p.stdout).state_dir,expected);
    }
  }
});

test('idle reads of a long ledger do not replay the ledger',async t=>{
  const f=fixture(t),ledger=join(f.state,'events.jsonl'),counter=join(f.home,'reads.txt');
  const rows=Array.from({length:2400},(_,i)=>JSON.stringify({event_id:'evt-long-'+i,time:new Date(i).toISOString(),
    message_id:'sample-'+i,sender:'codex',receiver:'dsh',status:'landed',audience:['codex','dsh']}));
  writeFileSync(ledger,rows.join('\n')+'\n');
  const preload=join(f.home,'observe.cjs');
  writeFileSync(preload,`const fs=require('node:fs'), tracked=new Set();
const open=fs.openSync,close=fs.closeSync,read=fs.readSync,whole=fs.readFileSync;
fs.openSync=(p,...a)=>{const fd=open(p,...a);if(String(p)===process.env.TEST_LEDGER)tracked.add(fd);return fd;};
fs.closeSync=fd=>{tracked.delete(fd);return close(fd);};
fs.readSync=(fd,...a)=>{const n=read(fd,...a);if(tracked.has(fd))fs.appendFileSync(process.env.TEST_COUNTER,n+'\\n');return n;};
fs.readFileSync=(p,...a)=>{if(String(p)===process.env.TEST_LEDGER)fs.appendFileSync(process.env.TEST_COUNTER,fs.statSync(p).size+'\\n');return whole(p,...a);};
require('node:module').syncBuiltinESMExports();`);
  Object.assign(f.env,{TEST_LEDGER:ledger,TEST_COUNTER:counter});
  const serverUrl=new URL(await server(t,f,['--require',preload,script,'--serve']));
  const get=()=>fetch(serverUrl.origin+'/api/state?viewer=antigravity',{headers:{'x-sidecar-token':serverUrl.searchParams.get('token')}});
  const size=()=>readFileSync(counter,'utf8').trim().split(/\s+/).reduce((n,s)=>n+Number(s),0);
  const before=size();assert.ok(before>=Buffer.byteLength(rows.join('\n')));
  for(let i=0;i<3;i++)assert.equal((await get()).status,200);
  assert.ok(size()-before<1024);
  f.event(9,{sender:'antigravity',receiver:'codex',audience:['antigravity']});
  assert.equal((await (await get()).json()).messages.length,1);
});

test('two live compactors agree after concurrent reads and ledger replacement',async t=>{
  const f=fixture(t);
  const first=new URL(await server(t,f)),second=new URL(await server(t,f));
  const read=async entry=>(await fetch(entry.origin+'/api/state?viewer=dsh',
    {headers:{'x-sidecar-token':entry.searchParams.get('token')}})).json();
  for(let i=0;i<35;i++) f.event(i,{message_id:'concurrent-'+i});
  await Promise.all([read(first),read(second)]);
  for(const address of [first,second]) assert.equal((await read(address)).messages.length,35);
  const ledger=join(f.state,'events.jsonl');
  const rows=readFileSync(ledger,'utf8').trim().split('\n');
  assert.equal(rows.length,35);
  writeFileSync(ledger,rows[0]+'\n'+rows[1]+'\n'+'incomplete');
  for(const address of [first,second]) assert.equal((await read(address)).messages.length,2);
  assert.equal(readFileSync(ledger,'utf8'),rows[0]+'\n'+rows[1]+'\n');
});

test('installed panel protocol and standalone browser views', {skip: browserMissing, timeout:60000}, async t=>{
  const cleanups=[];
  const scope={after:fn=>cleanups.push(fn)};
  t.after(async()=>{for(const fn of cleanups.reverse())await fn();});
  const f=fixture(scope);
  const browser=await openBrowser(scope,join(f.home,'browser profile'));
  delete f.env.TRI_BRIDGE_STATE_DIR; delete f.env.TRI_BRIDGE_DSH_DIR;
  const configFile=f.env.TRI_BRIDGE_CONFIG;
  delete f.env.TRI_BRIDGE_CONFIG;
  const token=randomBytes(24).toString('hex');
  const standalone=await server(scope,f,[script,'--serve','--config',configFile]);
  const locator=freePort();
  locator.listen(0,'127.0.0.1'); await once(locator,'listening');
  const port=locator.address().port; await new Promise(ok=>locator.close(ok));
  f.env.ANTIGRAVITY_SIDECAR_WEB_PORT=String(port);
  f.env.ANTIGRAVITY_SIDECAR_UI_TOKEN=token;
  const embedded=await server(scope,f,[script,'--config',configFile]);
  assert.equal((await fetch(embedded+'/api/state')).status,401);
  const headers={'x-sidecar-token':token};
  assert.equal((await fetch(embedded+'/_sidecar/send-message',{method:'POST',headers})).status,405);
  for (const location of [standalone,embedded+'/?token='+token]) {
    await browser.call('Page.navigate',{url:location});
    await browser.until("document.querySelector('#connection')?.dataset.state === 'live'");
    await browser.evaluate("if (document.documentElement.lang !== 'en') document.querySelector('#language').click()");
    await browser.until("document.querySelector('#status')?.textContent === 'No messages in this view.' && document.querySelectorAll('#pairs button').length===4");
    assert.equal(await browser.evaluate("document.querySelector('#viewer option[value=dsh]').textContent"),'Harness');
  }
  f.event(1); writeFileSync(join(f.dsh,'bridge.log.jsonl'),JSON.stringify({requestId:'ui-fixture',token:'unlisted',text:'secret field'})+'\n');
  await browser.evaluate("document.querySelector('#viewer').value='dsh';document.querySelector('#viewer').dispatchEvent(new Event('change'))");
  await browser.until("document.querySelector('article strong')?.textContent === 'Desk → Harness'");
  await browser.evaluate("document.querySelector('summary').click()");
  await browser.until("document.querySelector('details').open && document.querySelector('#meta').textContent.includes('ui-fixture')");
  assert.doesNotMatch(await browser.evaluate('document.body.innerText'),/unlisted|secret field/);
  await browser.evaluate("document.querySelectorAll('nav button')[1].click()");
  await browser.until("document.querySelector('#status').textContent === 'No messages in this view.'");
  const colors=[];
  for(const theme of ['light','dark']){
    await browser.call('Emulation.setEmulatedMedia',{features:[{name:'prefers-color-scheme',value:theme}]});
    colors.push(await browser.evaluate('getComputedStyle(document.body).backgroundColor'));
  }
  assert.notEqual(colors[0],colors[1]);
  await browser.evaluate("const frame=document.createElement('iframe'); frame.src=location.href; document.body.append(frame);");
  await browser.until("document.querySelector('iframe').contentDocument?.querySelectorAll('#pairs button').length === 4");
  await browser.evaluate("document.querySelector('iframe').contentWindow.postMessage({type:'theme-change',payload:{cssVariables:{'--background':'#123456','--foreground':'#fedcba'}}},location.origin)");
  const frameColor = property => "(() => {const f=document.querySelector('iframe'); return f.contentWindow.getComputedStyle(f.contentDocument.body)." + property + ";})()";
  await browser.until(frameColor("backgroundColor") + " === 'rgb(18, 52, 86)'");
  assert.equal(await browser.evaluate(frameColor("color")), 'rgb(254, 220, 186)');
  assert.deepEqual(browser.issues,[]);
});

async function startDemo(t) {
  const f=fixture(t);
  const temp=join(f.home,'demo temp');
  mkdirSync(temp);
  f.env.TMP=f.env.TEMP=f.env.TMPDIR=temp;
  f.env.TRI_BRIDGE_CONFIG=join(f.home,'missing-live-config');
  f.env.ANTIGRAVITY_SIDECAR_WEB_PORT='invalid-host-port';
  const child=spawn(process.execPath,[script,'--demo','--no-open','--port','0'],{env:f.env,windowsHide:true,stdio:['ignore','pipe','pipe']});
  t.after(async()=>{
    if(child.exitCode===null && child.signalCode===null){
      const done=once(child,'close');child.kill();await done;
    }
  });
  const reader=createInterface({input:child.stdout});
  const [line]=await Promise.race([once(reader,'line'),once(child,'exit').then(([code])=>{throw Error('Demo exited: '+code);})]);
  reader.close();
  const url=line.match(/http:\/\/127\.0\.0\.1:\d+\//)?.[0];
  assert.ok(url,line);
  assert.deepEqual(readdirSync(temp),[]);
  assert.deepEqual(readdirSync(f.state),['spool']);
  assert.deepEqual(readdirSync(f.dsh),[]);
  return {url,home:f.home};
}

test('demo preview ignores live settings, enforces read-only views and leaves no sample data on disk',async t=>{
  const {url}=await startDemo(t);
  const read=async query=>(await fetch(url+'api/state?'+query)).json();
  assert.equal((await (await fetch(url+'api/config')).json()).demo,true);
  const main=await read('viewer=antigravity'), dsh=await read('viewer=dsh');
  assert.equal(main.messages.length,4);
  assert.equal(dsh.messages.length,6);
  assert.equal(dsh.traces.length,2);
  assert.deepEqual(new Set(dsh.messages.map(row=>row.status)),new Set(['answered','accepted','landed','muted','failed','rejected']));
  assert.deepEqual(new Set(dsh.messages.map(row=>row.evidence.msg_id_echoed)),new Set([true,false,null]));
  assert.equal(dsh.dsh_bridge_meta.length,2);
  assert.equal(main.dsh_bridge_meta.length,0);
  assert.ok(main.messages.every(row=>row.status!=='failed' && row.status!=='muted'));
  const scoped=await read('viewer=dsh&trace=sample-check&pair=codex:dsh');
  assert.equal(scoped.messages.length,2);
  assert.equal(scoped.traces.length,2);
  assert.equal((await fetch(url+'api/state',{method:'POST'})).status,405);
});

test('browser preserves trace, member and pair across language changes and paints distinct status badges',
  {skip:browserMissing,timeout:60000},async t=>{
    const cleanups=[], scope={after:fn=>cleanups.push(fn)};
    t.after(async()=>{for(const fn of cleanups.reverse())await fn();});
    const {url,home}=await startDemo(scope);
    const browser=await openBrowser(scope,join(home,'preview browser'));
    await browser.call('Page.navigate',{url});
    await browser.until("document.querySelector('#connection')?.dataset.state==='live'");
    const choose=async(id,value)=>browser.evaluate("(()=>{const e=document.getElementById("+JSON.stringify(id)+");e.value="+JSON.stringify(value)+";e.dispatchEvent(new Event('change'));})()");
    await choose('viewer','dsh');
    await browser.until("document.querySelectorAll('article .badge').length===6");
    assert.equal(await browser.evaluate("new Set([...document.querySelectorAll('article .badge')].map(el=>getComputedStyle(el).backgroundColor)).size"),6);
    await browser.evaluate("document.querySelector('button[data-pair=\"codex:dsh\"]').click()");
    await browser.until("document.querySelectorAll('article').length===2");
    await choose('trace','sample-check');
    await browser.until("document.querySelectorAll('article .trace-tag').length===2");
    if(await browser.evaluate("document.documentElement.lang")!=='zh')await browser.evaluate("document.querySelector('#language').click()");
    assert.equal(await browser.evaluate("document.querySelector('#count').textContent"),'2 条消息');
    assert.equal(await browser.evaluate("document.title"),'DSH、Antigravity、Codex Desktop三代理桥 · 演示');
    await browser.evaluate("document.querySelector('#language').click()");
    assert.equal(await browser.evaluate("document.querySelector('#count').textContent"),'2 messages');
    assert.equal(await browser.evaluate("document.title"),'DSH, Antigravity, and Codex Desktop Tri-Agent Bridge · Demo');
    assert.deepEqual(await browser.evaluate("[document.querySelector('#viewer').value,document.querySelector('#trace').value,document.querySelector('[aria-pressed=true]').dataset.pair]"),['dsh','sample-check','codex:dsh']);
    assert.equal(await browser.evaluate("[...document.querySelectorAll('article .trace-tag')].every(el=>el.textContent==='sample-check')"),true);
    await choose('viewer','antigravity');
    await browser.until("document.querySelector('#status').textContent==='No messages in this view.'");
    assert.equal(await browser.evaluate("document.querySelector('details').hidden"),true);
    assert.deepEqual(browser.issues,[]);
  });
