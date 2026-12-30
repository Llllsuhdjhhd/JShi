const fs=require('node:fs'),vm=require('node:vm'),assert=require('node:assert/strict');
const html=fs.readFileSync(require('node:path').join(__dirname,'../src/jshi/app/voice_ui.html'),'utf8');
class Element {
  constructor(){this.children=[];this.style={};this.value='';this.textContent='';const classes=new Set();this.classList={add:x=>classes.add(x),remove:x=>classes.delete(x),contains:x=>classes.has(x)};}
  appendChild(x){if(x.parent)x.remove();x.parent=this;this.children.push(x);}
  replaceWith(x){if(x.parent)x.remove();x.parent=this.parent;this.parent.children[this.parent.children.indexOf(this)]=x;this.parent=null;}
  append(...nodes){nodes.forEach(x=>this.appendChild(x));}
  insertBefore(x,reference){assert.equal(reference.parent,this);x.parent=this;this.children.splice(this.children.indexOf(reference),0,x);}
  prepend(x){x.parent=this;this.children.unshift(x);}
  replaceChildren(...xs){this.children=[];xs.forEach(x=>this.appendChild(x));}
  add(x){this.appendChild(x);}
  remove(index){if(typeof index==='number'){this.children.splice(index,1);return;}if(this.parent)this.parent.children.splice(this.parent.children.indexOf(this),1);}
  get options(){return this.children;}
  get lastChild(){return this.children.at(-1);}
  focus(){}
  pause(){}
  showModal(){this.open=true;}
  close(){this.open=false;if(this.onclose)this.onclose();}
}
const nodes=new Map(),node=id=>{if(!nodes.has(id))nodes.set(id,new Element());return nodes.get(id);};
const sent=[];
const ctx=vm.createContext({document:{getElementById:node,createElement:()=>new Element(),createComment:()=>new Element()},navigator:{},performance,setTimeout,clearTimeout,setInterval,clearInterval,console,fetch:async()=>({ok:true,json:async()=>({people:[]})}),
  Option:class extends Element{constructor(text,value){super();this.textContent=text;this.value=value;}},WebSocket:{OPEN:1},sent,
});
require('./helpers/browser_environment.cjs')(ctx);
vm.runInContext(html.match(/<script>([\s\S]*?)<\/script>/)[1],ctx);
{
  const originalFetch=ctx.fetch,originalFrame=ctx.requestAnimationFrame,receipts=[];
  let paint;
  ctx.requestAnimationFrame=callback=>{paint=callback;};
  ctx.fetch=async(url,request)=>receipts.push([url,JSON.parse(request.body)]);
  node('text-person').value='A';
  const show=()=>vm.runInContext("acknowledgeShownQuestion('event','提醒',{isConnected:true},'A')",ctx);
  show();
  node('text-person').value='B';
  paint();
  assert.equal(receipts.length,0);
  node('text-person').value='A';
  show();paint();
  assert.deepEqual(receipts,[['/question-displayed',{activity_id:'event',text:'提醒',object_id:'A'}]]);
  node('text-person').value='';
  ctx.fetch=originalFetch;ctx.requestAnimationFrame=originalFrame;
}
assert.match(html, /<details id="situation-more" hidden><summary>更多现场线索<\/summary>/);
vm.runInContext(`const situationView={revision:1,fields:[{group:'本次现场线索',name:'所处空间',value:'展厅'}],
  detail_fields:[{group:'本次会话较早所见',name:'交往',value:'有人递来图纸'}],questions:[]};renderSituation(situationView);`,ctx);
assert.equal(node('situation-content').children[1].children[1].textContent,'展厅');
assert.equal(node('situation-more').hidden,false);
assert.equal(Boolean(node('situation-more').open),false);
assert.equal(node('situation-detail-fields').children[1].children[1].textContent,'有人递来图纸');
node('situation-more').open=true;
vm.runInContext('renderSituation({...situationView,revision:2})',ctx);
assert.equal(node('situation-more').open,true);
vm.runInContext('renderSituation({...situationView,detail_fields:[]})',ctx);
assert.equal(node('situation-more').hidden,true);
assert.equal(node('situation-more').open,false);
assert.equal(node('situation-detail-fields').children.length,0);
vm.runInContext(`renderSituation({...situationView,
  slow_work:{W1:{进度:'慢思考进行中',问题和条件:'上次见面是在哪儿？'}},
  handoff:{writers:[{任务:'主任知作答',事项:'W1',事项版本:1,所读环境场版:0,材料摘要:'在核对见面地点'}]}})`,ctx);
const handoffChildren=node('situation-content').children;
assert.equal(handoffChildren.at(-2).textContent,'思考与写场进度');
assert.deepEqual(handoffChildren.at(-1).children.map(el=>el.textContent),[
  'W1 · 慢思考进行中','上次见面是在哪儿？','主任知作答','W1（第 1 版） · 读取第 0 版环境场 · 在核对见面地点']);
vm.runInContext(`renderSituation({...situationView,
  slow_work:{W1:{进度:'暂放',问题和条件:'上次见面是在哪儿？',仍需处理:'等地点核实',等这份结果的追问:['来宾：查到了吗？']}},
  waiter_reviews:[{work:'W2',text:'听到了吗？',status:'failed'}],
  waiter_rechecks:[{原话:'你不跟他打招呼吗？'}]})`,ctx);
assert.deepEqual(node('situation-content').children.at(-1).children.map(el=>el.textContent),[
  'W1 · 暂放','上次见面是在哪儿？','W1 · 仍需处理','等地点核实','W1 · 正在等答','来宾：查到了吗？',
  'W2 · 等待再次核对','听到了吗？','交回快思考','你不跟他打招呼吗？']);
vm.runInContext('renderSituation(situationView)',ctx);
assert.ok(node('situation-content').children.every(el=>el.textContent!=='思考与写场进度'));

vm.runInContext(`ws={readyState:1,close(){},send:x=>sent.push(JSON.parse(x))};
message({type:'timeline',input_id:'one',start_ms:1000,end_ms:3000,text:'第一句',speaker:{object_id:'unknown-A',label:'未知',track_id:'7'}});
message({type:'timeline',input_id:'two',start_ms:3100,end_ms:5000,text:'第二句',speaker:{object_id:'unknown-B',label:'未知',track_id:'9'}});
inputRows.get('one').button.onclick();inputRows.get('two').button.onclick();`,ctx);
assert.equal(node('enroll-count').textContent,'已选 2 段声音');
vm.runInContext(`message({type:'transcript_revision',input_ids:['one'],text:'第一句的最终修订'});`,ctx);
assert.equal(vm.runInContext("inputRows.get('one').body.textContent",ctx),'第一句的最终修订');
assert.equal(vm.runInContext('inputRows.size',ctx),2);
vm.runInContext(`message({type:'transcript_revision_pending',input_ids:['one','two'],text:'跨人整体候选文字'});`,ctx);
assert.equal(vm.runInContext("inputRows.get('one').body.textContent",ctx),'第一句的最终修订');
assert.equal(vm.runInContext("inputRows.get('two').body.textContent",ctx),'第二句');
assert.match(vm.runInContext("inputRows.get('one').pendingRevision.textContent",ctx),/尚未分清说话人/);
assert.match(vm.runInContext("inputRows.get('one').revisionHistory.children[1].textContent",ctx),/修订前：第一句\n修订后：第一句的最终修订/);
vm.runInContext(`message({type:'transcript_revision',input_ids:['one'],previous:['第一句的最终修订'],text:'又一次修订'});`,ctx);
assert.equal(vm.runInContext("inputRows.get('one').revisionHistory.children.length",ctx),3);
assert.match(vm.runInContext("inputRows.get('one').revisionHistory.children[2].textContent",ctx),/第一句的最终修订/);
node('enroll-name').value='lux';node('enroll').onclick();
assert.deepEqual(JSON.parse(JSON.stringify(sent.at(-1))),{type:'enroll_inputs',input_ids:['one','two'],name:'lux'});
vm.runInContext(`message({type:'enrollment',input_ids:['one','two'],object_id:'lux-id',label:'lux',clips:2,seconds:3.9});`,ctx);
assert.match(node('enroll-status').textContent,/累计已保存/);
assert.equal(node('enroll-count').textContent,'尚未选择声音');
vm.runInContext(`message({type:'enrollment',input_ids:[],object_id:'lux-id',label:'lux',clips:2,seconds:6,user_labeled:true,min_similarity:.428,warning:'已按标注保存'});`,ctx);
assert.match(node('enroll-status').textContent,/兼容录音保留 6 秒/);
assert.match(node('enroll-status').textContent,/最多10段/);
assert.match(node('enroll-status').textContent,/仅供参考/);
assert.doesNotMatch(node('enroll-status').textContent,/要求 0.8/);
vm.runInContext(`message({type:'debug',section:'prompt',activity_id:'activity',text:'真实提示词',sections:['当前时间','关于输入']});`,ctx);
assert.ok(node('debug-part').options.some(x=>x.value==='关于输入'));
node('debug-part').value='关于输入';node('debug-purpose').value='write_zone';node('debug-turn').value='activity';node('debug-prompt').onclick();
assert.equal(sent.at(-1).part,'关于输入');assert.equal(sent.at(-1).purpose,'write_zone');assert.equal(sent.at(-1).activity_id,'activity');
assert.match(html, /value="voice_jev">JEV 入口判断/);
node('debug-part').value='user';node('debug-purpose').value='voice_jev';node('debug-prompt').onclick();
assert.equal(sent.at(-1).purpose,'voice_jev');assert.equal(sent.at(-1).part,'user');
vm.runInContext(`message({type:'timeline',input_id:'mixed',start_ms:5000,end_ms:8000,text:'混合声音',overlap:true,speaker:{object_id:'U',label:'未知',track_id:'9'}});`,ctx);
assert.equal(vm.runInContext(`inputRows.get('mixed').button.disabled`,ctx),true);
vm.runInContext(`ready=true; inputRows.get('one').button.onclick(); $('enroll-name').value='lux'; $('compare-test').onclick();`,ctx);
assert.equal(sent.at(-1).type,'compare_add');assert.equal(sent.at(-1).role,'test');
vm.runInContext(`message({type:'comparison_samples',samples:[{label:'lux',role:'test',seconds:2}],path:'local'});`,ctx);
assert.match(node('compare-report').textContent,/测试 · lux/);
node('match-threshold').value='.55';node('match-threshold').oninput();
assert.equal(node('match-value').textContent,'0.55');node('match-threshold').onchange();
assert.equal(sent.at(-1).type,'voice_settings');assert.equal(sent.at(-1).match_threshold,.55);
vm.runInContext(`message({type:'voice_settings',match_threshold:.55,match_margin:.08});`,ctx);
assert.match(node('match-status').textContent,/已生效并保存/);
vm.runInContext(`message({type:'timeline',input_id:'anon',start_ms:1,end_ms:2,text:'你好',speaker:{object_id:'v',label:'未命名访客 3',track_id:'a'}});`,ctx);
assert.match(vm.runInContext(`inputRows.get('anon').meta.textContent`,ctx),/内部名/);
vm.runInContext(`message({type:'rename_prompt',object_id:'v',previous:'未命名访客 3',name:'小明',text:'要把「未命名访客 3」改成「小明」吗？'});`,ctx);
vm.runInContext(`$('rename-ask').children.find(x=>x.textContent==='确认改名').onclick()`,ctx);
assert.equal(sent.at(-1).accept,true);
vm.runInContext(`message({type:'timeline',input_id:'aside',start_ms:1,end_ms:2,text:'旁人交谈',speaker:{object_id:'x',label:'未知',track_id:'b'}});
message({type:'input_route',input_id:'aside',kept:false});
message({type:'speaker',label:'未知',method:'context_attribution'});`,ctx);
assert.match(vm.runInContext(`inputRows.get('aside').meta.textContent`,ctx),/未交主流程/);
assert.match(node('speaker').textContent,/上下文推测，声纹未确认/);
vm.runInContext(`message({type:'write_failed'});`,ctx);
assert.equal(node('retry-write').hidden,false);
node('retry-write').onclick();
assert.equal(sent.at(-1).type,'retry_write');
assert.equal(node('retry-write').hidden,true);
console.log('Voice UI: multi-select, enrollment confirmation, prompt sections and call selection passed');
vm.runInContext(`message({type:'timeline',input_id:'ranked',start_ms:0,end_ms:3000,text:'比较这句话',
  identity_note:JSON.stringify({candidates:[{object_id:'qf-id',label:'qf',score:.55},{object_id:'lux-id',label:'lux',score:.81},{object_id:'lg-id',label:'luguang',score:.7}]}),
  speaker:{object_id:'pending-id',label:'待定声音 1',track_id:'A'}});`,ctx);
const ranking=vm.runInContext(`inputRows.get('ranked').ranking.textContent`,ctx);
assert.match(ranking,/第一名：lux 0\.810 · 第二名：luguang 0\.700/);
assert.doesNotMatch(ranking,/qf-id|lux-id|lg-id/);
assert.match(vm.runInContext(`inputRows.get('mixed').ranking.textContent`,ctx),/没有有效声纹排名/);
vm.runInContext(`message({type:'identity_final',input_id:'ranked',jev_status:'completed',certainty:'确定',reason:'声音辅助与相邻对话共同支持',
  speaker:{object_id:'lux-id',label:'lux',track_id:'A'},voice_initial:{label:'待定声音 1'}});`,ctx);
assert.match(vm.runInContext(`inputRows.get('ranked').meta.textContent`,ctx),/lux.*JEV 最终判断：确定/);
assert.match(node('speaker').textContent,/lux.*JEV 最终判断：确定/);
assert.match(vm.runInContext(`inputRows.get('ranked').meta.title`,ctx),/声纹初判：待定声音 1/);
vm.runInContext(`message({type:'identity_final',input_id:'one',jev_status:'failed',reason:'输出无效',speaker:{label:'未知',object_id:'old',track_id:'7'},voice_initial:{label:'未知'}});`,ctx);
assert.match(node('speaker').textContent,/lux/); // Older batches must not replace the latest speaker.
vm.runInContext(`message({type:'identity_final',input_id:'ranked',jev_status:'failed',reason:'输出无效',speaker:{label:'待定声音',object_id:'unknown',track_id:'A'},voice_initial:{label:'待定声音'}});`,ctx);
assert.match(node('speaker').textContent,/JEV 判断失败，保留声纹初判/);
// A folded editor leaves only the toolbar. Toggling it must not switch media modes.
vm.runInContext(`startVoice=async()=>true;inputMode('vision')`,ctx);
assert.match(html, /<div id="text-dock" hidden>/);
assert.match(html, /<div class="composer-tools">[\s\S]*?<button id="mode-text" type="button"[^>]*aria-controls="text-dock"/);
assert.doesNotMatch(html, /id="draft-preview"/);
const textButton=node('mode-text'),editor=node('typed');
let focusCount=0;
editor.focus=()=>focusCount++;
assert.equal(node('text-dock').hidden,true);
assert.equal(textButton.ariaExpanded,'false');
assert.equal(node('text-toggle-label').textContent,'文字');
textButton.onclick();
assert.equal(node('text-dock').hidden,false);
assert.equal(textButton.ariaExpanded,'true');
assert.equal(textButton.ariaLabel,'收起文字输入');
assert.equal(focusCount,1);
assert.equal(node('voice-dock').hidden,true);
editor.value='一段尚未发送的文字';
textButton.onclick();
assert.equal(node('text-dock').hidden,true);
assert.equal(textButton.ariaExpanded,'false');
assert.equal(node('text-toggle-label').textContent,'草稿');
assert.equal(textButton.classList.contains('has-draft'),true);
assert.equal(vm.runInContext('selectedMode',ctx),'vision');
textButton.onclick();
assert.equal(focusCount,2);
assert.equal(editor.value,'一段尚未发送的文字');
editor.value='';
textButton.onclick();
assert.equal(textButton.classList.contains('has-draft'),false);
assert.equal(textButton.ariaLabel,'展开文字输入');
textButton.onclick();
assert.equal(vm.runInContext("inputRows.get('ranked').training.box.parent===inputRows.get('ranked').extra",ctx),true);
const hiddenBefore=vm.runInContext(`inputRows.get('ranked').extra.hidden`,ctx);assert.equal(hiddenBefore,true);
vm.runInContext(`inputRows.get('ranked').toggle.onclick()`,ctx);assert.equal(vm.runInContext(`inputRows.get('ranked').extra.hidden`,ctx),false);
assert.equal(vm.runInContext(`inputRows.get('one').extra.hidden`,ctx),true);
vm.runInContext(`message({type:'input_route',input_id:'ranked',kept:false})`,ctx);assert.equal(vm.runInContext(`inputRows.get('ranked').extra.hidden`,ctx),false);
vm.runInContext(`inputRows.get('ranked').toggle.onclick()`,ctx);assert.equal(vm.runInContext(`inputRows.get('ranked').extra.hidden`,ctx),true);
node('mode-voice').onclick();
assert.equal(node('text-dock').hidden,false);
node('toggle-inspector').onclick();
assert.equal(node('debug-workspace').hidden,false);
assert.equal(node('conversation').hidden,false);
node('maximize-debug').onclick();
assert.equal(node('conversation').hidden,false);
assert.equal(node('maximize-debug').textContent,'还原');
node('open-work').onclick();
assert.equal(node('settings-pane').hidden,true);
assert.equal(node('data-pane').hidden,false);
assert.match(node('data-frame').src,/source=tool_work/);
node('debug-settings-tab').onclick();
assert.equal(node('settings-pane').hidden,false);
node('close-inspector').onclick();
assert.equal(node('debug-workspace').hidden,true);
assert.equal(node('conversation').hidden,false);
assert.equal(node('toggle-inspector').ariaExpanded,'false');
assert.match(html, /id="media-view"/);
assert.doesNotMatch(html, /id="vision-panel"/);
assert.equal((html.match(/id="composer"/g)||[]).length,1);
console.log('Conversation layout: inline debugging, maximize, restore and hide passed');

vm.runInContext(`message({type:'transcript',text:'<unk> <unk>',final:false})`,ctx);assert.equal(node('live').textContent,'');
vm.runInContext(`message({type:'transcript',text:'<|zh|>你好<unk>',final:false})`,ctx);assert.equal(node('live').textContent,'识别中：你好');
vm.runInContext(`message({type:'transcript',text:'你好',final:true})`,ctx);assert.equal(node('live').textContent,'');

// Details remain accessible with diagnostic content folded by default.
vm.runInContext(`var typedRow=log('lux（文字）：哈喽','input');var typedExtra=typedDetails(typedRow,'lux');`,ctx);
assert.equal(vm.runInContext('typedExtra.hidden',ctx),true);
assert.match(vm.runInContext('typedExtra.children[0].textContent',ctx),/页面选择：lux/);
vm.runInContext('typedRow.inputDetails.toggle.onclick()',ctx);
assert.equal(vm.runInContext('typedExtra.hidden',ctx),false);
assert.equal(vm.runInContext('typedRow.inputDetails.toggle.textContent',ctx),'隐藏');
vm.runInContext('typedRow.inputDetails.toggle.onclick()',ctx);
assert.equal(vm.runInContext('typedExtra.hidden',ctx),true);
vm.runInContext(`var modelRow=log('JEV入口判断：DeepSeek（deepseek-v4-flash）','model-info');`,ctx);
const mainCSS=fs.readFileSync(require('node:path').join(__dirname,'../src/jshi/app/voice_ui/main.css'),'utf8');
assert.match(html,/href="\/voice-ui\/main\.css"/);
assert.match(mainCSS, /#log:not\(\.show-model-info\) \.model-info\{display:none!important\}/);
assert.equal(node('log').classList.contains('show-model-info'),false);
node('show-model-info').checked=true;node('show-model-info').onchange();
assert.equal(node('log').classList.contains('show-model-info'),true);
node('show-model-info').checked=false;node('show-model-info').onchange();
assert.equal(node('log').classList.contains('show-model-info'),false);
assert.equal(vm.runInContext('modelRow.children[1].open',ctx),false);
assert.match(vm.runInContext('modelRow.children[1].children[1].textContent',ctx),/deepseek-v4-flash/);
assert.equal(vm.runInContext(`timingSummary({end_to_end:{jev_ms:1250,reply_ready_ms:2500}})`,ctx),'JEV判断 1.25秒 · 收到输入至回复就绪 2.50秒');
console.log('Input and model details: collapsed by default, accessible on demand passed');

vm.runInContext(`var statusRow=log('当前输入','input');message({type:'model_status',call_id:'main',state:'calling',purpose:'主认知',model:'deepseek-v4-flash'});message({type:'model_status',call_id:'write',state:'calling',purpose:'后台写场',model:'qwen3.5-flash'});`,ctx);
assert.match(vm.runInContext('statusRow.modelUi.records.textContent',ctx),/主认知.*deepseek-v4-flash[\s\S]*后台写场.*qwen3.5-flash/);
assert.equal(vm.runInContext('statusRow.modelUi.button.hidden===true',ctx),false);
vm.runInContext('statusRow.modelUi.button.onclick()',ctx);
assert.equal(vm.runInContext('statusRow.modelUi.extra.hidden',ctx),false);
vm.runInContext(`var nextRow=log('下一条输入','input');message({type:'model_status',call_id:'main',state:'completed',purpose:'主认知',model:'deepseek-v4-flash',elapsed_ms:1230})`,ctx);
assert.equal(vm.runInContext('statusRow.modelUi.button.hidden',ctx),true);
assert.equal(vm.runInContext('statusRow.modelUi.extra.hidden',ctx),true);
assert.equal(vm.runInContext('statusRow.modelUi.button.textContent',ctx),'模型 · 调用中');
assert.match(vm.runInContext('nextRow.modelUi.records.textContent',ctx),/准备处理本条输入/);
vm.runInContext(`message({type:'model_status',call_id:'write',state:'failed',purpose:'后台写场',model:'qwen3.5-flash',elapsed_ms:2200})`,ctx);
assert.match(vm.runInContext('statusRow.modelUi.records.textContent',ctx),/失败.*2.20秒/);
assert.equal(vm.runInContext('statusRow.modelUi.button.hidden',ctx),true);
vm.runInContext('statusRow.inputDetails.toggle.onclick()',ctx);
assert.equal(vm.runInContext('statusRow.modelUi.extra.hidden',ctx),false);
console.log('Per-input model button: expansion, latest-only display and late events passed');

vm.runInContext(`var legacyRow=log('兼容旧服务','input');modelProgress(legacyRow,'JEV 判断');`,ctx);
assert.equal(vm.runInContext('legacyRow.modelUi.button.textContent',ctx),'模型 · JEV 判断');
vm.runInContext(`modelProgress(legacyRow,'处理失败',true);`,ctx);
assert.equal(vm.runInContext('legacyRow.modelUi.button.textContent',ctx),'模型 · 处理失败');
console.log('Model progress: phase fallback and terminal failure passed');

vm.runInContext(`var visibleStatus=log('本条','input');modelProgress(visibleStatus,'主认知 · 模型思考');message({type:'model_status',call_id:'side-test',state:'calling',purpose:'主认知',model:'deepseek-v4-flash'});`,ctx);
assert.equal(vm.runInContext('visibleStatus.modelUi.panel.hidden',ctx),true);
vm.runInContext('visibleStatus.inputDetails.toggle.onclick()',ctx);
assert.equal(vm.runInContext('visibleStatus.modelUi.panel.hidden',ctx),false);
assert.match(vm.runInContext('visibleStatus.modelUi.panelBody.textContent',ctx),/主认知 · 进行中/);
assert.doesNotMatch(vm.runInContext('visibleStatus.modelUi.panelBody.textContent',ctx),/deepseek-v4-flash|模型思考/);
assert.match(vm.runInContext('visibleStatus.modelUi.records.textContent',ctx),/deepseek-v4-flash/);
vm.runInContext(`var newerStatus=log('下一条','input');message({type:'model_status',call_id:'side-test',state:'completed',purpose:'主认知',model:'deepseek-v4-flash',elapsed_ms:1200})`,ctx);
assert.equal(vm.runInContext('visibleStatus.modelUi.panel.hidden',ctx),true);
assert.equal(vm.runInContext('newerStatus.modelUi.panel.hidden',ctx),true);
console.log('Visible latest-input status panel: model/stage and previous panel hiding passed');
// Full timeline is preserved; bottom-positioned input moves the panel upward.
vm.runInContext(`var longStatus=log('过程测试','input');modelProgress(longStatus,'JEV 判断');modelProgress(longStatus,'主认知 · 模型思考');modelProgress(longStatus,'已完成',true);`,ctx);
assert.match(vm.runInContext('longStatus.modelUi.panelBody.textContent',ctx),/接话判断[\s\S]*主认知[\s\S]*本轮完成/);
vm.runInContext(`window.innerHeight=800;$('log').getBoundingClientRect=()=>({left:520});messageScroll.getBoundingClientRect=()=>({left:520});longStatus.getBoundingClientRect=()=>({left:600,top:730});longStatus.modelUi.panel.scrollHeight=500;positionModelPanel();`,ctx);
assert.equal(vm.runInContext('longStatus.modelUi.panel.hidden',ctx),false);
assert.equal(vm.runInContext('longStatus.modelUi.panel.style.top',ctx),'284px');
assert.equal(vm.runInContext('longStatus.modelUi.panel.style.width',ctx),'440px');
assert.ok(24+parseFloat(vm.runInContext('longStatus.modelUi.panel.style.width',ctx))<520);
assert.match(vm.runInContext('longStatus.modelUi.elapsed.textContent',ctx),/页面处理用时：.*秒/);
vm.runInContext('longStatus.modelUi.panel.scrollHeight=2000;positionModelPanel()',ctx);
assert.equal(vm.runInContext('longStatus.modelUi.panel.style.top',ctx),'16px');
assert.equal(vm.runInContext('longStatus.modelUi.panel.style.maxHeight',ctx),'768px');
vm.runInContext(`$('log').getBoundingClientRect=()=>({left:30});messageScroll.getBoundingClientRect=()=>({left:30});longStatus.getBoundingClientRect=()=>({left:30,top:730});positionModelPanel();`,ctx);
assert.equal(vm.runInContext('longStatus.modelUi.panel.style.position',ctx),'static');
console.log('Model timeline: complete stage history, bottom clamp and narrow layout passed');

// One-click labels use the original voiceprint ranking and wait for persistence.
vm.runInContext(`trainingPeople=[{object_id:'lux-id',label:'lux'},{object_id:'lg-id',label:'luguang'}];
refreshTrainingLabel(inputRows.get('ranked'));`,ctx);
assert.equal(vm.runInContext(`inputRows.get('ranked').training.pick.value`,ctx),'lux-id');
vm.runInContext(`inputRows.get('ranked').training.button.onclick()`,ctx);
assert.deepEqual(JSON.parse(JSON.stringify(sent.at(-1))),{type:'personal_label',input_ids:['ranked'],object_id:'lux-id'});
assert.equal(vm.runInContext(`inputRows.get('ranked').training.button.textContent`,ctx),'保存中…');
vm.runInContext(`message({type:'personal_labelled',input_ids:['ranked'],object_id:'lux-id',label:'lux',samples:1})`,ctx);
assert.equal(vm.runInContext(`inputRows.get('ranked').training.button.textContent`,ctx),'✓ 已加入');
vm.runInContext(`message({type:'identity_final',input_id:'ranked',jev_status:'completed',speaker:{object_id:'lg-id',label:'luguang'},voice_initial:{label:'未知'}})`,ctx);
assert.equal(vm.runInContext(`inputRows.get('ranked').who.textContent`,ctx),'lux[人工确定]：');
vm.runInContext(`inputRows.get('ranked').training.pick.value='lg-id';inputRows.get('ranked').training.pick.onchange();inputRows.get('ranked').training.button.onclick();`,ctx);
assert.equal(sent.at(-1).object_id,'lg-id');
vm.runInContext(`message({type:'personal_label_error',input_ids:['ranked'],object_id:'lg-id',text:'采集队列已满'})`,ctx);
assert.equal(vm.runInContext(`inputRows.get('ranked').training.button.textContent`,ctx),'保存更正');
assert.match(vm.runInContext(`inputRows.get('ranked').training.status.textContent`,ctx),/队列已满/);
vm.runInContext(`inputRows.get('ranked').training.button.onclick();message({type:'personal_labelled',input_ids:['ranked'],object_id:'lg-id',label:'luguang',samples:1})`,ctx);
assert.equal(vm.runInContext(`inputRows.get('ranked').training.savedId`,ctx),'lg-id');
assert.equal(vm.runInContext(`inputRows.get('mixed').training.button.disabled`,ctx),true);
assert.equal(vm.runInContext(`inputRows.get('anon').training.pick.value`,ctx),'');
node('toggle-inspector').onclick();
vm.runInContext(`positionModelPanel()`,ctx);
assert.equal(node('conversation').hidden,false);
assert.equal(vm.runInContext(`latestModelInput.modelUi.panel.hidden`,ctx),true);
node('close-inspector').onclick();
vm.runInContext(`positionModelPanel()`,ctx);
assert.equal(vm.runInContext(`latestModelInput.modelUi.panel.hidden`,ctx),true);
console.log('Inline training: candidate default, saved check, relabel, failure and preserved conversation passed');

// Weak voiceprint ranking only preselects the dataset label. JEV uncertainty stays visible.
vm.runInContext(`message({type:'timeline',input_id:'weak',start_ms:20000,end_ms:24000,text:'弱声纹测试',
  identity_note:'本句原声纹仍待确认',voiceprint_candidates:[{object_id:'lux-id',label:'lux',score:.127,source:'voiceprint'},{object_id:'lg-id',label:'luguang',score:.086,source:'voiceprint'}],
  speaker:{object_id:'pending',label:'声音归属待定',status:'unknown',method:'voice_continuity',track_id:'weak-track'}})`,ctx);
assert.equal(vm.runInContext(`inputRows.get('weak').training.pick.value`,ctx),'lux-id');
assert.equal(vm.runInContext(`inputRows.get('weak').who.textContent`,ctx),'归属待定：');
assert.match(vm.runInContext(`inputRows.get('weak').ranking.textContent`,ctx),/第一名：lux 0.127.*第二名：luguang 0.086.*差距：0.041/);
vm.runInContext(`message({type:'identity_final',input_id:'weak',jev_status:'completed',certainty:'可能',reason:'声纹较弱，上下文仅支持可能',
  speaker:{object_id:'lux-id',label:'lux',status:'provisional',method:'jev_attribution'},voice_initial:{label:'声音归属待定'}})`,ctx);
assert.equal(vm.runInContext(`inputRows.get('weak').who.textContent`,ctx),'lux[JEV可能]：');
assert.match(vm.runInContext(`inputRows.get('weak').jevNote.textContent`,ctx),/JEV未提供数值置信度/);
assert.equal(vm.runInContext(`inputRows.get('weak').training.savedId`,ctx),'');
vm.runInContext(`inputRows.get('weak').training.button.onclick();message({type:'personal_labelled',input_ids:['weak'],object_id:'lux-id',label:'lux',samples:1});inputRows.get('weak').training.undo.onclick()`,ctx);
assert.deepEqual(JSON.parse(JSON.stringify(sent.at(-1))),{type:'personal_unlabel',input_ids:['weak']});
assert.equal(vm.runInContext(`inputRows.get('weak').training.undo.disabled`,ctx),true);
vm.runInContext(`message({type:'personal_label_error',input_ids:['weak'],action:'undo',text:'暂不能撤销'})`,ctx);
assert.equal(vm.runInContext(`inputRows.get('weak').training.savedId`,ctx),'lux-id');
vm.runInContext(`inputRows.get('weak').training.undo.onclick();message({type:'personal_unlabelled',input_ids:['weak'],restored:[{input_id:'weak',speaker:{object_id:'lux-id',label:'lux',status:'provisional',method:'jev_attribution'}}]})`,ctx);
assert.equal(vm.runInContext(`inputRows.get('weak').training.savedId`,ctx),'');
assert.equal(vm.runInContext(`inputRows.get('weak').training.undo.hidden`,ctx),true);
assert.match(vm.runInContext(`inputRows.get('weak').who.textContent`,ctx),/lux\[JEV可能\]/);
assert.equal(vm.runInContext(`inputRows.get('weak').training.pick.value`,ctx),'lux-id');
console.log('Weak evidence: default training candidate, explicit uncertainty, score gap and undo passed');

vm.runInContext(`message({type:'timeline',input_id:'auto-row',start_ms:25000,end_ms:28000,text:'自动收录',voiceprint_candidates:[
{object_id:'lux-id',label:'lux',score:.555},{object_id:'lg-id',label:'luguang',score:.20}],speaker:{label:'声音归属待定',track_id:'A'}});
message({type:'personal_auto_labelled',input_ids:['auto-row'],object_id:'lux-id',label:'lux',score:.555});`,ctx);
assert.equal(vm.runInContext(`inputRows.get('auto-row').training.button.textContent`,ctx),'✓ 已自动加入');
assert.equal(vm.runInContext(`inputRows.get('auto-row').training.undo.hidden`,ctx),false);
assert.equal(vm.runInContext(`inputRows.get('auto-row').who.textContent`,ctx),'归属待定：');
vm.runInContext(`message({type:'identity_final',input_id:'auto-row',jev_status:'completed',certainty:'可能',speaker:{object_id:'lux-id',label:'lux',status:'provisional',method:'jev_attribution'},voice_initial:{label:'声音归属待定'}})`,ctx);
assert.match(vm.runInContext(`inputRows.get('auto-row').who.textContent`,ctx),/lux\[JEV可能\]/);
vm.runInContext(`inputRows.get('auto-row').training.undo.onclick();message({type:'personal_unlabelled',input_ids:['auto-row'],restored:[{input_id:'auto-row',speaker:{},identity_unchanged:true}]})`,ctx);
assert.equal(vm.runInContext(`inputRows.get('auto-row').training.button.textContent`,ctx),'加入训练');
assert.match(vm.runInContext(`inputRows.get('auto-row').who.textContent`,ctx),/lux\[JEV可能\]/);
console.log('Automatic training data: persisted check, independent attribution and reversible collection passed');

vm.runInContext(`message({type:'timeline',input_id:'mlp-output',start_ms:29000,end_ms:29500,text:'个人模型输出',
speaker:{object_id:'pending',label:'声音归属待定',track_id:'A'},voiceprint_candidates:[{object_id:'lux-id',label:'lux',score:.15}],
personal_prediction:{status:'uncertain',matched:'',ranking:[{object_id:'lux-id',label:'lux',score:.72,threshold:.8},{object_id:'lg-id',label:'luguang',score:.12,threshold:.9}]}})`,ctx);
assert.equal(vm.runInContext(`inputRows.get('mlp-output').personalPrediction.element.textContent`,ctx),'MLP：lux 0.720 · luguang 0.120');
assert.match(vm.runInContext(`inputRows.get('mlp-output').personalPrediction.element.title`,ctx),/lux模型门槛 0.800.*luguang模型门槛 0.900/);
vm.runInContext(`inputRows.get('mlp-output').training.pick.value='lg-id';inputRows.get('mlp-output').training.pick.onchange()`,ctx);
assert.equal(vm.runInContext(`inputRows.get('mlp-output').personalPrediction.element.textContent`,ctx),'MLP：lux 0.720 · luguang 0.120');
assert.equal(vm.runInContext(`personalPredictionText({status:'skipped_identified',ranking:[]})`,ctx),'MLP：本句已有归属，未调用');
assert.equal(vm.runInContext(`personalPredictionText({status:'no_ready_models',ranking:[]})`,ctx),'MLP：暂无适用模型');
assert.equal(vm.runInContext(`personalPredictionText({status:'timeout',ranking:[]})`,ctx),'MLP：本次计算超时');
console.log('Personal MLP display: named outputs below threshold, stable snapshots and explicit missing-result states passed');
for(const source of ['人工','自述','声纹','MLP','JEV','综合','未知'])for(const state of ['确定','可能','待定']){
  const caption=vm.runInContext(`identityCaption({label:'这是一个非常长的测试人物名字😀abcdefghijk',source:${JSON.stringify(source)},state:${JSON.stringify(state)},score:.936})+'：'`,ctx);
  assert.ok(Array.from(caption).length<=20,caption);
}
assert.equal(vm.runInContext(`identityCaption({label:'luguang',source:'MLP',state:'可能',score:.936})`,ctx),'luguang[MLP可能0.94]');
assert.equal(vm.runInContext(`identityCaption({label:'qf',source:'综合',state:'确定',score:1})`,ctx),'qf[综合确定]');
vm.runInContext(`trainingPeople=[{object_id:'lux-id',label:'lux'},{object_id:'lg-id',label:'luguang'},{object_id:'qf-id',label:'qf'}];
message({type:'timeline',input_id:'preferred-mlp',start_ms:31000,end_ms:32000,text:'这个意思吧',speaker:{object_id:'unknown',label:'声音归属待定',status:'unknown',method:'unassigned_audio',track_id:'v'},voiceprint_candidates:[{object_id:'lg-id',label:'luguang',score:.265},{object_id:'qf-id',label:'qf',score:.226}],personal_prediction:{ranking:[{object_id:'qf-id',label:'qf',score:1,threshold:.8,verified:false},{object_id:'lg-id',label:'luguang',score:0,threshold:.8,verified:false}]},identity_comparison:{state:'conflict',mlp_priority:true,voice:{object_id:'lg-id',label:'luguang',score:.265},mlp:{object_id:'qf-id',label:'qf',score:1}},identity_display:{label:'qf',source:'MLP',state:'可能',score:1,reason:'优先候选，尚未确认'}});
message({type:'identity_final',input_id:'preferred-mlp',jev_status:'completed',certainty:'不确定',speaker:{object_id:'unknown',label:'声音归属待定',status:'unknown',method:'unassigned_audio'},voice_initial:{label:'声音归属待定'},identity_display:{label:'qf',source:'MLP',state:'可能',score:1,reason:'优先候选，尚未确认'}});`,ctx);
assert.equal(vm.runInContext(`inputRows.get('preferred-mlp').who.textContent`,ctx),'qf[MLP可能1.00]：');
assert.equal(vm.runInContext(`inputRows.get('preferred-mlp').training.pick.value`,ctx),'lg-id');
assert.match(vm.runInContext(`inputRows.get('preferred-mlp').who.title`,ctx),/尚未确认/);
assert.equal(vm.runInContext(`inputRows.get('preferred-mlp').identityDetails.hidden`,ctx),true);
vm.runInContext(`inputRows.get('preferred-mlp').who.onclick()`,ctx);
assert.equal(vm.runInContext(`inputRows.get('preferred-mlp').identityDetails.hidden`,ctx),false);
assert.match(vm.runInContext(`inputRows.get('preferred-mlp').identityDetails.textContent`,ctx),/第一名：luguang 0.265.*第二名：qf 0.226.*差距：0.039/);
assert.match(vm.runInContext(`inputRows.get('preferred-mlp').identityDetails.textContent`,ctx),/MLP首名领先次名：1.000000/);
assert.match(vm.runInContext(`inputRows.get('preferred-mlp').identityDetails.textContent`,ctx),/JEV：不确定/);
vm.runInContext(`inputRows.get('preferred-mlp').who.onkeydown({key:'Enter',preventDefault(){}})`,ctx);
assert.equal(vm.runInContext(`inputRows.get('preferred-mlp').identityDetails.hidden`,ctx),true);
assert.equal(vm.runInContext(`inputRows.get('preferred-mlp').who.ariaExpanded`,ctx),'false');

vm.runInContext(`message({type:'timeline',input_id:'joint-conflict',start_ms:29000,end_ms:30000,text:'分歧测试',speaker:{object_id:'unknown',label:'声音归属待定',track_id:'x'},identity_comparison:{state:'conflict',voice:{label:'lux',score:.223},mlp:{label:'陆广',score:.999}}});`,ctx);
assert.equal(vm.runInContext(`inputRows.get('joint-conflict').identityConflict.className`,ctx),'identity-conflict');
assert.match(vm.runInContext(`inputRows.get('joint-conflict').identityConflict.textContent`,ctx),/声纹与MLP排名不一致：lux 0.223 \/ 陆广 0.999/);
vm.runInContext(`message({type:'timeline',input_id:'tv-other',start_ms:30000,end_ms:31000,text:'电视声音',speaker:{object_id:'unknown-tv',label:'声音归属待定',track_id:'tv'}});
  message({type:'personal_labelled',input_ids:['tv-other'],object_id:'__negative_other__',label:'其他（仅反例）',negative_only:true,samples:1});`,ctx);
assert.equal(vm.runInContext(`inputRows.get('tv-other').training.pick.value`,ctx),'__negative_other__');
assert.equal(vm.runInContext(`inputRows.get('tv-other').training.train.disabled`,ctx),true);
assert.equal(vm.runInContext(`inputRows.get('tv-other').training.undo.hidden`,ctx),false);
assert.equal(vm.runInContext(`inputRows.get('tv-other').who.textContent`,ctx),'归属待定：');
assert.equal(vm.runInContext(`personalPredictionText({ranking:[{label:'lux',score:.9,verified:false}]})`,ctx),'MLP：lux 0.900（试用）');

// Exercise the actual text-submit handler with an older server's NDJSON events.
(async()=>{
  await Promise.resolve();await Promise.resolve();
  const contextRequests=[];
  ctx.fetch=async(url,options)=>{contextRequests.push({url,body:options?.body});return {ok:true};};
  vm.runInContext(`$('include-unplayed').checked=true`,ctx);
  await vm.runInContext(`$('include-unplayed').onchange()`,ctx);
  assert.equal(contextRequests[0].url,'/api/voice-context');
  assert.deepEqual(JSON.parse(contextRequests[0].body),{include_unplayed:true});
  assert.match(node('voice-context-status').textContent,/已保存/);
  vm.runInContext(`trainingPeople=[{object_id:'lux-id',label:'lux'},{object_id:'lg-id',label:'luguang'}];refreshTrainingLabel(inputRows.get('auto-row'))`,ctx);
  const trainingRequests=[];
  ctx.fetch=async(url,options)=>{trainingRequests.push({url,body:options?.body});return {ok:true,json:async()=>options?.method==='POST'?{queued:true}:{targets:[{object_id:'lux-id',status:'collecting',detail:'校准样本不足'}]}};};
  await vm.runInContext(`inputRows.get('auto-row').training.train.onclick()`,ctx);
  assert.deepEqual(JSON.parse(trainingRequests[0].body),{action:'train',object_id:'lux-id',select_target:true});
  assert.equal(vm.runInContext(`trainingRuns.get('lux-id').running`,ctx),false);
  assert.equal(vm.runInContext(`trainingRuns.get('lux-id').detail`,ctx),'尚未开始训练，缺少正例或反例');
  vm.runInContext(`trainingPeople=[{object_id:'lux-id',label:'lux'},{object_id:'lg-id',label:'luguang'}];refreshTrainingLabel(inputRows.get('auto-row'))`,ctx);
  ctx.fetch=async(url,options)=>({ok:true,json:async()=>options?.method==='POST'?{queued:true}:{targets:[{
    object_id:'lux-id',status:'collecting',progress:{positive:19,positive_sessions:1,negative_manual:0,negative_public:720,
      counts:{train:{positive:0,negative:504},calibration:{positive:0,negative:180},validation:{positive:18,negative:36}},
      minimum:{train:{positive:12,negative:24},calibration:{positive:4,negative:12},validation:{positive:4,negative:12}}}
  }]}});
  await vm.runInContext(`inputRows.get('auto-row').training.train.onclick()`,ctx);
  assert.equal(vm.runInContext(`trainingRuns.get('lux-id').detail`,ctx),'尚未开始训练：本人 19 条，反例 720 条（至少各一条有效录音）');
  assert.match(vm.runInContext(`inputRows.get('auto-row').training.trainStatus.title`,ctx),/本人 1 次会话.*人工标定其他人 0 条.*公开背景 720 条/);
  console.log('Train once: immediate request for selected person and meaningful final status passed');
  ctx.TextDecoder=TextDecoder;
  const events=[{type:'accepted'},{type:'flow_phase',stage:'jev'},{type:'model_notice',text:'JEV：正在调用 DeepSeek'},{type:'error',message:'The read operation timed out'}];
  const states=[];let index=0;
  ctx.fetch=async()=>({ok:true,headers:{get:()=> 'application/x-ndjson'},body:{getReader:()=>({read:async()=>{
    states.push(vm.runInContext('latestModelInput.modelUi.button.textContent',ctx));
    return index<events.length?{done:false,value:Buffer.from(JSON.stringify(events[index++])+'\n')}:{done:true};
  }})}});
  vm.runInContext(`ready=false;textSending=false;$('text-person').replaceChildren(new Option('lux','lux-id'));$('text-person').value='lux-id';$('typed').value='明天天气怎样';`,ctx);
  const pending=vm.runInContext(`$('composer').onsubmit({preventDefault(){}})`,ctx);
  textButton.onclick();
  assert.equal(node('text-toggle-label').textContent,'文字');
  await pending;
  assert.equal(node('text-dock').hidden,true);
  assert.equal(node('text-toggle-label').textContent,'草稿');
  textButton.onclick();
  assert.equal(editor.value,'明天天气怎样');
  assert.ok(states.includes('模型 · JEV 判断'));
  assert.ok(states.includes('模型 · 调用中'));
  assert.equal(vm.runInContext('latestModelInput.modelUi.button.textContent',ctx),'模型 · 处理失败');
  assert.match(vm.runInContext('latestModelInput.modelUi.extra.children.at(-1).textContent',ctx),/read operation timed out/);
  console.log('Text stream: live stage, calling notice and timeout failure passed');
  vm.runInContext(`
    ready=true;textSending=false;sent.length=0;
    ws={readyState:1,bufferedAmount:0,send:x=>sent.push(JSON.parse(x))};
    $('typed').value='给我一个简单建议';
    globalThis.originalTypedLog=log;globalThis.sentBeforeLayout=false;
    log=(...args)=>{if(args[1]==='input')sentBeforeLayout=sent.some(m=>m.type==='text'&&m.text==='给我一个简单建议');return originalTypedLog(...args);};
  `,ctx);
  await vm.runInContext(`$('composer').onsubmit({preventDefault(){}})`,ctx);
  assert.equal(vm.runInContext('sentBeforeLayout',ctx),true);
  vm.runInContext(`log=originalTypedLog;message({type:'typed_input',original_text:'给我一个简单建议',text:'给我一个简单建议。',label:'lux',input_id:'early-sent'});`,ctx);
  assert.equal(vm.runInContext('textSending',ctx),false);
  assert.equal(vm.runInContext("inputRows.get('early-sent').p.author.textContent",ctx),'lux · 文字');
  assert.equal(vm.runInContext("inputRows.get('early-sent').p.body.textContent",ctx),'给我一个简单建议。');
  console.log('Text sends before message layout, then binds the actual receive confirmation');
})().catch(error=>{console.error(error);process.exitCode=1;});

assert.match(vm.runInContext(`personalPredictionText({overlap:true,ranking:[{label:'lux',score:.97}]})`,ctx),/MLP（重叠参考）：lux 0.970/);

vm.runInContext(`message({type:'personal_prediction',input_id:'preferred-mlp',identity_display:{label:'qf',source:'MLP',state:'可能',score:.987,reason:'后台已补回'},personal_prediction:{status:'uncertain',ranking:[{label:'qf',object_id:'qf-id',score:.987,verified:false}]},identity_comparison:{state:'mlp_only',mlp_high:true}})`,ctx);
assert.match(vm.runInContext(`inputRows.get('preferred-mlp').personalPrediction.element.textContent`,ctx),/qf 0.987/);
assert.match(vm.runInContext(`inputRows.get('preferred-mlp').identityDetails.textContent`,ctx),/0.987000/);
assert.equal(vm.runInContext(`inputRows.get('preferred-mlp').identityConflict.hidden`,ctx),true);

assert.equal(vm.runInContext(`inputRows.get('preferred-mlp').who.textContent`,ctx),'qf[MLP可能0.99]：');

vm.runInContext(`message({type:'utterance_updates',updates:[{utterance_id:'U1',state:'paused',parts:[{input_id:'one',text:'我要去一下'},{input_id:'two',text:'商店买鸡蛋'}]}]})`,ctx);
assert.equal(vm.runInContext("inputRows.get('one').body.textContent",ctx),'又一次修订商店买鸡蛋');
assert.equal(vm.runInContext("inputRows.get('one').utteranceState.textContent",ctx),'停顿待续');
assert.equal(vm.runInContext("inputRows.get('one').fragmentDetails.children.includes(inputRows.get('two').p)",ctx),true);
console.log('Organized utterance: continuous text, state and original audio controls passed');
vm.runInContext(`message({type:'transcript_revision',input_ids:['one','two'],text:'我要去一下商店买鸡蛋。'});refreshUtteranceGroups()`,ctx);
assert.equal(vm.runInContext("inputRows.get('one').body.textContent",ctx),'我要去一下商店买鸡蛋。');
assert.equal(vm.runInContext("inputRows.get('two').mergedInto",ctx),'one');
assert.equal(vm.runInContext("inputRows.get('one').fragmentDetails.children.includes(inputRows.get('two').p)",ctx),true);
console.log('Final merged sentence survives old organizer updates; original fragments stay collapsed');
vm.runInContext(`message({type:'jev_completeness',route:'background',input_ids:['one'],utterance_complete:'complete',at_ms:1793970000000});`,ctx);
assert.equal(vm.runInContext("inputRows.get('one').p.modelUi.ended",ctx),1793970000000);
assert.equal(vm.runInContext("inputRows.get('two').p.modelUi.ended",ctx),null);

// Late completion belongs to its original input, never the latest speaker.
vm.runInContext(`
message({type:'timeline',input_id:'clock-old',start_ms:0,end_ms:1000,text:'旧轮',speaker:{label:'A',track_id:'A'}});
message({type:'timeline',input_id:'clock-new',start_ms:1000,end_ms:2000,text:'新轮',speaker:{label:'B',track_id:'B'}});
message({type:'flow_phase',lane:'main',stage:'resolve',input_ids:['clock-old'],at_ms:1793970000000});
message({type:'turn_complete',input_ids:['clock-old'],at_ms:1793970009000});
`,ctx);
assert.equal(vm.runInContext(`inputRows.get('clock-old').p.modelUi.steps.get('finished').at`,ctx),1793970009000);
assert.equal(vm.runInContext(`inputRows.get('clock-new').p.modelUi.steps.has('finished')`,ctx),false);
assert.match(vm.runInContext(`wallClock(1793970000010)`,ctx),/^\d{2}:\d{2}:\d{2}$/);
assert.ok(vm.runInContext(`inputRows.get('clock-old').p.modelUi.panelBody.textContent.indexOf('主引擎开始')<inputRows.get('clock-old').p.modelUi.panelBody.textContent.indexOf('本轮完成')`,ctx));
console.log('Pipeline ownership: delayed completion stays with original input; full wall clock passed');
// The final ASR slice arrived 38 ms late but was spoken before the sentence.
vm.runInContext(`
const capturedSpeaker={label:'待核',track_id:'7'};
message({type:'timeline',input_id:'body',capture_id:'phone',start_ms:256321,end_ms:257821,received_at_ms:1796121265633,text:'你知道我跟你一起在哪里吗',speaker:capturedSpeaker});
message({type:'timeline',input_id:'prefix',capture_id:'phone',start_ms:256161,end_ms:256242,received_at_ms:1796121265671,text:'那',speaker:capturedSpeaker});
message({type:'model_status',call_id:'old-gate',input_ids:['body'],purpose:'接话判断',model:'fixture',state:'calling'});
message({type:'jev_completeness',input_ids:['body'],route:'background',failed:true,failure_kind:'stale',stale_causes:['source']});
message({type:'flow_phase',input_ids:['prefix','body'],lane:'input',stage:'prepare'});
message({type:'jev_completeness',input_ids:['prefix','body'],route:'background',failed:true,failure_kind:'timeout',fallback_to_main:false});
message({type:'model_status',call_id:'old-gate',input_ids:['body'],purpose:'接话判断',model:'fixture',state:'completed'});
message({type:'turn_complete',input_ids:[],outcome:'completed'});
message({type:'jev_reply',route:'self_reply',input_ids:[]});
message({type:'model_status',call_id:'autonomous',input_ids:[],model:'background',state:'completed'});
`,ctx);
assert.equal(vm.runInContext("Array.from($('log').children).filter(p=>['prefix','body'].includes(p.inputId)).map(p=>p.inputId).join(',')",ctx),'prefix,body');
assert.equal(vm.runInContext("latestModelInput.inputId",ctx),'body');
for(const id of ['prefix','body']){
  assert.equal(vm.runInContext(`inputRows.get('${id}').p.modelUi.button.textContent`,ctx),'模型 · 快思考超时 · 本次未交主认知');
  assert.equal(vm.runInContext(`inputRows.get('${id}').p.modelUi.calls.has('autonomous')`,ctx),false);
}
assert.match(vm.runInContext("inputRows.get('body').p.modelUi.records.textContent",ctx),/快思考结果已过期/);
assert.equal(vm.runInContext("inputRows.get('prefix').p.modelUi.calls.has('old-gate')",ctx),false);
vm.runInContext(`
message({type:'timeline',input_id:'other-capture',capture_id:'phone-2',start_ms:0,end_ms:10,text:'新采集',speaker:capturedSpeaker});
message({type:'jev_completeness',input_ids:['other-capture'],route:'main',failed:true,failure_kind:'transport',fallback_to_main:true});
`,ctx);
assert.equal(vm.runInContext("latestModelInput.inputId",ctx),'other-capture');
assert.equal(vm.runInContext("latestModelInput.modelUi.ended",ctx),null);
assert.match(vm.runInContext("latestModelInput.modelUi.progress.textContent",ctx),/快思考失败 · 待主认知处理/);
vm.runInContext("message({type:'turn_complete',input_ids:['other-capture'],outcome:'failed'})",ctx);
assert.equal(vm.runInContext("latestModelInput.modelUi.button.textContent",ctx),'模型 · 处理失败');
console.log('Late ASR prefix keeps separate evidence, recording order and scoped gate/main outcomes');


// Match evidence and alignment restrictions must not be a blanket denial of identity.
vm.runInContext(`
  globalThis.rankElement=document.createElement('small');
  globalThis.rankCandidates=[{label:'lux',score:.441,source:'voiceprint'},{label:'qf',score:.109,source:'voiceprint'}];
  voiceRanking(rankElement,JSON.stringify({reason:'已匹配登记声纹',single_confirmation_threshold:.33,margin:.08}),rankCandidates);
`,ctx);
assert.match(vm.runInContext('rankElement.textContent',ctx),/已匹配登记声纹.*0.330.*0.080/);
assert.doesNotMatch(vm.runInContext('rankElement.textContent',ctx),/仅排名不确认身份/);
vm.runInContext(`voiceRanking(rankElement,JSON.stringify({person_scope:'unaligned_cloud_span',reason:'存在多个声音段'}),rankCandidates)`,ctx);
assert.match(vm.runInContext('rankElement.textContent',ctx),/文字与声音尚未可靠对齐/);
assert.doesNotMatch(vm.runInContext('rankElement.textContent',ctx),/存在多个声音段/);
vm.runInContext(`voiceRanking(rankElement,'{}',[{label:'lux',score:.9,source:'repeated_short_audio'}])`,ctx);
assert.match(vm.runInContext('rankElement.textContent',ctx),/同一短句重复拼接，不能单独确认身份/);

vm.runInContext(`const typed=log('lux（文字）：哈喽匠石','input');typedDetails(typed,'lux');bindPipelineRow(typed,'typed-final',{});
message({type:'identity_final',input_id:'typed-final',jev_status:'completed',certainty:'确定',reason:'文字选择',speaker:{object_id:'lux-id',label:'lux',method:'user_selected'},voice_initial:{label:'lux'}});`,ctx);
console.log('Typed identity result preserves text row without accessing voice-only fields');

vm.runInContext(`
message({type:'timeline',input_id:'gap-a',start_ms:324612,end_ms:326272,text:'你好像很卡。',speaker:{object_id:'lux',label:'lux',track_id:'7'}});
message({type:'timeline',input_id:'gap-b',start_ms:327931,end_ms:328311,text:'是这样吗？',speaker:{object_id:'lux',label:'lux',track_id:'7'}});
message({type:'utterance_updates',updates:[{utterance_id:'gap',state:'paused',parts:[
{input_id:'gap-a',text:'你好像很卡。',start_ms:324612,end_ms:326272},
{input_id:'gap-b',text:'是这样吗？',start_ms:327931,end_ms:328311}]}]});
`,ctx);
assert.equal(vm.runInContext("inputRows.get('gap-a').body.textContent",ctx),'你好像很卡。');
assert.equal(vm.runInContext("inputRows.get('gap-b').body.textContent",ctx),'是这样吗？');
vm.runInContext(`message({type:'transcript_revision',input_ids:['gap-a','gap-b'],text:'修订内容'});`,ctx);
assert.equal(vm.runInContext("inputRows.get('gap-a').p.children.includes(latestModelInput.modelUi.panel)",ctx),true);

vm.runInContext(`message({type:'tool_estimate',task_id:'estimate-normal',text:'预计约3秒；费用未知',need_confirm:false});`,ctx);
assert.match(vm.runInContext(`$('log').lastChild.textContent`,ctx),/预计约3秒/);
vm.runInContext(`message({type:'tool_estimate',task_id:'estimate-confirm',text:'超过预算，尚未执行',need_confirm:true});`,ctx);
assert.equal(vm.runInContext(`$('log').lastChild.lastChild.textContent`,ctx),'确认执行');
vm.runInContext(`$('log').lastChild.lastChild.onclick();`,ctx);
assert.equal(vm.runInContext(`$('log').lastChild.lastChild.disabled`,ctx),true);

// A revised span replaces the old one; unchanged parts need no repeat transmission.
vm.runInContext(`
message({type:'utterance_updates',updates:[{utterance_id:'long',delta:true,parts:[
  {input_id:'a',start_ms:0,end_ms:100,text:'甲'}]}]});
message({type:'utterance_updates',updates:[{utterance_id:'long',delta:true,parts:[
  {input_id:'b',start_ms:100,end_ms:200,text:'乙'}]}]});
message({type:'utterance_updates',updates:[{utterance_id:'long',delta:true,removed:[[0,100]],parts:[
  {input_id:'a',start_ms:0,end_ms:90,text:'改'}]}]});
`,ctx);
assert.equal(vm.runInContext("utteranceUpdates.get('long').parts.map(p=>p.input_id+p.text).join('/')",ctx),'a改/b乙');
vm.runInContext("message({type:'utterance_updates',updates:[{utterance_id:'long',parts:[]}]})",ctx);
assert.equal(vm.runInContext("utteranceUpdates.get('long').parts.length",ctx),0);
vm.runInContext("message({type:'ready',capture_id:'new-capture',stream:'new-stream'})",ctx);
assert.equal(vm.runInContext('utteranceUpdates.size',ctx),0);

// A delayed transcript belongs before a reply sent after speech began. The
// presentation join must preserve raw audio, identity, and later corrections.
vm.runInContext(`
  const voiceRow=(id,start,text,label)=>message({type:'timeline',input_id:id,capture_id:'live',
    start_ms:start,end_ms:start+200,text,recorded_start_at_ms:1794228435000+start,
    received_at_ms:1794228438000,audio_saved:true,speaker:{label,track_id:'7'},
    identity_display:label?{state:'确定',label,source:'综合'}:null});
  const prefix={input_id:'head',start_ms:100,end_ms:300,text:'快要。'};
  const suffix={input_id:'tail',start_ms:310,end_ms:510,text:'元旦了，对吧？'};
  const laterReply=log('回复','reply');laterReply.replySentAt=1794228437000;
  voiceRow('tail',310,suffix.text,'lux');voiceRow('head',100,prefix.text,'');
  const timelineOrder=()=>Array.from($('log').children)
    .filter(row=>row===laterReply||['head','tail'].includes(row.inputId)).map(row=>row.inputId||'reply').join(',');
  const join={type:'voice_continuation_join',input_ids:['head','tail'],text:'快要元旦了，对吧？'};
  const organize=(version,parts)=>message({type:'utterance_updates',updates:[{utterance_id:'split',version,parts}]});
`,ctx);
assert.equal(vm.runInContext('timelineOrder()',ctx),'head,tail,reply');
assert.equal(vm.runInContext('latestModelInput.inputId',ctx),'tail');
vm.runInContext('organize(2,[suffix,prefix]);organize(1,[suffix]);',ctx);
assert.equal(vm.runInContext("inputRows.get('head').body.textContent",ctx),'快要。元旦了，对吧？');
vm.runInContext('message(join);organize(3,[suffix,prefix]);',ctx);
assert.equal(vm.runInContext("inputRows.get('head').body.textContent",ctx),'快要元旦了，对吧？');
assert.equal(vm.runInContext("inputRows.get('head').fragmentDetails.children.includes(inputRows.get('tail').p)",ctx),true);
assert.equal(vm.runInContext("inputRows.get('head').who.textContent.includes('lux')",ctx),false);
assert.equal(vm.runInContext("inputRows.get('tail').who.textContent.includes('lux')",ctx),true);
assert.equal(vm.runInContext("inputRows.get('tail').extra.children.some(el=>el.src?.endsWith('tail.wav'))",ctx),true);
vm.runInContext(`
  message({type:'identity_final',input_id:'head',jev_status:'completed',speaker:{label:'qf',track_id:'9'},
    identity_display:{label:'qf',state:'确定',source:'综合'},voice_initial:{label:'待定'}});
  message(join);
`,ctx);
assert.equal(vm.runInContext('timelineOrder()',ctx),'head,tail,reply');
assert.equal(vm.runInContext("inputRows.get('head').body.textContent",ctx),'快要。');
vm.runInContext(`
  message({type:'identity_final',input_id:'head',jev_status:'completed',speaker:{label:'lux',track_id:'9'},
    identity_display:{label:'lux',state:'确定',source:'综合'},voice_initial:{label:'待定'}});
  message(join);
  message({type:'transcript_revision',input_ids:['tail'],text:'放假了，对吧？'});
`,ctx);
assert.equal(vm.runInContext('timelineOrder()',ctx),'head,tail,reply');
assert.equal(vm.runInContext("inputRows.get('head').body.textContent",ctx),'快要。');
assert.equal(vm.runInContext("inputRows.get('tail').body.textContent",ctx),'放假了，对吧？');
console.log('Continuation: explicit joins, stale updates, speaker conflicts, audio and corrections passed');

// The quick binding strip must never offer the historical face editor's candidates.
async function testQuickFaceBinding(){
  const elements=new Map(),get=id=>{if(!elements.has(id))elements.set(id,new Element());return elements.get(id)};
  const observers=new Map(),timers=new Map(),polls=new Map(),listeners=[];
  let now=0;
  const page=vm.createContext({
    document:{getElementById:get,createElement:()=>new Element(),addEventListener(name,fn){
      if(name==='visibilitychange')listeners.push(fn);
    }},
    MutationObserver:class{constructor(fn){this.fn=fn}observe(el){observers.set(el,this.fn)}},
    navigator:{},performance:{now:()=>now},AbortController,console,
    setInterval:(fn,ms)=>polls.set(fn,ms),setTimeout:(fn,ms)=>{timers.set(fn,now+ms);return fn},
    clearTimeout:fn=>timers.delete(fn),fetch:async()=>({ok:true,json:async()=>({people:[]})}),
    Option:class extends Element{constructor(text,value){super();this.textContent=text;this.value=value;}}
  });
  require('./helpers/browser_environment.cjs')(page);
  vm.runInContext(html.match(/<script>([\s\S]*?)<\/script>/)[1],page);
  const dock=get('vision-dock'),camera=get('camera-toggle'),strip=get('quick-face-bind');
  const sel=get('quick-face-person'),apply=get('quick-face-apply'),info=get('quick-face-info');
  get('experience-view').hidden=get('situation-panel').hidden=true;
  camera.ariaPressed='true';dock.hidden=false;dock.firstElementChild={dataset:{display:'compact'}};
  const history='/api/vision/association-frames',current=history+'?current=1';
  const f5={frame:'first',face:'F5',captured:1700000000,object_id:''};
  const active={stream:'s1',faces:[f5],valid_for_ms:5000};
  const people={person:'p1',people:[{id:'p1',name:'甲'},{id:'p2',name:'乙'}]};
  const response=data=>({ok:true,json:async()=>data});
  const calls=[],posts=[];
  let result=response(active),save=response({});
  page.fetch=async(url,options)=>{
    calls.push(url);
    if(options.method==='POST'){posts.push(JSON.parse(options.body));return save;}
    if(url===history)return response({faces:[f5]});
    if(url===current)return result;
    return response(people);
  };
  const poll=page.refreshQuickFaceBind;
  assert.equal(polls.get(poll),2000);
  const choose=()=>{sel.value='p2';sel.onchange();assert.equal(apply.disabled,false)};
  const cleared=()=>{
    assert.equal(strip.hidden,true);assert.equal(info.textContent,'');
    assert.equal(sel.value,'');assert.equal(apply.disabled,true);
    assert.equal(get('quick-face-status').textContent,'');
  };
  await poll();
  assert.deepEqual(calls.slice(0,2),[current,'/api/experiences']);
  assert.match(info.textContent,/最近采样.*\d\d:\d\d:\d\d.*F5/);
  assert.equal(sel.value,'');assert.equal(apply.disabled,true);
  choose();
  result=response({...active,faces:[{...f5,frame:'next'}]});await poll();
  assert.equal(sel.value,'p2');
  result=response({...active,stream:'s2'});await poll();
  assert.equal(sel.value,'');choose();
  result=response({...active,stream:'s2',faces:[{...f5,face:'F6'}]});await poll();
  assert.equal(sel.value,'');assert.equal(apply.disabled,true);

  // A known person or empty camera supersedes F5 even if its GET resolves late.
  let release;
  result=new Promise(resolve=>{release=resolve});const old=poll();
  result=response({faces:[],valid_for_ms:0});await poll();
  release(response(active));await old;cleared();
  await page.refreshFaceBind();
  assert.equal(calls.at(-1),history);
  assert.match(get('face-bind-info').textContent,/F5/);
  get('face-bind-person').value='p2';await get('face-bind-apply').onclick();
  assert.deepEqual(posts.pop(),{frame:'first',face:'F5',object_id:'p2'});
  for(const invalid of [{ok:false},response({...active,valid_for_ms:0}),
    response({...active,faces:[{...f5,object_id:'p1'}]}),response({...active,faces:[f5,f5]})]){
    result=response(active);await poll();choose();
    result=invalid;await poll();cleared();
  }
  // Count time spent awaiting the network, and check the deadline even before timers run.
  result={ok:true,json:async()=>{now+=4900;return active}};await poll();
  assert.equal(timers.get(page.clearQuickFace),now+100);
  now+=100;for(const [callback,at] of timers)if(at<=now)callback();cleared();
  result={ok:true,json:async()=>{now+=5001;return active}};await poll();cleared();
  result=response(active);await poll();choose();now+=5001;
  await apply.onclick();cleared();assert.equal(posts.length,0);
  await poll();choose();
  dock.firstElementChild.dataset.display='hidden';
  observers.get(dock)([{target:dock.firstElementChild,attributeName:'data-display'}]);cleared();
  dock.firstElementChild.dataset.display='compact';await poll();
  camera.ariaPressed='false';observers.get(camera)([{target:camera}]);cleared();
  camera.ariaPressed='true';await poll();
  page.document.hidden=true;listeners.forEach(fn=>fn());cleared();
  page.document.hidden=false;await poll();choose();
  save=new Promise(resolve=>{release=resolve});const pending=apply.onclick();
  assert.deepEqual(posts.pop(),{frame:'first',face:'F5',object_id:'p2',current:true});
  dock.hidden=true;observers.get(dock)([{target:dock}]);cleared();
  dock.hidden=false;result=response({...active,faces:[{...f5,face:'F7'}]});await poll();
  release(response({}));await pending;
  assert.match(info.textContent,/F7/);assert.equal(sel.value,'');
  choose();save={ok:false,text:async()=>'采样已过期'};
  await apply.onclick();cleared();
  await poll();choose();
  result=new Promise(resolve=>{release=resolve});const beforeSave=poll();
  save=response({associated:true});await apply.onclick();cleared();
  release(response(active));await beforeSave;cleared();
  console.log('Quick face binding: scoped sampling, expiry, late replies and historical editing passed');
}
testQuickFaceBinding().catch(error=>{console.error(error);process.exitCode=1;});
