// Browser player state tests without a microphone, network, or DOM dependency.
const fs = require('node:fs');
const vm = require('node:vm');
const assert = require('node:assert/strict');
const path = require('node:path');
const html = fs.readFileSync(path.join(__dirname,'../src/jshi/app/voice_ui.html'),'utf8');
const script = html.match(/<script>([\s\S]*?)<\/script>/)[1];
const nodes = new Map();
function node(id) {
  if (!nodes.has(id)) nodes.set(id,{textContent:'',children:[],value:'',focus(){},classList:{add(){},remove(){}},appendChild(p){this.children.push(p);},prepend(p){this.children.unshift(p);},replaceChildren(){},add(){}});
  return nodes.get(id);
}
const sent = [], sources = [];
const context = vm.createContext({
  document:{getElementById:node,createElement:()=>({prepend(){},scrollIntoView(){},
    querySelector(selector){return selector==='time'?(this.timeNode??={textContent:''}):null;}})},
  navigator:{},performance,setTimeout:(fn,...args)=>{const timer=setTimeout(fn,...args);timer.unref();return timer;},
  clearTimeout,console,fetch:async()=>({ok:true,json:async()=>({people:[]})}),
  WebSocket:{OPEN:1},Uint8Array,Float32Array,DataView,Set,
  atob:s=>Buffer.from(s,'base64').toString('binary'),
  audio:{currentTime:0,createBuffer:(n,length,rate)=>({copyToChannel(){}}),
    createBufferSource:()=>{const s={connect(){},disconnect(){},start(){},stop(){},onended:null};sources.push(s);return s;},destination:{}},
  pcm:Buffer.alloc(200).toString('base64'),
  sendRaw:s=>sent.push(JSON.parse(s)),assert,
});
require('./helpers/browser_environment.cjs')(context);
vm.runInContext(script,context);
vm.runInContext(`log('旧消息');log('新消息');`,context);
assert.equal(node('log').children[0].textContent,'旧消息');
assert.equal(node('log').children.at(-1).textContent,'新消息');
vm.runInContext(`
ws={readyState:1,send:sendRaw}; outputContext=audio;ready=true;
message({type:'reply',reply_id:'one',text:'第一句。',paused:false});
message({type:'audio',reply_id:'one',segment:0,pcm,rate:100});
message({type:'segment_end',reply_id:'one',segment:0});
audio.currentTime=.4; pause();
assert.equal(queue[0].samples.length,60);
assert.equal(paused,true);
message({type:'resume',reply_id:'one'});
assert.equal(playing.samples.length,60);
`,context);
assert.equal(sent.filter(x=>x.phase==='started').length,1);
sources.at(-1).onended();
assert.equal(sent.filter(x=>x.phase==='completed').length,1);
vm.runInContext(`
message({type:'stop',reply_id:'one'});
message({type:'audio',reply_id:'one',segment:0,pcm,rate:100});
assert.equal(queue.length,0); assert.equal(playing,null);
message({type:'reply',reply_id:'two',text:'第二句。',paused:false});
message({type:'audio',reply_id:'two',segment:0,pcm,rate:100});
message({type:'audio',reply_id:'two',segment:0,pcm,rate:100});
message({type:'segment_end',reply_id:'two',segment:0});
message({type:'audio_end',reply_id:'two'});
message({type:'turn_complete'});
assert.equal($('status').textContent,'匠石正在说话');
`,context);
sources.at(-1).onended();
assert.equal(sent.filter(x=>x.reply_id==='two' && x.phase==='completed').length,0);
sources.at(-1).onended();
assert.equal(sent.filter(x=>x.reply_id==='two' && x.phase==='completed').length,1);
assert.equal(node('status').textContent,'已连接，正在听');
console.log('Voice player: pause/resume, chunk completion, stale audio passed');

const mouthEvents = [];
context.window.jshiAvatar = {mouth: value => mouthEvents.push(value)};
vm.runInContext(`
  replyId = 'speaking'; paused = false; phoneSpeaking = false;
  const shape = (reply, value) => message({type:'phone_viseme', reply_id:reply, shape:value});
  phoneOutput = false; shape('speaking', 7);
  phoneOutput = true; shape('speaking', 8);
  message({type:'phone_played',reply_id:'speaking',segment:0,phase:'started'});
  shape('retired', 9); shape('speaking', 2);
  pause(); shape('speaking', 10);
  paused = false; shape('speaking', 4);
  message({type:'phone_played',reply_id:'speaking',segment:0,phase:'completed'});
  shape('speaking', 8);
  phoneOutput = false; phoneSpeaking = true; shape('speaking', 7);
`,context);
assert.deepEqual(mouthEvents,[2,-1,4,-1]);
console.log('Screen mouth follows only the playing phone reply and closes on pause and completion');

// A phone ack is independent of the synthesis stream. Neither a stop nor a
// later reply proves that the listener heard every segment.
vm.runInContext(`
  phoneOutput=true;
  const phoneEvent=(id,type,fields={})=>message({reply_id:id,type,...fields});
  const phoneTime=id=>playbackClocks.get(id).nodes[0].textContent;
  const issued=1794228435085;
  phoneEvent('field','reply',{sent_at_ms:issued,items:[{text:'看到了',target_ids:[]}]});
  assert.equal(playbackClocks.get('field').row.author.textContent,'匠石 → 现场');
  assert.match(phoneTime('field'),/^发出 20:47:15/);
  phoneEvent('field','phone_played',{segment:0,phase:'started',browser_at_ms:issued+500});
  phoneEvent('field','segment_end',{segment:0});
  phoneEvent('field','segment_end',{segment:1});
  phoneEvent('field','phone_played',{segment:0,phase:'completed',browser_at_ms:issued+1500});
  phoneEvent('field','pause');assert.match(phoneTime('field'),/已暂停/);
  phoneEvent('field','resume');assert.match(phoneTime('field'),/尚未播完/);
  phoneEvent('field','audio_end');assert.match(phoneTime('field'),/尚未播完/);
  phoneEvent('second','reply',{text:'下一句',generated_at_ms:issued+4000});
  assert.match(phoneTime('field'),/播完未确认/);
  phoneEvent('second','phone_played',{segment:0,phase:'started',browser_at_ms:issued+4500});
  phoneEvent('field','phone_played',{segment:1,phase:'completed',browser_at_ms:issued+3100});
  assert.match(phoneTime('field'),/播完 20:47:18.185/);
  phoneEvent('field','reply',{generated_at_ms:issued-1000});
  assert.match(phoneTime('field'),/^生成 20:47:14.*播完 20:47:18.185/);
  assert.equal(replyId,'second');assert.equal(phoneSpeaking,true);
  phoneEvent('second','stop');assert.match(phoneTime('second'),/已停止播放/);
  phoneEvent('third','reply',{text:'第三句'});
  phoneEvent('third','phone_played',{segment:0,phase:'started',browser_at_ms:issued+5000});
  phoneEvent('third','phone_played',{segment:0,phase:'completed',browser_at_ms:issued+6200});
  phoneEvent('third','segment_end',{segment:0});
  assert.match(phoneTime('third'),/尚未播完/);
  phoneEvent('third','audio_end');
  clearPlayback('disconnected');
  assert.match(phoneTime('third'),/播完 20:47:21.285/);
  assert.match(phoneTime('second'),/已停止播放/);
  phoneEvent('stop-late','reply',{text:'中断的句子'});
  phoneEvent('now','reply',{text:'新的句子'});
  phoneEvent('stop-late','stop');
  assert.match(phoneTime('stop-late'),/已停止播放/);
  assert.equal(replyId,'now');
  clearPlayback('disconnected');
  assert.match(phoneTime('now'),/已断开，播完未确认/);
`,context);
console.log('Playback receipts: sent time, interruption, delayed phone acknowledgements and duplicates passed');
