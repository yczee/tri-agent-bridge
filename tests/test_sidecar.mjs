import {executable,openBrowser} from './browser.mjs';
import {createServer as freePort} from 'node:net';
import {randomBytes} from 'node:crypto';
import test from 'node:test';
import assert from 'node:assert/strict';
import {spawn, spawnSync} from 'node:child_process';
import {mkdtempSync, mkdirSync, writeFileSync, readFileSync, rmSync, existsSync} from 'node:fs';
import {once} from 'node:events';
import {createInterface} from 'node:readline';
import {join, dirname} from 'node:path';
import {fileURLToPath} from 'node:url';
const here=dirname(fileURLToPath(import.meta.url)), script=join(here,'../sidecar/main.mjs');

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
  return 'http://127.0.0.1:'+JSON.parse(msg).port;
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
  const origin=await server(t,f);
  const get=async path=>(await fetch(origin+path)).json();
  const conf=await get('/api/config');assert.equal(conf.members.dsh,'Harness');
  const defaultView=await get('/api/state');assert.deepEqual(defaultView.messages,[]);
  assert.deepEqual(defaultView.traces,[]);assert.equal(defaultView.total_events,0);
  const allowed=await get('/api/state?viewer=Harness&pair=codex:dsh');
  assert.equal(allowed.messages.length,1);const [m]=allowed.messages;
  assert.equal(m.event_count,2);assert.equal(m.evidence.request_echo_seen,true);assert.equal(m.evidence.msg_id_echoed,false);
  assert.equal(allowed.dsh_bridge_meta.length,1);assert.doesNotMatch(JSON.stringify(allowed),/omit-|empty audience/);
  const hidden=await get('/api/state?viewer=antigravity');
  assert.doesNotMatch(JSON.stringify(hidden),/only for recipients|trace-only|fixture-id|mid-one/);
  for(const method of ['POST','PUT','DELETE','PATCH'])assert.equal((await fetch(origin+'/api/state',{method})).status,405);
  assert.equal((await fetch(origin+'/api/state?viewer=unknown')).status,400);
});

test('installed panel protocol and standalone browser views', {skip: !executable || typeof WebSocket !== 'function', timeout:60000}, async t=>{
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
