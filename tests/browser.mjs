// Run Chromium with a new temporary profile and connect only to the endpoint it announces.
import {spawn} from 'node:child_process';
import {once} from 'node:events';
import {createInterface} from 'node:readline';
import {join} from 'node:path';
import {existsSync} from 'node:fs';

export const executable = [process.env.TRI_TEST_BROWSER,
  process.env.ProgramFiles && join(process.env.ProgramFiles,'Google/Chrome/Application/chrome.exe'),
  process.env['ProgramFiles(x86)'] && join(process.env['ProgramFiles(x86)'],'Microsoft/Edge/Application/msedge.exe')
].find(path => path && existsSync(path));

export async function openBrowser(t,profile) {
  const child = spawn(executable,['--headless=new','--disable-gpu','--no-first-run',
    '--disable-background-networking','--disable-extensions','--disable-component-update','--disable-sync',
    '--remote-debugging-address=127.0.0.1','--remote-debugging-port=0','--user-data-dir='+profile,'about:blank'],
    {windowsHide:true,stdio:['ignore','ignore','pipe']});
  const lines = createInterface({input:child.stderr});
  let socket, id=0, session;
  const pending=new Map(), issues=[];
  const ended=once(child,'exit');
  // CDP is a test dependency supplied by Chromium. Production code never connects to it.
  function call(method,params={},sid=session) {
    return new Promise((ok,fail) => {
      const seq=++id;
      const timer=setTimeout(()=>{pending.delete(seq);fail(Error('Timed out: '+method));},7000);
      pending.set(seq,{ok,fail,timer});
      socket.send(JSON.stringify({id:seq,method,params,sessionId:sid || undefined}));
    });
  }
  t.after(async () => {
    lines.close();
    if (socket?.readyState===1) {
      try {await call('Browser.close',{},null);} catch {}
      socket.close();
    }
    if (child.exitCode===null && child.signalCode===null) {
      const timer=setTimeout(()=>child.kill(),3000);
      try {await ended;} finally {clearTimeout(timer);}
    }
  });
  const endpoint=await new Promise((ok,fail)=>{
    const timer=setTimeout(()=>fail(Error('Chromium startup timed out')),12000);
    lines.on('line',line=>{const m=line.match(/DevTools listening on (ws:\/\/127\.0\.0\.1:\d+\/\S+)/);
      if(m){clearTimeout(timer);ok(m[1]);}});
    child.once('error',error=>{clearTimeout(timer);fail(error);});
    child.once('exit',()=>{clearTimeout(timer);fail(Error('Chromium exited'));});
  });
  socket=new WebSocket(endpoint);
  await once(socket,'open');
  socket.addEventListener('message',({data})=>{
    const msg=JSON.parse(data), task=pending.get(msg.id);
    if(task){clearTimeout(task.timer);pending.delete(msg.id);
      if(msg.error)task.fail(Error(msg.error.message));else task.ok(msg.result);}
    if(msg.method==='Runtime.exceptionThrown')issues.push('Uncaught JavaScript exception');
    if(msg.method==='Runtime.consoleAPICalled' && msg.params.type==='error')issues.push('Console error');
    if(msg.method==='Network.responseReceived' && msg.params.response.status>=400)issues.push(new URL(msg.params.response.url).pathname+' '+msg.params.response.status);
  });
  const {targetId}=await call('Target.createTarget',{url:'about:blank'});
  session=(await call('Target.attachToTarget',{targetId,flatten:true})).sessionId;
  for(const domain of ['Runtime','Page','Network'])await call(domain+'.enable');
  async function evaluate(expression) {
    const r=await call('Runtime.evaluate',{expression,returnByValue:true,awaitPromise:true});
    if(r.exceptionDetails)throw Error(r.exceptionDetails.exception?.description || r.exceptionDetails.text);
    return r.result.value;
  }
  async function until(expression) {
    for(let i=0;i<90;i++){if(await evaluate(expression))return;await new Promise(ok=>setTimeout(ok,75));}
    throw Error('UI did not reach expected state: '+expression);
  }
  return {call,evaluate,until,issues};
}
