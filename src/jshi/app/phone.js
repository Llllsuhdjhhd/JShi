'use strict';
const ui=id=>document.getElementById(id);
const notice=text=>{ui('notice').textContent=text;};
let device=null, info=null, muted=false, reconnect, retries=0, connectionEpoch=0;
const preview=new DevicePreview(event=>send(device,event));
const camera=new PhoneCamera(ui,()=>device,notice,preview);
const face=new PhoneFace(ui,{
  camera,
  gazeSupported:()=>!!info?.gaze_supported,
  mediaWarning:()=>{
    // No media connection is normal for a standalone display.
    if(!device?.online)return null;
    if(device.stream && device.micError)return '收音中断，返回调试恢复';
    if(device.stream && device.ctx.state!=='running')return '声音暂停，返回调试启用';
    if(device.camera && !camera.blocked && !camera.opening && !camera.stream)
      return '镜头中断，返回调试检查';
    return '';
  },
  activity:()=>{
    const s=device?.stream ? device : null;
    const speaking=!!s?.player?.speaking;
    return {listening:!!s?.listening && !muted && !s.micError, thinking:!!s?.thinking,
      speaking, shape:speaking ? s.player.shape : null};
  },
  paired:()=>!!info?.paired, recheckPairing,
  goToPair:()=>{
    notice(info ? '输入配对码，再选“仅配对表情联动”。' : '连上主机后可配对。');
    if(info)ui('code').focus();
  }
});

function send(s,event){
  if(s?.ws?.readyState===WebSocket.OPEN)s.ws.send(JSON.stringify({...event,stream:s.stream}));
}
async function clock(){
  const start=Date.now(), res=await fetch('/api/device',{cache:'no-store',signal:globalThis.AbortSignal?.timeout?.(5000)});
  if(!res.ok)throw Error('无法读取主机状态');
  const data=await res.json(),end=Date.now();
  return {...data,offset:data.server_time-(start+end)/2000,uncertainty:(end-start)/2000,rtt:end-start};
}
function pairingExpired(state){
  info=state;
  closeDevice('配对已失效，请输入主机当前显示的八位配对码。');
  face.stopLink?.();
  if(face.view)face.show('');
  else face.status();
}
async function recheckPairing(){
  const epoch=connectionEpoch, previous=info;
  try{
    const state=await clock();
    if(epoch!==connectionEpoch||info!==previous)return;
    if(state.paired===false)pairingExpired(state);
  }catch{
    if(epoch===connectionEpoch&&info===previous)notice('主机暂不可达，请检查网络或稍后重试。');
  }
}
function render(){
  const online=!!device?.online;
  ui('app').classList.toggle('online',online);ui('gate').hidden=online;
  ui('options').hidden=ui('toolbar').hidden=!online;
  ui('pair').hidden=!!info?.paired;ui('connect').hidden=!info?.paired;
  ui('connect').disabled=!!device;
  ui('gateTitle').textContent=info?.paired?'连接匠石':'配对手机';
  ui('detail').textContent=info?.paired?'连接后，在电脑的「来源」里选择这部手机。':'输入电脑上显示的八位配对码。';
  if(info?.mobile_calls && info.paired)ui('detail').textContent='连接后，在手机上发起语音或视频通话。';
  ui('state').textContent=device?.stream?(device.micError?'收音中断':muted?'已静音':'采集中'):online?'已连接 · 待采集':device?'连接中':'未连接';
  ui('app').classList.toggle('mobile-calls',!!info?.mobile_calls);
  const call=device?.call;
  ui('callControls').hidden=!online||!info?.mobile_calls||!!call||!!device?.stream;
  ui('toolbar').hidden=!online||!ui('callControls').hidden;
  ui('startVoice').hidden=ui('startVideo').hidden=!!call||!!device?.stream;
  ui('startVideo').disabled=device?.minInterval==null;
  ui('hangUp').hidden=!call;
  ui('hangUp').disabled=!!device?.ending;
  if(call&&!device.stream)ui('state').textContent='正在接通';
  if(device?.ending)ui('state').textContent='正在挂断';
  ui('unlockAudio').hidden=!device?.stream || device.ctx.state==='running';
  ui('muteLabel').textContent=device?.micError?'恢复收音':muted?'取消静音':'静音';
  ui('mute').disabled=!!device?.repairing;
  ui('mute').setAttribute('aria-pressed',String(muted));
  camera.render();
}
function timing(s,data){
  Object.assign(s,{offset:data.offset,uncertainty:data.uncertainty,minInterval:data.min_interval,videoReview:data.video_review?.supported});
  ui('network').textContent='主机往返 '+data.rtt+' ms';
  ui('reference').textContent=s.stream && s.referenceFrames ? '播报参考 '+(s.referenceFrames*.02).toFixed(1)+' 秒' : '';
  const select=ui('interval');
  if(data.fixed_interval!=null&&!Array.from(select.options).some(o=>+o.value===data.fixed_interval))
    select.add(new Option(data.fixed_interval+' 秒',String(data.fixed_interval)),0);
  if(s.minInterval!=null&&!Array.from(select.options).some(o=>+o.value>=s.minInterval))
    select.add(new Option(s.minInterval+' 秒',String(s.minInterval)));
  for(const o of select.options)o.disabled=+o.value<s.minInterval;
  if(+select.value<s.minInterval)select.value=Array.from(select.options).find(o=>!o.disabled).value;
  select.disabled=data.fixed_interval!=null;
  if(select.disabled)select.value=Array.from(select.options).find(o=>+o.value===data.fixed_interval).value;
  ui('intervalHint').textContent=select.disabled?'主机已固定采样间隔':s.minInterval==null?'主机未开启视觉':'最短 '+s.minInterval+' 秒';
  camera.render();
}
const micOptions={audio:{channelCount:1,echoCancellation:true,noiseSuppression:false,autoGainControl:true},video:false};
function releaseInput(s){
  clearTimeout(s.micTimer);
  s.input?.disconnect();s.input=null;
  s.mic?.getTracks().forEach(t=>{t.onended=t.onmute=t.onunmute=null;t.stop();});
  s.mic=null;
}
function watchMic(s,token){
  const track=s.mic.getAudioTracks()[0];
  const current=()=>device===s && s.stream===token && s.mic?.getAudioTracks()[0]===track;
  track.enabled=!muted;
  const interrupted=()=>{
    if(!current())return;
    s.micError=true;s.listening=false;
    send(s,{type:'device_status',text:'手机收音中断，可在手机上恢复',muted:true});
    render();
    if(!muted && performance.now()-s.lastSwitch<6000)recoverMic(s);
  };
  track.onended=interrupted;
  track.onmute=()=>{clearTimeout(s.micTimer);s.micTimer=setTimeout(interrupted,1500);};
  track.onunmute=()=>{
    if(!current())return;
    clearTimeout(s.micTimer);
    if(s.micError){s.micError=false;render();send(s,{type:'device_status',text:'手机收音已恢复',muted});}
  };
}
async function recoverMic(s){
  if(!s?.stream||!s.worklet||s.repairing||document.hidden)return;
  const token=s.stream, worklet=s.worklet;
  const current=()=>device===s && s.stream===token && s.worklet===worklet;
  s.repairing=true;render();
  try{
    s.ctx.resume().catch(()=>{});
    const mic=await navigator.mediaDevices.getUserMedia(micOptions);
    if(!current()||!s.micError){mic.getTracks().forEach(t=>t.stop());return;}
    releaseInput(s);
    s.mic=mic;
    watchMic(s,token);
    s.input=s.ctx.createMediaStreamSource(mic);
    s.input.connect(worklet);
    s.micError=false;notice('');
    send(s,{type:'device_status',text:'手机收音已恢复',muted});
  }catch{
    if(current())notice('收音中断，请检查权限后点「恢复收音」。');
  }finally{if(current()){s.repairing=false;render();}}
}
function stopMic(s){
  s.listening=s.thinking=false;
  s.releaseMouth?.();s.releaseMouth=null;
  s.player?.reset();s.player=null;
  s.speaker?.disconnect();s.speaker=null;
  s.worklet?.disconnect();s.silent?.disconnect();
  if(s.worklet)s.worklet.port.onmessage=null;
  releaseInput(s);
  s.worklet=s.silent=null;s.repairing=s.micError=false;s.backlogAt=null;
}
function standby(s){
  s.stream='';s.camera='';if(info?.mobile_calls)camera.close();else camera.pause();stopMic(s);render();
}
function closeDevice(reason='',retry=false){
  connectionEpoch++;clearTimeout(reconnect);
  const s=device;device=null;camera.close();closeSettings();
  if(s){clearTimeout(s.deadline);clearInterval(s.ping);stopMic(s);s.call?.close();if(s.ws){s.ws.onclose=null;s.ws.close();}
    s.ctx?.close().catch(()=>{});}
  render();notice(reason);
  if(retry&&!document.hidden&&retries<4)reconnect=setTimeout(connect,500*2**retries++);
}
function reportAudioClock(s){
  const clock={type:'audio_clock',page_lag_ms:Math.round(performance.now()-s.startAt-s.frames*20),
    context_lag_ms:Math.round(performance.now()-s.startAt-(s.ctx.currentTime-s.startAudio)*1000),
    buffered:s.ws.bufferedAmount,reference_frames_sent:s.referenceFrames};
  let actual={};
  try{actual=s.mic.getAudioTracks()[0]?.getSettings?.()||{};}catch{}
  const settings={};
  for(const key of ['echoCancellation','noiseSuppression','autoGainControl']){
    if(typeof actual[key]==='boolean'||(key==='echoCancellation'&&['all','remote-only'].includes(actual[key])))
      settings[key]=actual[key];
  }
  const snapshot=JSON.stringify(settings);
  if(snapshot!==s.lastMicSettings){clock.track_settings=settings;s.lastMicSettings=snapshot;}
  send(s,clock);
}
function pcm(s,token,frame){
  if(device!==s||s.stream!==token||s.ws.readyState!==WebSocket.OPEN)return;
  // Switching hardware can briefly dispatch several frames in one event loop.
  // Bound real congestion without disconnecting on a single short burst.
  if(s.ws.bufferedAmount>16000){
    const now=performance.now();
    s.backlogAt??=now;
    if(s.ws.bufferedAmount>64000||now-s.backlogAt>750){closeDevice('网络拥堵，正在重连',true);return;}
  }else s.backlogAt=null;
  // The host derives interruption activity from the cleaned microphone PCM.
  if(frame.reference){s.ws.send(frame.reference);s.referenceFrames++;}
  if(muted)new Uint8Array(frame.pcm).fill(0);
  s.ws.send(frame.pcm);
  if(++s.frames%250===0)reportAudioClock(s);
}
async function startMic(s,token){
  stopMic(s);s.stream=token;render();
  send(s,{type:'device_status',text:'正在开启 iPhone 麦克风'});
  try{
    if(!s.ctx||s.ctx.state==='closed')s.ctx=new AudioContext({latencyHint:'interactive'});
    s.player=new PhonePlayback(s.ctx,event=>{
      if(device===s&&s.stream===token)send(s,{...event,browser_at_ms:Date.now()+(s.offset||0)*1000});
    });
    const module=s.module??=s.ctx.audioWorklet.addModule('/voice_capture.js?duplex=1');
    const mic=await navigator.mediaDevices.getUserMedia(micOptions);
    if(s!==device||token!==s.stream){mic.getTracks().forEach(t=>t.stop());return;}
    s.mic=mic;await Promise.all([module,s.ctx.resume()]);
    if(s!==device||token!==s.stream)return;
    watchMic(s,token);
    s.speaker=s.ctx.createGain();s.speaker.connect(s.ctx.destination);s.player.destination=s.speaker;
    const bus = s.speaker;
    import('/avatar/audio/playback.mjs').then(({observePlayback}) => {
      if (s.speaker !== bus || s.stream !== token) return;
      s.releaseMouth = observePlayback(bus, shape => {
        const player = s.player;
        if (s.stream === token && s.speaker === bus && player?.reply && !player.paused && device === s) {
          player.shape = player.speaking ? shape : null;
          send(s,{type:'viseme',reply_id:player.reply,shape});
        }
      }, () => send(s,{type:'device_status',text:'手机口型分析不可用'}));
    }).catch(() => send(s,{type:'device_status',text:'手机口型组件载入失败'}));
    s.input=s.ctx.createMediaStreamSource(mic);
    s.worklet=new AudioWorkletNode(s.ctx,'voice-capture',{numberOfInputs:2,
      processorOptions:{frameMs:20,playbackReference:true}});
    s.speaker.connect(s.worklet,0,1);
    s.silent=s.ctx.createGain();s.silent.gain.value=0;
    Object.assign(s,{frames:0,referenceFrames:0,lastMicSettings:null,startAt:performance.now(),startAudio:s.ctx.currentTime});
    send(s,{type:'started',echo_reference:true,display_activity:true});reportAudioClock(s);s.player.enabled=true;s.player.pump();
    s.worklet.port.onmessage=({data})=>pcm(s,token,data);
    s.input.connect(s.worklet).connect(s.silent).connect(s.ctx.destination);
    send(s,{type:'device_status',text:muted?'iPhone 麦克风已静音 · 手机播报':'iPhone 收音 · 手机播报',muted});render();
  }catch(e){if(device===s&&s.stream===token){send(s,{type:'device_status',text:'手机麦克风未能开启：'+e.message});closeDevice('无法开启麦克风：'+e.message);}}
}
function connect(context){
  clearTimeout(reconnect);if(device||!info?.paired)return;
  if(!navigator.mediaDevices||!window.isSecureContext){notice('请使用受信任的 HTTPS 手机入口');return;}
  connectionEpoch++;
  const s=device={stream:'',camera:'',congested:()=>!s.stream||s.ws.bufferedAmount>1280};
  try{
    // Unlock iOS audio in the initiating tap. The microphone is acquired on desktop demand.
    s.ctx=context||new AudioContext({latencyHint:'interactive'});s.ctx.resume().catch(()=>{});
    s.ctx.onstatechange=()=>{if(device===s){s.player?.pump();render();}};
    s.module=s.ctx.audioWorklet.addModule('/voice_capture.js?duplex=1');s.module.catch(()=>{});
    s.reportCamera=(text,sending)=>send(s,{type:'device_video',camera:s.camera,text,sending});
    s.ws=new WebSocket('wss://'+location.host+'/device-link?playback=1');
    const lost=(reason,retry)=>{
      if(device!==s)return;
      closeDevice(reason,retry);
      return recheckPairing();
    };
    s.deadline=setTimeout(()=>lost('连接超时，请重试',true),8000);
    timing(s,info);notice('');render();
    s.ws.onmessage=({data})=>{
      if(device!==s)return;const m=JSON.parse(data);
      if(m.type==='available'){
        clearTimeout(s.deadline);s.online=true;retries=0;render();
        if(s.minInterval!=null&&!info.mobile_calls)camera.open();
        s.ping=setInterval(async()=>{
          try{
            const t=await clock();
            if(device!==s)return;
            if(t.paired===false)pairingExpired(t);else timing(s,t);
          }catch{}
        },5000);
      }else if(m.type==='start'){if(!s.ending)startMic(s,m.stream);}
      else if(m.type==='playback'&&m.stream===s.stream){s.player?.handle(m.event);}
      else if(m.type==='phone_listening'&&m.stream===s.stream){s.listening=m.active===true && !muted && !s.micError;}
      else if((m.type==='thinking'||m.type==='turn_complete')&&m.stream===s.stream){s.thinking=m.type==='thinking';}
      else if(m.type==='standby'){if(s.call)s.ending=true;standby(s);}
      else if(m.type==='camera'&&m.stream===s.stream&&!s.ending){
        s.camera=m.camera;s.videoState=null;camera.request(!!m.camera);
        if(info.mobile_calls && m.camera && !camera.blocked)camera.open();
      }else if(m.type==='preview_signal'&&m.camera===s.camera)preview.accept(m);
    };
    s.ws.onclose=()=>lost('设备连接已断开',s.online);
  }catch(e){closeDevice('未能连接：'+e.message);}
}
function dial(mode){
  const s=device;
  if(!info?.mobile_calls||!s?.online||s.call||s.stream)return;
  if(mode==='video')camera.blocked=false;
  s.ctx.resume().catch(()=>{});
  const call=s.call=new WebSocket('wss://'+location.host+'/device-call?mode='+mode);
  let ready=false, detail='';
  notice('');render();
  call.onopen=()=>{if(s.ending)call.send(JSON.stringify({type:'end'}));};
  call.onmessage=({data})=>{
    if(device!==s||s.call!==call)return;
    const event=JSON.parse(data);
    if(event.type==='ready')ready=true;
    if(event.text){detail=event.text;notice(detail);}
  };
  call.onclose=async()=>{
    if(device!==s||s.call!==call)return;
    const ended=s.ending;
    if(ready||ended){
      s.ending=true;render();
      try{
        const until=Date.now()+15000;
        while(device===s&&Date.now()<until&&(await clock()).voice_state==='this_device'){
          await new Promise(resolve=>setTimeout(resolve,200));
        }
      }catch{}
      if(device!==s||s.call!==call)return;
    }
    s.call=null;s.ending=false;render();
    if(!ready&&!ended&&!detail){
      let reason='通话未接通，请检查主机语音服务后重试。';
      try{if((await clock()).voice_state!=='available')reason='已有会话在使用或收尾，请稍后再试。';}catch{}
      if(device===s&&!s.call)notice(reason);
    }
  };
}
ui('startVoice').onclick=()=>dial('voice');
ui('startVideo').onclick=()=>dial('video');
ui('hangUp').onclick=()=>{
  const s=device;
  if(!s?.call||s.ending)return;
  s.ending=true;standby(s);
  if(s.call.readyState===WebSocket.OPEN)s.call.send(JSON.stringify({type:'end'}));
};
ui('pair').onsubmit=async e=>{
  e.preventDefault();
  const faceOnly=e.submitter?.value==='face';
  let context;
  try{
    if(!faceOnly){
      context=new AudioContext({latencyHint:'interactive'});context.resume().catch(()=>{});
    }
    const r=await fetch('/pair',{method:'POST',body:ui('code').value.trim()});
    if(!r.ok)throw Error(await r.text());
    info=await clock();ui('code').value='';render();
    if(!document.hidden){
      if(faceOnly){face.setRemote(true);notice('');face.show('settings');}
      else connect(context);
    }
  }catch(err){notice(err.message);}
  finally{if(context&&device?.ctx!==context)context.close().catch(()=>{});}
};
ui('connect').onclick=()=>{retries=0;connect();};ui('disconnect').onclick=()=>closeDevice();
ui('unlockAudio').onclick=()=>device?.ctx.resume().catch(()=>notice('手机音频尚未启用，请再点一次'));
ui('mute').onclick=()=>{
  if(device?.micError)return recoverMic(device);
  muted=!muted;device?.mic?.getAudioTracks().forEach(t=>{t.enabled=!muted;});
  if(muted && device)device.listening=false;
  send(device,{type:'device_status',text:muted?'iPhone 麦克风已静音':'iPhone 麦克风已打开',muted});render();};
function closeSettings(){
  const panel=ui('settings');
  if(panel.open)panel.close();
  panel.hidden=true;
  ui('options').setAttribute('aria-expanded','false');
}
ui('options').onclick=()=>{
  const panel=ui('settings');
  if(!panel.hidden){closeSettings();return;}
  panel.hidden=false;panel.showModal();
  ui('options').setAttribute('aria-expanded','true');
};
ui('closeSettings').onclick=closeSettings;
ui('settings').onclick=e=>{if(e.target===ui('settings'))closeSettings();};
ui('settings').oncancel=closeSettings;
ui('sendFrame').addEventListener?.('click',closeSettings);
window.addEventListener('pagehide',()=>closeDevice());
document.addEventListener('visibilitychange',()=>{if(document.hidden)closeDevice('返回前台后可重新启用设备');});
clock().then(v=>{info=v;render();face.status();}).catch(()=>{
  ui('detail').textContent='主机暂不可达。机器人表情仍可使用。';
});
if('serviceWorker' in navigator){
  navigator.serviceWorker.register('/phone_offline.js').catch(()=>{});
}
