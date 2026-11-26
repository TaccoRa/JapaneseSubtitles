// Protocol tests run against the actual service worker, using mock Chrome APIs.
const {test}=require('node:test');
const assert=require('node:assert/strict');
const vm=require('node:vm');
const fs=require('node:fs');
const path=require('node:path');
const {webcrypto}=require('node:crypto');
const source=fs.readFileSync(path.join(__dirname,'../../browser-extension/background.js'),'utf8');
test('popup loads its top-level-await script as a module',()=>{
  const html=fs.readFileSync(path.join(__dirname,'../../browser-extension/popup.html'),'utf8');
  assert.match(html,/<script\s+type="module"\s+src="popup\.js"/);
});
const identity={tabId:1,documentId:'doc',frameId:2,videoId:'video'};
const sender={tab:{id:1},documentId:'doc',frameId:2};
const tick=()=>new Promise(resolve=>setImmediate(resolve));
async function settle(){for(let i=0;i<8;i++)await tick();}
async function until(predicate){
  const deadline=Date.now()+1000;
  while(!predicate()){
    if(Date.now()>deadline)throw Error('Expected asynchronous extension result did not arrive');
    await tick();
  }
}
function environment(){
  let listener,socket;
  let connectedStream=null;
  const frames=[],offscreen=[],sent=[],scripts=[],windowChanges=[],timers=new Map();let timerId=0;
  const browserWindow={state:'maximized',type:'normal'};
  class Socket{
    static OPEN=1;
    constructor(){socket=this;this.readyState=1;}
    send(value){sent.push(JSON.parse(value));}
    close(){}
  }
  const chrome={
    runtime:{onMessage:{addListener(fn){listener=fn;}},async sendMessage(m){offscreen.push(m);if(m.type==='ConnectStream')connectedStream=m.tabId;if(m.type==='DisconnectStream')connectedStream=null;return {ok:true,connected:connectedStream!==null,tabId:connectedStream};}},
    storage:{local:{async get(){return {};},async set(){}}},
    offscreen:{async hasDocument(){return true;},async createDocument(){}},
    tabCapture:{async getMediaStreamId(){return 'stream';}},
    scripting:{async executeScript(value){scripts.push(value);}},
    windows:{async get(){return {...browserWindow};},async update(id,change){windowChanges.push({id,...change});Object.assign(browserWindow,change);}},
    fetch:async()=>({ok:true,json:async()=>({service:'SubtitlePlayer',version:1}),text:async()=>Array.from({length:10},(_,i)=>`${i+1}\n00:00:${String(i*5).padStart(2,'0')}.000 --> 00:00:${String(i*5+2).padStart(2,'0')}.000\ntext`).join('\n\n')}),
    tabs:{async query(){return [];},async get(id){return {id,active:true,windowId:5};},async captureVisibleTab(){return 'data:image/png;base64,picture';},async sendMessage(tab,m,target){frames.push({tab,m,target});return {ok:true,state:{}};},onActivated:{addListener(){}},onRemoved:{addListener(){}},onUpdated:{addListener(){}}}
  };
  vm.runInNewContext(source,{chrome,fetch:(...args)=>chrome.fetch(...args),AbortSignal,WebSocket:Socket,crypto:webcrypto,TextEncoder,URL,console,setInterval:()=>1,clearInterval(){},setTimeout:(fn,delay)=>{timers.set(++timerId,{fn,delay});return timerId;},clearTimeout:id=>timers.delete(id)});
  const message=(m,s={})=>new Promise(resolve=>{const pending=listener(m,s,resolve);if(pending!==true)resolve();});
  return {chrome,frames,offscreen,sent,scripts,timers,browserWindow,windowChanges,message,get socket(){return socket;},
    stopStream(){connectedStream=null;},
    async fireTimers(){const pending=[...timers.values()];timers.clear();for(const timer of pending)timer.fn();await settle();},
    async connect(paused=true,native=true){
      await message({type:'Connect',identity,token:'code'});socket.onopen();socket.onmessage({data:JSON.stringify({type:'Welcome'})});
      await settle();socket.onmessage({data:JSON.stringify({type:'RecorderConfig',backend:native?'native':'asbplayer'})});await settle();
      if(native)assert.equal((await message({type:'EnableNativeRecording',identity})).ok,true);
      await message({type:'PlaybackSnapshot',videoId:'video',sequence:1,currentTime:20,duration:1000,rate:1.5,paused,mediaKey:'episode',width:1000,height:500},sender);
      await until(()=>sent.some(m=>m.type==='PlaybackSnapshot'&&m.identity.documentId==='doc'));
    },
    async receive(m){socket.onmessage({data:JSON.stringify(m)});await settle();}
  };
}
async function recording(env){
  const fingerprint=env.sent.find(m=>m.type==='PlaybackSnapshot').fingerprint;
  await env.receive({type:'CaptureRequest',operationId:'capture',identity,fingerprint,start:10,end:12});
}

test('episode navigation targets the bound tab top page and returns an explicit acknowledgement',async()=>{
  const env=environment();await env.connect();env.frames.length=0;
  env.chrome.tabs.sendMessage=async(tab,m,target)=>{env.frames.push({tab,m,target});return {ok:true,status:'accepted'};};
  await env.receive({type:'EpisodeNavigate',operationId:'episode',identity,direction:'next'});
  assert.equal(env.frames[0].tab,identity.tabId);
  assert.equal(env.frames[0].target.frameId,0);
  assert.equal(env.frames[0].m.direction,'next');
  assert.equal(env.sent.at(-1).type,'EpisodeNavigationAck');
  assert.equal(env.sent.at(-1).status,'accepted');
});

test('episode navigation refuses stale binding and recording conflicts',async()=>{
  const env=environment();await env.connect();env.frames.length=0;
  await env.receive({type:'EpisodeNavigate',operationId:'stale',identity:{...identity,documentId:'old'},direction:'next'});
  assert.equal(env.frames.length,0);
  assert.equal(env.sent.at(-1).type,'EpisodeNavigationAck');
  assert.equal(env.sent.at(-1).ok,false);
  await recording(env);env.frames.length=0;
  await env.receive({type:'EpisodeNavigate',operationId:'busy',identity,direction:'previous'});
  assert.equal(env.frames.length,0);
  assert.match(env.sent.at(-1).error,/recording/);
});

test('manual previous navigation pauses the bound embedded player before clicking and tags the operation',async()=>{
  const env=environment();await env.connect();env.frames.length=0;
  env.chrome.tabs.sendMessage=async(tab,m,target)=>{env.frames.push({tab,m,target});return {ok:true,status:'accepted'};};
  await env.receive({type:'EpisodeNavigate',operationId:'previous-seven',identity,direction:'previous',source:'manual',holdPaused:true});
  assert.equal(env.frames[0].m.type,'NavigationGuard');
  assert.equal(env.frames[0].target.frameId,identity.frameId);
  const request=env.frames.find(frame=>frame.m.type==='EpisodeNavigate');
  assert.equal(request.m.operationId,'previous-seven');
  assert.equal(request.m.holdPaused,true);
  await env.receive({type:'NavigationGuardRelease',operationId:'previous-seven',identity});
  assert.ok(env.frames.some(frame=>frame.m.type==='NavigationGuardRelease'));
});

test('resource identity is hashed independently of page URLs and never forwards the raw resource key',async()=>{
  const env=environment();await env.connect();
  async function snapshot(sequence,mediaKey,resourceKey){
    await env.message({type:'PlaybackSnapshot',videoId:'video',sequence,currentTime:20,duration:1000,
      rate:1,paused:true,buffering:false,mediaKey,resourceKey,width:1000,height:500},sender);
    await until(()=>env.sent.some(m=>m.type==='PlaybackSnapshot'&&m.sequence===sequence));
    return env.sent.find(m=>m.type==='PlaybackSnapshot'&&m.sequence===sequence);
  }
  const first=await snapshot(2,'page-one|blob','blob:private-source|1');
  const urlOnly=await snapshot(3,'page-two|blob','blob:private-source|1');
  const replaced=await snapshot(4,'page-two|new-blob','blob:new-source|2');
  assert.match(first.resourceFingerprint,/^[a-f0-9]{64}$/);
  assert.equal(first.resourceKey,undefined);
  assert.equal(urlOnly.resourceFingerprint,first.resourceFingerprint);
  assert.notEqual(replaced.resourceFingerprint,first.resourceFingerprint);
});

test('intro skip falls back from top page to the exact bound video frame',async()=>{
  const env=environment();await env.connect();env.frames.length=0;
  const fingerprint=env.sent.find(m=>m.type==='PlaybackSnapshot').fingerprint;
  env.chrome.tabs.sendMessage=async(tab,m,target)=>{
    env.frames.push({tab,m,target});
    return target.frameId===0?{ok:false,error:'No website Skip Intro control is available'}:{ok:true};
  };
  await env.receive({type:'SkipIntro',operationId:'intro',identity,fingerprint});
  assert.equal(env.frames.length,2);
  assert.equal(env.frames[0].target.frameId,0);
  assert.equal(env.frames[1].target.documentId,identity.documentId);
  assert.equal(env.sent.at(-1).type,'SkipIntroAck');
  assert.equal(env.sent.at(-1).ok,true);
});
test('rejects a stale document without controlling any frame',async()=>{
  const env=environment();await env.connect();env.frames.length=0;
  await env.receive({type:'PlayerCommand',operationId:'command',identity:{...identity,documentId:'old'},action:'play'});
  assert.equal(env.frames.length,0);assert.equal(env.sent.at(-1).ok,false);
});
test('capture commands target the exact bound document, not the active tab',async()=>{
  const env=environment();await env.connect();await recording(env);
  const prepare=env.frames.find(x=>x.m.type==='PrepareCapture');
  assert.equal(prepare.tab,1);assert.equal(prepare.target.documentId,'doc');assert.equal(prepare.target.frameId,2);
  assert.equal(env.offscreen.filter(x=>x.type==='StartRecording').length,1);
  await recording(env); // duplicate operation must not start/cancel a recording
  assert.equal(env.offscreen.filter(x=>x.type==='StartRecording').length,1);
  assert.equal(env.offscreen.filter(x=>x.type==='CancelRecording').length,0);
});
test('recording boundary releases the player before delayed Anki completion',async()=>{
  const env=environment();await env.connect(false);await recording(env);
  await env.message({type:'CaptureBoundary',operationId:'capture',time:12},sender);await settle();
  assert.equal(env.offscreen.filter(x=>x.type==='StopRecording').length,1);
  assert.equal(env.sent.filter(x=>x.type==='RecordingEnded').length,1);
  const before=env.frames.length;
  const fingerprint=env.sent.find(m=>m.type==='PlaybackSnapshot').fingerprint;
  await env.receive({type:'CaptureRequest',operationId:'second',identity,fingerprint,start:20,end:22,policy:'play'});
  assert.equal(env.offscreen.filter(x=>x.type==='StartRecording').length,2);
  const afterSecond=env.frames.length;
  await env.receive({type:'CaptureCommit',operationId:'capture',ok:true});
  assert.equal(env.frames.length,afterSecond);
  assert.equal(env.sent.at(-1).type,'CaptureFinished');
  assert.ok(afterSecond>before);
});
test('late failed attachment has no player side effects',async()=>{
  const env=environment();await env.connect(false);await recording(env);
  await env.message({type:'CaptureBoundary',operationId:'capture',time:12},sender);await settle();
  const before=env.frames.length;
  await env.receive({type:'CaptureCommit',operationId:'capture',ok:false,error:'Anki failed'});
  await env.receive({type:'CaptureCommit',operationId:'capture',ok:true});
  assert.equal(env.frames.length,before);
});
test('a user abort invalidates delayed successful completion',async()=>{
  const env=environment();await env.connect(false);await recording(env);
  await env.message({type:'CaptureAborted',operationId:'capture',error:'User sought'},sender);await settle();
  await env.receive({type:'CaptureCommit',operationId:'capture',ok:true,policy:'play'});
  assert.equal(env.frames.filter(x=>x.m.action==='play').length,0);
});

test('repeated connection requests serialize stream cleanup and acquisition',async()=>{
  const env=environment();
  const one=env.message({type:'Connect',identity,token:'code'});
  const two=env.message({type:'Disconnect'});
  const three=env.message({type:'Connect',identity,token:'code'});
  assert.ok((await one).ok);assert.ok((await two).ok);assert.ok((await three).ok);
  assert.deepEqual(env.offscreen.map(m=>m.type),['DisconnectStream','DisconnectStream','DisconnectStream']);
});

test('retired recorder configuration cannot disable native recording',async()=>{
  const env=environment();await env.connect();env.offscreen.length=0;
  await env.receive({type:'RecorderConfig',backend:'asbplayer'});
  assert.equal(env.offscreen.filter(m=>m.type==='DisconnectStream').length,0);
  await recording(env);
  assert.equal(env.offscreen.filter(m=>m.type==='StartRecording').length,1);
});
test('legacy reuse flag never skips fresh audio and screenshot',async()=>{
  const env=environment();await env.connect();
  const fingerprint=env.sent.find(m=>m.type==='PlaybackSnapshot').fingerprint;
  await env.receive({type:'CaptureRequest',operationId:'fresh',identity,fingerprint,start:10,end:12,reuse:true});
  assert.equal(env.frames.find(x=>x.m.type==='PrepareCapture').m.start,10);
  assert.equal(env.offscreen.filter(m=>m.type==='StartRecording').length,1);
  assert.equal(env.sent.filter(m=>m.reused).length,0);
});

test('episode adapters distinguish episodes from opaque player IDs and preserve series identity',()=>{
  const scope={URL};vm.runInNewContext(fs.readFileSync(path.join(__dirname,'../../browser-extension/episode-context.js'),'utf8'),scope);
  const parse=scope.subtitlePlayerEpisodeContext;
  const one=parse('https://www.miruro.to/watch/series/kimetsu-no-yaiba?ep=5');
  const two=parse('https://www.miruro.to/watch/series/kimetsu-no-yaiba?ep=6');
  assert.equal(one.seriesKey,two.seriesKey);assert.equal(two.episode,6);
  assert.equal(parse('https://www.miruro.to/watch/series/anime?ep=opaque-id'),null);
  const ani=parse('https://aniworld.to/anime/stream/kimetsu/staffel-2/episode-3');
  assert.equal(ani.season,2);assert.equal(ani.episode,3);
  assert.equal(parse('https://player.test/?id=145779'),null);
});

test('next episode player replacement stays in the bound tab and adopts its new document',async()=>{
  const env=environment();await env.connect();
  await env.message({type:'PlaybackSnapshot',videoId:'new-video',sequence:1,currentTime:0,duration:1447,rate:1,paused:true,mediaKey:'next-episode',width:1000,height:500},{...sender,documentId:'new-document'});
  await until(()=>env.sent.some(m=>m.type==='Bound'&&m.identity.documentId==='new-document'));
  const bound=env.sent.filter(m=>m.type==='Bound').at(-1);
  assert.equal(bound.identity.documentId,'new-document');assert.equal(bound.identity.tabId,1);
  env.frames.length=0;
  await env.receive({type:'PlayerCommand',operationId:'old',identity,action:'play'});
  assert.equal(env.frames.length,0);assert.equal(env.sent.at(-1).ok,false);
});

test('only bound video captions are fetched and caption redirects are blocked',async()=>{
  const env=environment();await env.connect();
  const fetches=[],fetch=env.chrome.fetch;env.chrome.fetch=async(url,options)=>{fetches.push({url,options});return fetch(url,options);};
  const nextSender={...sender,documentId:'new-document'};
  await env.message({type:'CaptionResource',videoId:'new-video',mediaKey:'next',url:'https://captions.test/en.vtt',language:'en',label:'English',priority:0},nextSender);
  await settle();assert.equal(fetches.length,0);
  await env.message({type:'PlaybackSnapshot',videoId:'new-video',sequence:1,currentTime:0,duration:1447,rate:1,paused:true,mediaKey:'next',width:1000,height:500},nextSender);
  await until(()=>env.sent.some(m=>m.type==='Bound'&&m.identity.videoId==='new-video'));
  await env.message({type:'CaptionResource',videoId:'new-video',mediaKey:'next',url:'https://captions.test/en.vtt',language:'en',label:'English',priority:0},nextSender);
  await until(()=>env.sent.some(m=>m.type==='CaptionText'&&m.identity.documentId==='new-document'));
  assert.equal(fetches.length,1);assert.equal(fetches[0].options.redirect,'error');assert.equal(fetches[0].options.credentials,'omit');
  const caption=env.sent.filter(m=>m.type==='CaptionText').at(-1);
  assert.equal(caption.identity.documentId,'new-document');assert.equal(caption.identity.videoId,'new-video');
});

test('opening the popup recovers scripts in existing frames and refreshes the video list',async()=>{
  const env=environment();await env.connect();
  const reply=await env.message({type:'ListVideos',tabId:1});
  assert.equal(reply.videos.length,1);assert.equal(env.scripts.length,2);
  assert.equal(env.scripts[0].target.tabId,1);assert.equal(env.scripts[0].target.allFrames,true);
  assert.deepEqual(Array.from(env.scripts[0].files),['caption-observer.js']);assert.equal(env.scripts[0].world,'MAIN');
  assert.deepEqual(Array.from(env.scripts[1].files),['episode-context.js','episode-navigation.js','content.js']);
});

test('the single visible video automatically connects without acquiring audio',async()=>{
  const env=environment();await settle();
  await env.message({type:'ListVideos',tabId:1});
  await env.message({type:'PlaybackSnapshot',videoId:'video',sequence:1,currentTime:10,duration:1000,rate:1,paused:true,mediaKey:'auto-episode',width:1000,height:500},sender);
  await until(()=>[...env.timers.values()].some(timer=>timer.delay===300));await env.fireTimers();
  await until(()=>env.socket);assert.equal(env.offscreen.filter(m=>m.type==='ConnectStream').length,0);
  env.socket.onopen();env.socket.onmessage({data:JSON.stringify({type:'Welcome'})});await settle();
  assert.equal(env.sent.find(m=>m.type==='Bound').identity.videoId,'video');
});

test('explicit disconnect keeps automatic reconnection paused',async()=>{
  const env=environment();await env.connect();await env.message({type:'ListVideos',tabId:1});
  await env.message({type:'Disconnect'});env.sent.length=0;
  await env.message({type:'PlaybackSnapshot',videoId:'video',sequence:2,currentTime:11,duration:1000,rate:1,paused:true,mediaKey:'episode',width:1000,height:500},sender);
  await settle();await env.fireTimers();
  assert.equal((await env.message({type:'ListVideos',tabId:1})).autoEnabled,false);
  assert.equal(env.sent.length,0);
});

test('a refused bridge connection stays retryable until the app starts',async()=>{
  const env=environment();await env.connect();const first=env.socket;
  first.onerror();first.onclose({code:1006});
  assert.match((await env.message({type:'ListVideos',tabId:1})).status,/Waiting for SubtitlePlayer/);
  await env.fireTimers();assert.notEqual(env.socket,first);
  env.socket.onopen();env.socket.onmessage({data:JSON.stringify({type:'Welcome'})});await settle();
  assert.equal((await env.message({type:'ListVideos',tabId:1})).status,'Connected');
});

test('an offline desktop is retried without constructing refused WebSockets',async()=>{
  const env=environment(),healthy=env.chrome.fetch;
  env.chrome.fetch=async()=>{throw Error('Connection refused');};
  assert.equal((await env.message({type:'Connect',identity,token:'code'})).ok,true);
  assert.equal(env.socket,undefined);
  assert.match((await env.message({type:'ListVideos',tabId:1})).status,/Start the desktop app/);
  await env.fireTimers();assert.equal(env.socket,undefined);
  env.chrome.fetch=healthy;await env.fireTimers();await until(()=>env.socket);
  env.socket.onopen();env.socket.onmessage({data:JSON.stringify({type:'Welcome'})});await settle();
  assert.equal((await env.message({type:'ListVideos',tabId:1})).status,'Connected');
});

test('a different local service is never sent the pairing token',async()=>{
  const env=environment();env.chrome.fetch=async()=>({ok:true,json:async()=>({service:'other',version:1})});
  await env.message({type:'Connect',identity,token:'secret'});
  assert.equal(env.socket,undefined);assert.equal(env.sent.length,0);
});

test('same-tab reconnect and repeated enable preserve the existing native stream',async()=>{
  const env=environment();await env.connect();const socket=env.socket;
  env.offscreen.length=0;
  await env.message({type:'Connect',identity,token:'code'});
  await env.message({type:'EnableNativeRecording',identity});
  assert.equal(env.socket,socket);
  assert.equal(env.offscreen.filter(m=>['ConnectStream','DisconnectStream'].includes(m.type)).length,0);
  assert.equal((await env.message({type:'ListVideos',tabId:1})).nativeEnabled,true);
});

test('a replacement episode publishes recorder readiness under its new document identity',async()=>{
  const env=environment();await env.connect();env.offscreen.length=0;
  await env.message({type:'PlaybackSnapshot',videoId:'next-video',sequence:1,currentTime:0,duration:1447,rate:1,paused:true,mediaKey:'next-episode',width:1000,height:500},{...sender,documentId:'new-document'});
  await until(()=>env.sent.some(m=>m.type==='RecorderState'&&m.identity?.documentId==='new-document'));
  assert.equal(env.sent.filter(m=>m.type==='RecorderState').at(-1).enabled,true);
  assert.equal(env.offscreen.filter(m=>m.type==='DisconnectStream').length,0);
});

test('loss of tab audio disables readiness and aborts recording without resuming',async()=>{
  const env=environment();await env.connect();await recording(env);
  env.stopStream();
  await env.message({type:'NativeRecordingStopped',tabId:1});await settle();
  assert.equal(env.sent.filter(m=>m.type==='RecorderState').at(-1).enabled,false);
  assert.equal(env.frames.filter(f=>f.m.action==='play').length,0);
  assert.equal(env.sent.at(-1).ok,false);
});

test('delayed stop from an old stream cannot disable or cancel its live replacement',async()=>{
  const env=environment();await env.connect();await recording(env);
  await env.message({type:'NativeRecordingStopped',tabId:1});await settle();
  assert.equal(env.sent.filter(m=>m.type==='RecorderState').at(-1).enabled,true);
  assert.equal(env.offscreen.filter(m=>m.type==='CancelRecording').length,0);
  assert.equal(env.sent.filter(m=>m.type==='CaptureResult').length,0);
});

test('recorder probe reports live tab audio without reacquiring permission or controlling playback',async()=>{
  const env=environment();await env.connect();env.frames.length=0;env.offscreen.length=0;
  await env.receive({type:'RecorderProbe',identity});
  assert.equal(env.sent.filter(m=>m.type==='RecorderState').at(-1).enabled,true);
  assert.deepEqual(env.offscreen.map(m=>m.type),['StreamState']);
  assert.equal(env.frames.length,0);
  env.stopStream();await env.receive({type:'RecorderProbe',identity});
  assert.equal(env.sent.filter(m=>m.type==='RecorderState').at(-1).enabled,false);
});

for(const [backend,enabled,expected]of [['native',false,1],['native',true,0],['asbplayer',false,0]]){
  test(`opening popup auto-enables native once: backend ${backend}, enabled ${enabled}`,async()=>{
    const elements={};
    for(const id of ['token','native','video','connect','status','disconnect'])elements[id]={value:'',options:[],replaceChildren(){this.options=[];},append(option){this.options.push(option);this.value=option.value;}};
    const requests=[],intervals=[];let nativeEnabled=enabled;
    const scope={document:{querySelector:selector=>elements[selector.slice(1)],createElement:()=>({})},setInterval:fn=>intervals.push(fn),
      chrome:{tabs:{query:async()=>[{id:1}]},storage:{local:{get:async()=>({})}},runtime:{sendMessage:async m=>{
        requests.push(m);
        if(m.type==='EnableNativeRecording'){nativeEnabled=true;return {ok:true};}
        return {backend,nativeEnabled,selected:identity,status:'Connected',autoEnabled:true,videos:[{identity,width:1000,height:500,duration:1000}]};
      }}}};
    await vm.runInNewContext('(async()=>{'+fs.readFileSync(path.join(__dirname,'../../browser-extension/popup.js'),'utf8')+'})()',scope);
    await intervals[0]();await intervals[0]();
    assert.equal(requests.filter(m=>m.type==='EnableNativeRecording').length,expected);
    if(backend==='native')assert.equal(elements.native.textContent,'Native recording enabled');
  });
}

test('captured player fullscreen expands the browser and restores its previous size',async()=>{
  const env=environment();await env.connect();
  await env.message({type:'FullscreenChanged',fullscreen:true},sender);await settle();
  assert.equal(env.browserWindow.state,'fullscreen');assert.equal(env.windowChanges[0].id,5);
  await env.message({type:'FullscreenChanged',fullscreen:false},sender);await settle();
  assert.equal(env.browserWindow.state,'maximized');
});

test('fullscreen belonging to another video tab or document cannot resize the watching window',async()=>{
  const env=environment();await env.connect();
  await env.message({type:'FullscreenChanged',fullscreen:true},{...sender,tab:{id:99}});
  await env.message({type:'FullscreenChanged',fullscreen:true},{...sender,documentId:'other-doc'});await settle();
  assert.equal(env.windowChanges.length,0);
});

test('preexisting browser fullscreen is preserved on player fullscreen exit',async()=>{
  const env=environment();await env.connect();env.browserWindow.state='fullscreen';
  await env.message({type:'FullscreenChanged',fullscreen:true},sender);await settle();
  await env.message({type:'FullscreenChanged',fullscreen:false},sender);await settle();
  assert.equal(env.windowChanges.length,0);assert.equal(env.browserWindow.state,'fullscreen');
});

test('a replaced fullscreen frame cannot leave the new episode stuck in browser fullscreen',async()=>{
  const env=environment();await env.connect();
  await env.message({type:'FullscreenChanged',fullscreen:true},sender);await settle();
  assert.equal(env.browserWindow.state,'fullscreen');
  await env.message({type:'PlaybackSnapshot',videoId:'next-video',sequence:1,currentTime:0,duration:1447,rate:1,paused:true,mediaKey:'next-episode',width:1000,height:500,fullscreen:false},{...sender,documentId:'new-document'});
  await until(()=>env.browserWindow.state==='maximized');
  assert.equal(env.sent.filter(m=>m.type==='Bound').at(-1).identity.documentId,'new-document');
});

test('nested fullscreen remains expanded until both frames exit; manual restore takes priority',async()=>{
  const env=environment();await env.connect();
  const outer={tab:{id:1},documentId:'outer',frameId:0};
  await env.message({type:'FullscreenChanged',fullscreen:true},sender);
  await env.message({type:'FullscreenChanged',fullscreen:true},outer);await settle();
  await env.message({type:'FullscreenChanged',fullscreen:false},sender);await settle();
  assert.equal(env.browserWindow.state,'fullscreen');
  env.browserWindow.state='normal'; // Manual F11/restore supersedes automatic state.
  await env.message({type:'FullscreenChanged',fullscreen:false},outer);await settle();
  assert.equal(env.browserWindow.state,'normal');assert.equal(env.windowChanges.length,1);
});

test('screenshot uses the bound browser window and resumes only after cropping succeeds',async()=>{
  const env=environment();await env.connect();await recording(env);
  const captures=[];env.chrome.tabs.captureVisibleTab=async(window,options)=>{captures.push({window,options});return 'data:image/png;base64,picture';};
  await env.message({type:'CaptureScreenshot',operationId:'capture'},sender);await settle();
  assert.equal(captures.length,1);assert.equal(captures[0].window,5);
  assert.equal(env.offscreen.filter(m=>m.type==='StoreScreenshot').length,1);
  assert.equal(env.frames.filter(f=>f.m.type==='CaptureCheckpoint').length,1);
  assert.equal(env.frames.filter(f=>f.m.type==='ScreenshotReady').length,1);
});

test('an inactive bound tab never captures another tab and never resumes',async()=>{
  const env=environment();await env.connect();await recording(env);
  env.chrome.tabs.get=async id=>({id,active:false,windowId:5});
  env.chrome.tabs.captureVisibleTab=async()=>{throw Error('Must not capture');};
  await env.message({type:'CaptureScreenshot',operationId:'capture'},sender);await settle();
  assert.equal(env.offscreen.filter(m=>m.type==='StoreScreenshot').length,0);
  assert.equal(env.frames.filter(f=>f.m.type==='ScreenshotReady').length,0);
  assert.equal(env.sent.at(-1).ok,false);assert.match(env.sent.at(-1).error,/selected/);
});

test('abort during a delayed screenshot discards the image and does not resume',async()=>{
  const env=environment();await env.connect();await recording(env);
  let release;env.chrome.tabs.captureVisibleTab=()=>new Promise(resolve=>release=resolve);
  await env.message({type:'CaptureScreenshot',operationId:'capture'},sender);await settle();
  await env.message({type:'CaptureAborted',operationId:'capture',error:'User sought'},sender);await settle();
  release('data:image/png;base64,picture');await settle();
  assert.equal(env.offscreen.filter(m=>m.type==='StoreScreenshot').length,0);
  assert.equal(env.frames.filter(f=>f.m.type==='ScreenshotReady').length,0);
});


test('a late command acknowledgement never applies the previous episode clock to its replacement',async()=>{
  const env=environment();await env.connect();
  const original=env.chrome.tabs.sendMessage;
  let release;
  env.chrome.tabs.sendMessage=async(tab,m,target)=>{
    if(m.type==='PlayerCommand')await new Promise(resolve=>{release=resolve;});
    return original(tab,m,target);
  };
  const command=env.receive({type:'PlayerCommand',operationId:'old-seek',identity,action:'seek',time:30});
  await until(()=>release);
  await env.message({type:'PlaybackSnapshot',videoId:'next-video',sequence:1,currentTime:0,duration:1447,rate:1,paused:true,mediaKey:'next-episode',width:1000,height:500},{...sender,documentId:'new-document'});
  await until(()=>env.sent.some(m=>m.type==='Bound'&&m.identity.documentId==='new-document'));
  release();await command;
  await until(()=>env.sent.some(m=>m.type==='CommandAck'&&m.operationId==='old-seek'));
  const ack=env.sent.find(m=>m.type==='CommandAck'&&m.operationId==='old-seek');
  assert.equal(ack.ok,false);assert.equal(ack.state,undefined);
});


test('a refused subtitle URL is attempted once and stops further external caption requests for that video',async()=>{
  const env=environment();await env.connect();
  const calls=[];
  env.chrome.fetch=async(url,options)=>{calls.push(url);throw Error('Blocked by browser protection');};
  const resource={type:'CaptionResource',videoId:'video',mediaKey:'episode',url:'https://captions.test/en.vtt',language:'en',label:'English',priority:0};
  for(let i=0;i<20;i++)await env.message(resource,sender);
  await until(()=>env.sent.some(m=>m.type==='CaptionUnavailable'));
  for(let i=0;i<20;i++)await env.message({...resource,url:'https://other-captions.test/de.vtt',language:'de',priority:20},sender);
  await settle();
  assert.deepEqual(calls,['https://captions.test/en.vtt']);
  const errors=env.sent.filter(m=>m.type==='CaptionUnavailable');
  assert.equal(errors.length,1);assert.match(errors[0].error,/captions.test/);assert.match(errors[0].error,/Automatic URL requests stopped/);
  const before=env.sent.length;
  await env.message({type:'CaptionIntervals',videoId:'video',intervals:Array.from({length:8},(_,i)=>[i*5+1,i*5+2]),language:'en'},sender);
  await until(()=>env.sent.at(-1).type==='CaptionIntervals');
  assert.equal(env.sent.at(-1).type,'CaptionIntervals');assert.equal(env.sent.length,before+1);
});

test('passive timing is merged, cached for reconnect and cannot cross media identities',async()=>{
  const env=environment();await env.connect();
  const intervals=Array.from({length:12},(_,i)=>[i*7+1,i*7+3]);
  const message={type:'CaptionIntervals',videoId:'video',mediaKey:'episode',language:'en',priority:0,intervals:intervals.slice(0,8)};
  await env.message(message,sender);await until(()=>env.sent.some(m=>m.type==='CaptionIntervals'));
  await env.message({...message,intervals:intervals.slice(4)},sender);
  await until(()=>env.sent.filter(m=>m.type==='CaptionIntervals').at(-1).intervals.length===12);
  const before=env.sent.filter(m=>m.type==='CaptionIntervals').length;
  await env.message({...message,mediaKey:'previous-episode'},sender);await settle();
  assert.equal(env.sent.filter(m=>m.type==='CaptionIntervals').length,before);
  await env.message({type:'Connect',identity},{});await settle();
  assert.equal(env.sent.filter(m=>m.type==='CaptionIntervals').at(-1).intervals.length,12);
  assert.equal(env.sent.filter(m=>m.type==='PlayerCommand').length,0);
});


test('an old media caption announcement cannot fetch a URL after the episode changed',async()=>{
  const env=environment();await env.connect();
  const calls=[];env.chrome.fetch=async url=>{calls.push(url);throw Error('Must not fetch stale resource');};
  await env.message({type:'CaptionResource',videoId:'video',mediaKey:'old-episode',url:'https://captions.test/old.vtt',language:'en',label:'English'},sender);
  await settle();await settle();
  assert.deepEqual(calls,[]);
});


test('Netflix bridge only executes in the bound document and checks episode identity',async()=>{
  const env=environment();await env.connect();
  env.chrome.scripting.executeScript=async value=>{env.scripts.push(value);return [{result:{ok:true}}];};
  const request={type:'NetflixSeek',videoId:'video',mediaKey:'episode',time:19,source:'blob:video',page:'https://www.netflix.com/watch/123'};
  const netflixSender={...sender,url:request.page};
  assert.equal((await env.message(request,netflixSender)).ok,true);
  const script=env.scripts.at(-1);
  assert.equal(script.world,'MAIN');assert.deepEqual([...script.target.documentIds],['doc']);
  assert.equal(script.target.tabId,1);assert.equal(script.args[0].time,19);
  const before=env.scripts.length;
  for(const [m,s] of [[request,{...netflixSender,documentId:'old'}],[{...request,mediaKey:'other'},netflixSender],[request,{...netflixSender,url:'https://netflix.com.attacker.test/'}]]){
    assert.equal((await env.message(m,s)).ok,false);
  }
  assert.equal(env.scripts.length,before);
});

test('Netflix adapter uses milliseconds once and refuses missing or ambiguous sessions',async()=>{
  const env=environment();await env.connect();
  env.chrome.scripting.executeScript=async value=>{env.scripts.push(value);return [{result:{ok:true}}];};
  const page='https://www.netflix.com/watch/123';
  await env.message({type:'NetflixSeek',videoId:'video',mediaKey:'episode',time:19,source:'blob:video',page},{...sender,url:page});
  const fn=env.scripts.at(-1).func;
  const calls=[];
  const player={getCurrentTime:()=>20000,seek:ms=>calls.push(ms)};
  const api={getAllPlayerSessionIds:()=>['one'],getVideoPlayerBySessionId:()=>player};
  const video={isConnected:true,currentSrc:'blob:video',get currentTime(){return 20;},set currentTime(_){throw Error('Unsafe raw seek');},getBoundingClientRect:()=>({width:800})};
  const scope={location:{href:page,hostname:'www.netflix.com'},document:{querySelectorAll:()=>[video]},netflix:{appContext:{state:{playerApp:{getAPI:()=>({videoPlayer:api})}}}}};
  const run=()=>vm.runInNewContext('('+fn.toString()+')('+JSON.stringify({time:19,source:'blob:video',page})+')',scope);
  assert.equal(run().ok,true);assert.deepEqual(calls,[19000]);
  api.getAllPlayerSessionIds=()=>['one','two'];
  assert.throws(run,/safely/);assert.equal(calls.length,1);
  scope.netflix=undefined;assert.throws(run,/unavailable/);assert.equal(calls.length,1);
});

test('media labels use the Netflix player title and never treat opaque IDs as episodes',()=>{
  const scope={URL};vm.runInNewContext(fs.readFileSync(path.join(__dirname,'../../browser-extension/episode-context.js'),'utf8'),scope);
  const doc={title:'Netflix',querySelector:selector=>selector==='[data-uia="video-title"]'?{textContent:'Shrek'}:null};
  const movie=scope.subtitlePlayerMediaContext('https://www.netflix.com/watch/60020686',doc);
  assert.equal(movie.title,'Shrek');assert.equal(movie.kind,'movie');assert.equal(movie.episode,null);
  doc.querySelector=()=>null;
  assert.equal(scope.subtitlePlayerMediaContext('https://www.netflix.com/watch/60020686',doc),null);
  doc.title='Watch Demon Slayer - Miruro';
  const anime=scope.subtitlePlayerMediaContext('https://www.miruro.to/watch/series?ep=7',doc);
  assert.equal(anime.kind,'episode');assert.equal(anime.episode,7);
  doc.querySelector=selector=>selector==='[data-uia="video-title"]'?{textContent:'Anime S2:E3 Episode name'}:null;
  assert.equal(scope.subtitlePlayerMediaContext('https://www.netflix.com/watch/987',doc).episode,3);
});

test('Netflix paused metadata selects the numbered episode and keeps a stable series key',()=>{
  const scope={URL};vm.runInNewContext(fs.readFileSync(path.join(__dirname,'../../browser-extension/episode-context.js'),'utf8'),scope);
  let episode='Baseball Time: Ep. 2',season='Season 1';
  const overlay={querySelector:selector=>({textContent:selector==='h2'?'Assassination Classroom':selector.includes('episode')?episode:season})};
  const doc={querySelector:selector=>selector==='[data-uia="evidence-overlay"]'?overlay:null};
  const two=scope.subtitlePlayerMediaContext('https://www.netflix.com/watch/80045950',doc);
  assert.equal(two.title,'Assassination Classroom');assert.equal(two.episode,2);assert.equal(two.season,1);assert.equal(two.kind,'episode');
  episode='Karma Time: Ep. 3';
  const three=scope.subtitlePlayerMediaContext('https://www.netflix.com/watch/80045951',doc);
  assert.equal(three.episode,3);assert.equal(three.seriesKey,two.seriesKey);assert.notEqual(three.pageKey,two.pageKey);
  episode='Folge 4';season='Staffel 2';
  const german=scope.subtitlePlayerMediaContext('https://www.netflix.com/watch/80045952',doc);
  assert.equal(german.episode,4);assert.equal(german.season,2);
});
