// A synthetic host. All paths are supplied by the test, with no desktop processes involved.
import {createServer} from 'node:http';
import {writeFileSync,readFileSync} from 'node:fs';
import {join} from 'node:path';
import {pathToFileURL} from 'node:url';
import vm from 'node:vm';
import {randomUUID} from 'node:crypto';
const staged = process.argv[3];
const bundle = staged ? pathToFileURL(join(staged,'index.js')) : new URL('../plugins/dsh-bridge/index.js',import.meta.url);
const {apply} = await import(bundle);

const dir = process.argv[2];
const workspaceFile = join(dir,'workspace.json');
writeFileSync(workspaceFile,JSON.stringify({global:{archivedSessionIds:[]}}));
const sessionId = 'session-fixture';
let records = [], handler;
const server = createServer((req,res) => handler(req,res));
server.listen(0,'127.0.0.1',async () => {
  const origin = 'http://127.0.0.1:' + server.address().port;
  let advertise;
  const ctx = {effect:fn => fn(), on:(name,fn) => {if(name==='webserver/index-inject')advertise=fn;},  webServer:{getOrigin:()=>origin,register:route=>{handler=route.handler;}},
    sessionController:{
      list:async()=>({items:[{sessionId}]}),
      state:async()=>({cursor:records.length,running:false,queue:[]}),
      events:async()=>({records})
    },agents:{get:id => id !== sessionId ? undefined : {followup:async({content,source}) => {
      if(source.kind !== 'dsh-tri-bridge') throw Error('Expected external plugin attribution');
      const add=(type,data)=>records.push({type:'event',event:{type,data,seq:records.length+1}});
      const wire=content[0].text;
      const msg=wire.match(/\[msg-([0-9a-f]{4})\]/)[0];
      add('user/message',{source,content});
      add('assistant/message',{content:[{type:'text',text:wire.includes('no echo') ? 'Reply' : msg+' Reply'}]});
    }}}};
  let settings={routePath:'/fixture/custom',token:process.env.TRI_BRIDGE_TOKEN,workspaceFile,
    urlFile:join(dir,'bridge.url'),auditFile:join(dir,'activity.jsonl')};
  if (staged) {
    // The installer emits a small YAML mapping with single-quoted scalars.
    const patch=readFileSync(join(staged,'cordis.patch.yml'),'utf8');
    settings={workspaceFile};
    for (const [,key,value] of patch.matchAll(/^\s*(routePath|urlFile|configFile): '((?:''|[^'])*)'$/gm))
      settings[key]=value.replaceAll("''","'");
    if (!settings.urlFile || !settings.routePath || !settings.configFile)throw Error('Incomplete staged bundle');
  }
  apply(ctx,settings);
  if (staged) {
    const globals=[];
    advertise(globals,{principal:{kind:'owner'}});
    let complete;
    const reported=new Promise(resolve=>{complete=resolve;});
    const win={addEventListener(){},removeEventListener(){},__ModuleLoader__:{load(def){
      def.factory().apply({effect:fn=>fn(),sessions:{list:{getSnapshot:()=>({byId:{one:{id:sessionId,retainedBy:{mainView:1}}}}),subscribe:()=>()=>{}}}});
    }}};
    const client={window:win,crypto:{randomUUID},document:{hasFocus:()=>true},setInterval(){},clearInterval(){},
      async fetch(path,options){const response=await fetch(new URL(path,origin),options);complete(response.status);return response;}};
    for (const entry of globals)client[entry.name]=entry.value;
    vm.runInNewContext(readFileSync(join(staged,'client.js'),'utf8'),client);
    const status=await Promise.race([reported,new Promise((_,reject)=>setTimeout(()=>reject(Error('Focus heartbeat timeout')),3000).unref())]);
    if(status!==200)throw Error('Focus route returned '+status);
  }
  console.log(origin+settings.routePath+'/call');
});
