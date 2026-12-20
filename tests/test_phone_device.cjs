const assert = require('node:assert/strict');
const fs = require('node:fs'), path = require('node:path'), vm = require('node:vm');
const src = name => fs.readFileSync(path.join(__dirname,'../src/jshi/app',name),'utf8');
const box = vm.createContext({atob, performance, setTimeout, clearTimeout, console});
vm.runInContext(src('phone_camera.js') + '\nglobalThis.Camera = PhoneCamera;', box);
vm.runInContext(src('phone_playback.js') + '\nglobalThis.Player = PhonePlayback;', box);

async function main() {
  const receipts=[],sources=[];
  const audio={currentTime:0,state:'running',destination:{},createBuffer(_channels,n,rate){
    return {duration:n/rate,getChannelData:()=>new Float32Array(n)};
  },createBufferSource(){
    const node={connect(){},disconnect(){},start(at,offset){Object.assign(this,{at,offset});},stop(){this.stopped=true;}};
    sources.push(node);return node;
  }};
  const player=new box.Player(audio,e=>receipts.push([e.phase,e.segment]));
  const event=(type,fields={})=>player.handle({type,reply_id:'reply',...fields});
  event('reply');const chunk={rate:16000,pcm:Buffer.alloc(3200).toString('base64')};
  event('audio',{...chunk,segment:0});assert.equal(sources.length,0);
  assert.equal(player.speaking,false,'queued audio is not speech yet');
  player.enabled=true;player.pump();event('audio',{...chunk,segment:1});
  assert.equal(sources[1].at,.1);assert.deepEqual(receipts,[['started',0]]);
  event('segment_end',{segment:0});event('segment_end',{segment:1});
  event('audio_end');assert.equal(player.speaking,true,'transport end is not playback end');
  player.shape=3;
  audio.currentTime=.03;event('pause',{permit_seq:2,reason_id:'speech'});
  assert.equal(player.speaking,false);assert.equal(player.shape,null);
  assert.ok(sources.every(n=>n.stopped));event('resume',{permit_seq:1});assert.equal(sources.length,2);
  audio.currentTime=.10;event('resume',{permit_seq:3,cleared:['speech']});
  assert.equal(sources[2].offset,.03);audio.currentTime=.18;
  assert.equal(player.speaking,true,'second source is playing despite delayed onended');
  sources[2].onended();
  audio.currentTime=.30;
  assert.equal(player.speaking,false,'no mouth movement after last sample');
  sources[3].onended();
  assert.deepEqual(receipts,[['started',0],['completed',0],['started',1],['completed',1]]);
  event('stop');event('audio',{...chunk,segment:2});assert.equal(sources.length,4);
  event('reply');event('audio',{...chunk,segment:0});player.shape=5;
  event('block_next',{reason_id:'hold'});
  assert.equal(player.speaking,true,'blocking the next chunk does not pause the current one');
  event('stop');assert.equal(player.speaking,false);assert.equal(player.shape,null);
  let coords;
  box.paintMask({fillRect(...args){coords=args;}}, {x:.125,y:.22,w:.43,h:.42}, 101,101);
  assert.deepEqual(coords,[12,22,45,43], 'mask expands to cover partial edge pixels');
  let finish, requests = 0;
  box.AbortController = AbortController; box.fetch = async()=>{ requests++;return {ok:true}; };
  const camera = Object.create(box.Camera.prototype);
  Object.assign(camera,{revision:1,sending:true,ui:()=>({value:'2'}),canvas:{toBlob(cb){finish=cb;}}});
  const encoding = camera.send(0,{minInterval:1,congested:()=>false});
  camera.pause(); finish({}); await encoding;
  assert.equal(requests,0,'old unmasked JPEG cannot leave the device after a mask edit');

  const state = {online:true, stream:'audio-a', camera:'capture-a', minInterval:1, congested:()=>false,
    reportCamera:(_text,sending)=>events.push('report:'+sending)};
  const events = [], nodes = new Map();
  const track = {muted:false, getSettings:()=>({deviceId:'back'}), stop(){}};
  const stream = {getTracks:()=>[track], getVideoTracks:()=>[track]};
  const paint = {drawImage(){events.push('draw');}, fillRect(){events.push('mask');}, clearRect(){}};
  const ui = id => {
    if (!nodes.has(id)) nodes.set(id, {style:{setProperty(){}}, options:[], setAttribute(){}});
    return nodes.get(id);
  };
  ui('resolution').value='640';
  ui('preview').getContext=()=>paint;
  Object.assign(ui('sensor'), {currentTime:1,readyState:2,videoWidth:640,videoHeight:480,
    play:async()=>{},pause(){},requestVideoFrameCallback(){},cancelVideoFrameCallback(){}});
  box.screen = {orientation:{angle:0}};
  box.window = {innerHeight:800,innerWidth:400};
  box.navigator = {mediaDevices:{getUserMedia:async()=>stream}};
  const notices=[];
  const capture = new box.Camera(ui,()=>state,text=>notices.push(text),{
    publish(_canvas,token){events.push(token);}, close(){events.push('close');}
  });
  capture.send=()=>events.push('upload');
  await capture.open();
  try {
    capture.masks=[{x:0,y:0,w:0.2,h:0.2}];
    const frame=()=>{ui('sensor').currentTime+=1;capture.draw();};
    capture.request(true);frame();
    assert.deepEqual(events.filter(e=>!e.startsWith('report:')).slice(-4),['draw','mask','capture-a','upload']);
    track.muted=true;track.onmute();frame();
    assert.equal(capture.sending,false);
    assert.equal(capture.pendingSend,true);
    track.muted=false;events.length=0;
    ui('sensor').currentTime-=1;
    capture.draw();
    assert.ok(!events.includes('capture-a'), 'do not republish the pre-interruption frame');
    frame();
    assert.deepEqual(events.filter(e=>!e.startsWith('report:')).slice(-4),['draw','mask','capture-a','upload']);
    track.muted=true;track.onmute();ui('sendFrame').onclick();
    track.muted=false;frame();capture.request(true);frame();
    assert.equal(capture.sending,false,'manual pause survives unmute and a desktop request');
    ui('sendFrame').onclick();frame();assert.equal(capture.sending,true);
    let recordings=0, canceled=0;
    const maskedStream={};
    ui('preview').captureStream=()=>maskedStream;
    state.videoReview=true;
    box.RecentVideoRecorder={open(input){
      assert.equal(input,maskedStream);
      if(capture.masks.length)assert.ok(events.lastIndexOf('mask')>events.lastIndexOf('draw'));
      recordings++;return {active:true,run:'test-run',stop(){canceled++;}};
    }};
    capture.pause();capture.request(true);frame();
    assert.equal(recordings,1);
    track.muted=true;track.onmute();box.screen.orientation.angle=90;track.muted=false;frame();
    assert.equal(canceled,1);
    assert.equal(capture.sending,false,'changed orientation needs new mask confirmation');
    assert.equal(ui('confirmFrame').hidden,false);
    ui('confirmFrame').onclick();frame();assert.equal(capture.sending,true);
    assert.equal(ui('confirmFrame').hidden,true);
    capture.request(false);frame();
    assert.equal(capture.sending,false,'a canceled request cannot restart on the next frame');
    capture.request(true);ui('confirmFrame').onclick();frame();
    events.length=0;
    const priorEpoch=capture.epoch;
    ui('resolution').value='320';ui('resolution').onchange();frame();
    assert.equal(ui('preview').width,320);
    assert.equal(capture.epoch,priorEpoch);
    assert.equal(capture.sending,true);
    assert.equal(events.includes('close'),false);
    assert.equal(recordings,4,'recorder restarted on the resized canvas');
    events.length=0;
    let calls=0;
    let resumed=0;
    state.ctx={state:'running',resume:async()=>{resumed++;state.ctx.state='running';}};
    box.navigator.mediaDevices.getUserMedia=async options=>{
      calls++;assert.equal(options.audio,false);assert.equal(options.video.facingMode.exact,'user');return stream;
    };
    await ui('switchLens').onclick();
    assert.equal(capture.sending,false);
    assert.ok(!events.includes('upload'),'no image before the new sensor delivers');
    track.muted=true;track.onmute();frame();track.muted=false;
    state.ctx.state='interrupted';
    frame();assert.equal(capture.sending,true);
    assert.equal(resumed,2,'resume interrupted audio when the new sensor starts');
    assert.equal(calls,1);
    assert.equal(capture.actualLens,'user');
    assert.equal(state.stream,'audio-a');
    assert.equal(state.camera,'capture-a');
    assert.ok(events.includes('upload'));
    assert.ok(!events.some(e=>['close','capture-a','report:false'].includes(e)),'keep the same preview connection');
    box.navigator.mediaDevices.getUserMedia=async options=>{
      if(options.video.facingMode.exact==='environment')throw Error('busy');
      return stream;
    };
    await capture.flip();frame();
    assert.equal(capture.actualLens,'user');assert.equal(capture.sending,true);
    assert.match(notices.at(-1),/已恢复原镜头/);
    box.navigator.mediaDevices.getUserMedia=async()=>stream;
    capture.masks=[{x:0,y:0,w:.3,h:.5}];
    await capture.flip();frame();
    assert.equal(capture.sending,false,'a private mask on the prior view requires review');
    assert.equal(ui('confirmFrame').hidden,false);
    ui('confirmFrame').onclick();frame();assert.equal(capture.sending,true);
    ui('sendFrame').onclick();await capture.flip();frame();
    assert.equal(capture.sending,false,'manual pause survives lens change');
    ui('resolution').onchange();frame();assert.equal(capture.sending,false);
    ui('confirmFrame').onclick();frame();
    let resolveLens;
    box.navigator.mediaDevices.getUserMedia=()=>new Promise(r=>{resolveLens=r;});
    const opening=capture.flip();
    capture.request(false);
    resolveLens(stream);await opening;frame();
    assert.equal(capture.sending,false,'desktop stop wins over a late lens');
    capture.request(true);frame();
    capture.request(false);
    capture.blocked=true;capture.request(true);frame();assert.equal(capture.sending,false);
  } finally {capture.close();}
  console.log('Phone: masked pixels, cancelled uploads, desktop camera control and local privacy override passed');
}
main().catch(e=>{console.error(e);process.exitCode=1;});

// A native AEC flag is permission to use the OS filter, not proof the room is echo-free.
async function checkPhoneDuplex(){
  const sent=[],links=[];
  const settings={echoCancellation:true,deviceId:'only-on-device'};
  const track={getSettings:()=>settings,stop(){}};
  class AudioNode {
    constructor(){this.gain={};}
    connect(target,output=0,input=0){links.push([this,target,input]);return target;}
    disconnect(){}
  }
  const micSource=new AudioNode(),destination=new AudioNode();
  const ctx={state:'running',currentTime:0,destination,resume:async()=>{},createGain:()=>new AudioNode(),
    createMediaStreamSource:()=>micSource,audioWorklet:{addModule:async()=>{}}};
  const element={classList:{toggle(){}},setAttribute(){},options:[]};
  class Socket {
    static OPEN=1;
    constructor(){this.readyState=1;this.bufferedAmount=0;}
    send(v){sent.push(v);}
    receive(type, fields={}){this.onmessage({data:JSON.stringify({type,stream:'test',...fields})});}
  }
  let activity;
  const scope=vm.createContext({performance,atob,setTimeout,clearTimeout, WebSocket:Socket,location:{host:'phone.test'},
    document:{getElementById:()=>element,addEventListener(){}},
    window:{isSecureContext:true,addEventListener(){}},fetch:async()=>({ok:true,json:async()=>({server_time:0,paired:true})}),
    DevicePreview:class{},PhoneCamera:class{render(){} pause(){}},PhoneFace:class{
      constructor(ui, options){activity=options.activity;}
      status(){}
    },navigator:{mediaDevices:{getUserMedia:async()=>({
      getTracks:()=>[track],getAudioTracks:()=>[track]})}},AudioWorkletNode:class extends AudioNode{
      constructor(ctx,name,opts){super();this.options=opts;this.port={};}
    },ctx});
  vm.runInContext(src('phone_playback.js')+'\n'+src('phone.js'),scope);
  await new Promise(resolve=>setImmediate(resolve));
  await vm.runInContext("connect(ctx);clearTimeout(device.deadline);startMic(device,'test')",scope);
  const s=vm.runInContext('device',scope);
  const start=sent.filter(x=>typeof x==='string').map(JSON.parse).find(e=>e.type==='started');
  assert.ok(start.echo_reference && start.display_activity);
  const idle={listening:false,thinking:false,speaking:false,shape:null};
  s.ws.receive('phone_listening',{stream:'old',active:true});
  s.ws.receive('thinking',{stream:'old'});
  assert.deepEqual({...activity()},idle);
  s.ws.receive('phone_listening',{active:true});
  assert.equal(activity().listening,true);
  s.ws.receive('phone_listening',{active:false});
  s.ws.receive('thinking');
  s.ws.receive('turn_complete',{stream:'old'});
  assert.deepEqual({...activity()},{...idle,thinking:true});
  s.ws.receive('turn_complete');
  assert.deepEqual({...activity()},idle);
  s.ws.receive('playback',{event:{type:'reply',reply_id:'r'}});
  assert.equal(activity().speaking,false);
  s.player.chunks.push({source:{stop(){},disconnect(){}},at:0,buffer:{duration:1},offset:0});
  s.player.shape=0;
  assert.deepEqual({...activity()},{...idle,speaking:true,shape:0});
  s.player.shape=-1;
  assert.equal(activity().shape,-1,'an analyzed silence is distinct from a missing analyzer');
  ctx.state='interrupted';ctx.onstatechange();
  assert.deepEqual({...activity()},idle);
  ctx.state='running';ctx.onstatechange();
  assert.deepEqual({...activity()},{...idle,speaking:true});
  s.ws.receive('playback',{event:{type:'stop',reply_id:'r'}});
  assert.deepEqual({...activity()},idle);
  assert.equal(s.worklet.options.numberOfInputs,2);
  assert.ok(links.some(([from,to,i])=>from===s.speaker && to===s.worklet && i===1));
  assert.ok(links.some(([from,to,i])=>from===micSource && to===s.worklet && i===0));
  assert.equal(s.player.destination,s.speaker);
  const pcm=new ArrayBuffer(640),reference=new ArrayBuffer(644);
  s.worklet.port.onmessage({data:{pcm,reference,level:.5}});
  assert.deepEqual(sent.slice(-2),[reference,pcm]);
  const clocks=()=>sent.filter(v=>typeof v==='string').map(JSON.parse).filter(v=>v.type==='audio_clock');
  assert.deepEqual(clocks()[0].track_settings,{echoCancellation:true});
  assert.equal(clocks()[0].reference_frames_sent,0);
  s.frames=249;s.worklet.port.onmessage({data:{pcm,level:0}});
  assert.equal(clocks()[1].reference_frames_sent,1);assert.ok(!('track_settings' in clocks()[1]));
  settings.echoCancellation=false;s.frames=499;s.worklet.port.onmessage({data:{pcm,level:0}});
  assert.deepEqual(clocks()[2].track_settings,{echoCancellation:false});
  track.getSettings=()=>{throw new Error('settings unavailable');};
  s.frames=749;s.worklet.port.onmessage({data:{pcm,level:0}});
  assert.deepEqual(clocks()[3].track_settings,{});assert.equal(clocks()[3].reference_frames_sent,1);
  const playerBefore=s.player,workletBefore=s.worklet;
  s.lastSwitch=performance.now();
  track.onended();
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(s.player,playerBefore);
  assert.equal(s.worklet,workletBefore);
  assert.equal(s.stream,'test');
  assert.equal(s.micError,false);
  assert.equal(links.filter(([from,to])=>from===micSource&&to===workletBefore).length,2);
  s.ws.bufferedAmount=18000;
  s.worklet.port.onmessage({data:{pcm,level:0}});
  s.ws.bufferedAmount=0;
  s.worklet.port.onmessage({data:{pcm,level:0}});
  assert.equal(s.stream,'test','transient burst should not close the conversation');
  s.ws.receive('thinking');
  s.ws.receive('phone_listening',{active:true});
  s.ws.receive('standby');
  assert.deepEqual({...activity()},idle);
}
checkPhoneDuplex().catch(e=>{console.error(e);process.exitCode=1;});

async function checkHandsetCalls(){
  const nodes=new Map(), calls=[];
  const ui=id=>{
    if(!nodes.has(id))nodes.set(id,{classList:{toggle(){}},setAttribute(){}});
    return nodes.get(id);
  };
  class Socket {
    static OPEN=1;
    constructor(url){this.url=url;this.readyState=0;this.sent=[];calls.push(this);}
    send(message){this.sent.push(message);}
  }
  const scope=vm.createContext({WebSocket:Socket,setTimeout,clearTimeout,location:{host:'phone.test'},
    document:{getElementById:ui,addEventListener(){}},window:{addEventListener(){}},navigator:{},
    DevicePreview:class{},PhoneCamera:class{render(){} close(){this.closed=true;}},
    PhoneFace:class{status(){}},fetch:async()=>({ok:true,json:async()=>({voice_state:'available'})})});
  vm.runInContext(src('phone.js'),scope);
  await new Promise(resolve=>setImmediate(resolve));
  vm.runInContext("device={online:true,minInterval:2,ctx:{state:'running',resume:async()=>{}}};render()",scope);
  assert.equal(ui('callControls').hidden,true);
  const panel=ui('settings');
  panel.hidden=true;panel.showModal=()=>panel.open=true;panel.close=()=>panel.open=false;
  ui('options').onclick();
  panel.onclick({target:ui('resolution')});assert.equal(panel.hidden,false);
  panel.onclick({target:panel});assert.equal(panel.hidden,true);
  ui('options').onclick();panel.oncancel();assert.equal(panel.hidden,true);
  ui('startVoice').onclick();
  assert.equal(calls.length,0);
  vm.runInContext("info.mobile_calls=true;render()",scope);
  assert.equal(ui('callControls').hidden,false);
  for(const [button,mode] of [['startVideo','video'],['startVoice','voice']]){
    ui(button).onclick();
    const call=calls.at(-1);
    assert.equal(call.url,'wss://phone.test/device-call?mode='+mode);
    assert.equal(ui('hangUp').hidden,false);
    ui(button).onclick();
    assert.equal(calls.at(-1),call);
    // Cancel video during setup, then hang up an established voice call.
    if(mode==='voice'){call.readyState=Socket.OPEN;call.onopen();call.onmessage({data:'{"type":"ready"}'});}
    ui('hangUp').onclick();
    if(mode==='video'){call.readyState=Socket.OPEN;call.onopen();}
    assert.deepEqual(call.sent.map(JSON.parse),[{type:'end'}]);
    assert.equal(vm.runInContext('camera.closed && device.online',scope),true);
    await call.onclose();
    assert.equal(ui('startVoice').hidden,false);
  }
}
checkHandsetCalls().catch(e=>{console.error(e);process.exitCode=1;});

async function checkRobotMediaNotice(){
  const nodes=new Map(), visibility=[], links=[];
  const element=()=>({classList:{toggle(){}},dataset:{},contains:()=>false,focus(){},setAttribute(){},
    addEventListener(){},replaceChildren(){},appendChild(){}});
  const ui=id=>{
    if(!nodes.has(id))nodes.set(id,element());
    return nodes.get(id);
  };
  ui('confirmFrame').hidden=true;
  const document={getElementById:ui,createElement:element,querySelectorAll:()=>[],
    addEventListener(name,fn){if(name==='visibilitychange')visibility.push(fn);}};
  let frame,paired=false;
  const scope=vm.createContext({document,window:{matchMedia:()=>({matches:false}),addEventListener(){}},
    navigator:{},location:{host:'phone.test'},localStorage:{getItem:key=>key==='phone.remote'?'false':null,setItem(){}},
    setTimeout(){},clearTimeout,clearInterval,requestAnimationFrame(fn){frame=fn;},cancelAnimationFrame(){},
    WebSocket:class{constructor(url){links.push(url);}close(){}},
    DevicePreview:class{},PhoneCamera:class{render(){} close(){}},
    fetch:async url=>{
      if(url==='/pair')paired=true;
      return {ok:true,json:async()=>({server_time:0,paired,gaze_supported:false})};
    }});
  vm.runInContext(['phone_robot.js','phone_face.js','phone.js'].map(src).join('\n'),scope);
  await new Promise(resolve=>setImmediate(resolve));
  const prompt=ui('faceConfirm');
  ui('faceOptions').onclick();
  assert.equal(prompt.hidden,true,'offline display has no media to recover');
  ui('faceDebug').onclick();
  ui('code').value='00000000';
  await ui('pair').onsubmit({preventDefault(){},submitter:{value:'face'}});
  assert.equal(ui('faceRemote').checked,true,'explicit display pairing overrides a saved opt-out');
  assert.equal(ui('faceGaze').disabled,true);
  ui('faceEnter').onclick();
  assert.deepEqual(links,['wss://phone.test/expression-link']);
  assert.equal(prompt.hidden,true,'display-only pairing needs no media connection');
  const s=vm.runInContext("device={online:true,stream:'active',ctx:{state:'running',close:async()=>{}}}",scope);
  s.micError=true;frame(100);
  assert.equal(prompt.hidden,false);assert.match(prompt.textContent,/收音/);
  ui('confirmFrame').hidden=false;frame(200);
  assert.match(prompt.textContent,/确认取景/);
  ui('confirmFrame').hidden=true;s.micError=false;s.ctx.state='interrupted';frame(300);
  assert.match(prompt.textContent,/声音/);
  s.ctx.state='running';s.camera='video';frame(400);
  assert.match(prompt.textContent,/镜头/);
  vm.runInContext('camera.stream={}',scope);frame(500);
  assert.equal(prompt.hidden,true);
  for(const hidden of [true,false]){
    document.hidden=hidden;
    for(const listener of visibility)listener();
  }
  frame(600);
  assert.equal(vm.runInContext('device',scope),null,'backgrounding still releases capture');
  assert.equal(prompt.hidden,false);assert.match(prompt.textContent,/设备已断开/);
  prompt.onclick();
  assert.equal(ui('app').inert,false);
  ui('faceOptions').onclick();
  assert.equal(prompt.hidden,true,'returning through debug clears the previous interruption');
  paired=false;
  await vm.runInContext('face.socket.onclose()',scope);
  assert.equal(ui('pair').hidden,false,'an expired display-only pairing returns to the gate');
  assert.equal(ui('app').inert,false);
  assert.equal(vm.runInContext('face.socket',scope),null);
}
checkRobotMediaNotice().catch(e=>{console.error(e);process.exitCode=1;});

async function checkPairingAfterRestart(){
  let paired=true,offline=false,reads=0;
  const nodes=new Map();
  const ui=id=>{
    if(!nodes.has(id))nodes.set(id,{classList:{toggle(){}},options:[],setAttribute(){}});
    return nodes.get(id);
  };
  class Context {
    async resume() {}
    async close() {}
    audioWorklet={async addModule(){}};
  }
  const scope=vm.createContext({
    WebSocket:class{close(){}},AudioContext:Context,setTimeout,clearTimeout,clearInterval,
    location:{host:'phone.test'},navigator:{mediaDevices:{}},
    document:{getElementById:ui,addEventListener(){}},window:{isSecureContext:true,addEventListener(){}},
    DevicePreview:class{},PhoneCamera:class{render(){}close(){}},PhoneFace:class{status(){}},
    fetch:async url=>{
      assert.equal(url,'/api/device');reads++;
      if(offline)throw Error('unreachable');
      return {ok:true,json:async()=>({paired,min_interval:null,server_time:Date.now()/1000})};
    }
  });
  vm.runInContext(src('phone.js'),scope);
  try {
    await new Promise(resolve=>setImmediate(resolve));
    assert.equal(ui('pair').hidden,true);
    offline=true;
    ui('connect').onclick();
    await vm.runInContext('device.ws.onclose()',scope);
    assert.match(ui('notice').textContent,/暂不可达/);
    assert.equal(ui('pair').hidden,true,'temporary failure preserves pairing');
    offline=false;paired=false;
    ui('connect').onclick();
    await vm.runInContext('device.ws.onclose()',scope);
    assert.equal(reads,3);
    assert.equal(ui('pair').hidden,false);
    assert.equal(ui('connect').hidden,true);
    assert.match(ui('notice').textContent,/配对已失效/);
    assert.equal(vm.runInContext('device',scope),null);
  } finally {
    vm.runInContext('closeDevice()',scope);
  }
}
checkPairingAfterRestart().catch(error=>{console.error(error);process.exitCode=1;});
