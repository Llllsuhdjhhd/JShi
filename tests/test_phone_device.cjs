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
  player.enabled=true;player.pump();event('audio',{...chunk,segment:1});
  assert.equal(sources[1].at,.1);assert.deepEqual(receipts,[['started',0]]);
  event('segment_end',{segment:0});event('segment_end',{segment:1});
  audio.currentTime=.03;event('pause',{permit_seq:2,reason_id:'speech'});
  assert.ok(sources.every(n=>n.stopped));event('resume',{permit_seq:1});assert.equal(sources.length,2);
  audio.currentTime=.10;event('resume',{permit_seq:3,cleared:['speech']});
  assert.equal(sources[2].offset,.03);audio.currentTime=.18;sources[2].onended();
  audio.currentTime=.30;sources[3].onended();
  assert.deepEqual(receipts,[['started',0],['completed',0],['started',1],['completed',1]]);
  event('stop');event('audio',{...chunk,segment:2});assert.equal(sources.length,4);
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
  const element={classList:{toggle(){}},setAttribute(){}};
  const scope=vm.createContext({performance,atob,setTimeout,clearTimeout, WebSocket:{OPEN:1},document:{getElementById:()=>element,addEventListener(){}},
    window:{addEventListener(){}},fetch:async()=>({ok:true,json:async()=>({server_time:0})}),
    DevicePreview:class{},PhoneCamera:class{render(){}},PhoneFace:class{status(){}},navigator:{mediaDevices:{getUserMedia:async()=>({
      getTracks:()=>[track],getAudioTracks:()=>[track]})}},AudioWorkletNode:class extends AudioNode{
      constructor(ctx,name,opts){super();this.options=opts;this.port={};}
    },ctx,socket:{readyState:1,bufferedAmount:0,send:v=>sent.push(v)}});
  vm.runInContext(src('phone_playback.js')+'\n'+src('phone.js'),scope);
  await vm.runInContext("device={ctx,ws:socket};startMic(device,'test')",scope);
  const s=vm.runInContext('device',scope);
  assert.ok(sent.filter(x=>typeof x==='string').map(JSON.parse).find(e=>e.type==='started').echo_reference);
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
