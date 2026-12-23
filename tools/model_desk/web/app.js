// idb 8.0.3 stores each completed turn and its conversation summary atomically.
const chatDatabase = idb.openDB('model-desk-chats', 1, {
  upgrade(db) {
    db.createObjectStore('threads', {keyPath:'id'});
    db.createObjectStore('turns', {autoIncrement:true}).createIndex('thread', 'thread');
  }
});
const chatArchive = {
  async list() { return (await chatDatabase).getAll('threads'); },
  async turns(id) { return (await chatDatabase).getAllFromIndex('turns','thread',id); },
  async append(thread,user,assistant) {
    const tx=(await chatDatabase).transaction(['threads','turns'],'readwrite');
    await Promise.all([
      tx.objectStore('threads').put(thread),
      tx.objectStore('turns').add({thread:thread.id,user,assistant}),
      tx.done
    ]);
  }
};
const $ = s => document.querySelector(s);
const scenes = {
  image: ['图片生成','输入描述，生成图片','IMAGE'],
  chat: ['多模态聊天','用文字或图片进行多轮对话','LLM'],
  asr: ['语音转写','上传音频，提取文字内容','ASR'],
  tts: ['语音合成','把输入的文字转换为语音','TTS']
};
const escapeText = s => String(s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
let models = JSON.parse(localStorage.getItem('model-desk.models') || '[]');
let page = 'home', editing = null, activeId = '', renderVersion = 0, audioUrl;
const threads = new Map(), selectedThreads = new Map(), pendingThreads = new Set();
let archiveAvailable = true;
function currentThread(modelId){
  const selected=selectedThreads.get(modelId);
  if(selected)return selected;
  const recent=[...threads.values()].filter(t=>t.modelId===modelId).sort((a,b)=>b.updated-a.updated)[0];
  const id=recent?.id || crypto.randomUUID();
  selectedThreads.set(modelId,id);
  return id;
}
async function threadMessages(id){
  return (await chatArchive.turns(id)).flatMap(turn=>[turn.user,turn.assistant]);
}
function refreshThreadPicker(){
  const picker=$('#thread-picker');
  if(!picker)return;
  const selected=currentThread(activeId);
  const history=[...threads.values()].filter(t=>t.modelId===activeId).sort((a,b)=>b.updated-a.updated);
  picker.replaceChildren();
  if(!threads.has(selected))picker.add(new Option('新对话',selected));
  for(const t of history)picker.add(new Option(t.title+' · '+new Date(t.updated).toLocaleString('zh-CN',{month:'numeric',day:'numeric',hour:'2-digit',minute:'2-digit'}),t.id));
  picker.value=selected;
}
async function openChatHistory(){
  const id=currentThread(activeId), version=renderVersion;
  refreshThreadPicker();
  $('#thread-picker').onchange=e=>{selectedThreads.set(activeId,e.target.value);render()};
  $('#new-thread').onclick=()=>{selectedThreads.set(activeId,crypto.randomUUID());render()};
  $('#task .primary').disabled=pendingThreads.has(id) || !archiveAvailable;
  if(!archiveAvailable){$('#status').textContent='当前浏览器无法打开本地聊天记录库。';return}
  try{
    const messages=await threadMessages(id);
    if(version===renderVersion)historyView(messages);
  }catch{if(version===renderVersion)$('#status').textContent='无法读取本地聊天记录。'}
}

const save = () => localStorage.setItem('model-desk.models',JSON.stringify(models));
// Older configurations used only the local service and had no project assignment.
models = models.map(model => ({project: '', deployment: 'local', ...model}));
let scopeFilter = '*', locationFilter = '*';
const projects = () => [...new Set(['匠石项目', 'web open', ...models.map(m => m.project).filter(Boolean)])];
const locationName = m => m.deployment === 'remote' ? '远程服务器' : '本机';
const scopeName = m => m.project || '各项目可用';
const modelKey = m => m.model.trim();
const baseSettings = new Map(JSON.parse(localStorage.getItem('model-desk.bases') || '[]'));
const paramNames=['max_tokens','historyTurns','inputLimit','thinking','temperature','top_p','systemPrompt'];
function resolvedParams(model) {
  const params={...baseSettings.get(modelKey(model)), ...model.generation};
  delete params.inputLimit;
  delete params.thinking;
  return params;
}
function formModel(){
  const f=$('#config');
  return {...models.find(m=>m.id===editing),model:f.model.value};
}
function loadParamFields(){
  const f=$('#config'), m=formModel(), base=baseSettings.get(modelKey(m)) || {};
  const common=f.paramLayer.value==='base';
  const values=common?base:(m.generation || {});
  for(const name of paramNames){
    const field=f.elements[name];
    field.value=values[name] ?? '';
    const hint=common?'服务默认':('沿用基础设置'+(base[name]!==undefined?' · '+base[name]:''));
    if(name==='thinking')field.options[0].textContent=hint;
    else field.placeholder=hint;
  }
  $('#layer-help').textContent=common?'同一模型的所有接入配置共用这份参数。':'只填写这项接入需要不同的参数，其余随基础设置更新。';
}
function chatInput(model) {
  return model?.chatInput || 'unknown';
}
function capabilityLabel(model) {
  if (model.kind !== 'chat') return scenes[model.kind][2];
  return {vision:'多模态聊天（文字和图片）',text:'文字聊天',unknown:'聊天（输入能力待确认）'}[chatInput(model)];
}
function available() {
  return models.filter(m => (scopeFilter === '*' || !m.project || m.project === scopeFilter)
    && (locationFilter === '*' || m.deployment === locationFilter));
}
function filters() {
  const chips = [['*','全部'],['','各项目可用'], ...projects().map(p => [p,p])];
  return '<div class="filters"><div class="chips" aria-label="适用范围">' + chips.map(([value,label]) =>
    '<button data-scope="' + escapeText(value) + '" aria-pressed="' + (value === scopeFilter) + '">' + escapeText(label) + '</button>').join('') +
    '</div><select aria-label="筛选部署位置" id="location-filter">' + [['*','全部部署位置'],['local','仅本机'],['remote','仅远程服务器']].map(([v,l]) =>
      '<option value="'+v+'" '+(v===locationFilter?'selected':'')+'>'+l+'</option>').join('')+'</select></div>';
}
function list() {
  const visible = available().sort((a,b) => Number(Boolean(b.project)) - Number(Boolean(a.project)));
  if (!visible.length) return '<div class="panel empty"><div><b>'+(models.length?'当前筛选下暂无模型':'接入你的第一个模型')+'</b><p class="muted">接入时可指定适用范围和部署位置。</p></div><button data-add>接入模型</button></div>';
  return '<div class="service-grid">'+visible.map(m=>{
    const source=Object.keys(m.generation || {}).length?'含特殊参数':'沿用基础参数';
    return '<div class="service-card"><span class="badge">'+escapeText(scopeName(m))+'</span>'+
      '<h3>'+escapeText(m.name||m.model)+'</h3><p class="muted">'+capabilityLabel(m)+' · '+locationName(m)+'</p>'+
      '<code>'+escapeText(m.endpoint)+'</code>'+
      (m.kind==='chat'?'<small>'+source+'</small>':'')+
      '<footer>'+control(m)+'<button data-edit="'+m.id+'">编辑</button><button data-run="'+m.id+'">试用</button></footer></div>';
  }).join('')+'</div>';
}
function control(m){
  return '<button data-check="'+m.id+'">检查连接</button>';
}

const glyph = name => `<svg class="glyph" aria-hidden="true"><use href="#i-${name}"/></svg>`;

function pageHeading(title,description=''){
  return `<div class="page-heading"><h1>${escapeText(title)}</h1>
    ${description ? '<p>'+escapeText(description)+'</p>' : ''}</div>`;
}

function environmentItem(label,value,extra='',className=''){
  return `<div class="environment-item">
    <strong>${label}</strong>
    <span class="environment-value ${className}">${escapeText(value)}</span>
    <button type="button" class="copy" aria-label="复制${label}" title="复制${label}" ${value?'':'disabled'}>${glyph('copy')}</button>
    ${extra}
  </div>`;
}

function toggleField(name,label,first,second){
  return `<div class="toggle-field" role="group" aria-label="${label}">
    <span>${label}</span>
    <div class="segments">${[first,second].map(([value,text],index)=>
      `<label><input type="radio" name="${name}" value="${value}" ${index===0?'checked':''}><span>${text}</span></label>`
    ).join('')}</div>
  </div>`;
}

function syncThinking(form){
  for(const select of form.querySelectorAll('select[data-effort]')){
    const name=select.dataset.effort, row=launchConfig.thinking?.[name];
    const choose=form.elements[name], follows=row?.inherited&&!choose.value;
    const chat=follows?form.elements.chat.value:'';
    const choice=choose.value||chat||row?.choice;
    const model=row?.models[choice];
    const value=select.value;
    const inherited=follows&&form.elements.effort_chat.value;
    if(row?.inherited)choose.options[0].textContent='沿用匠石 · '+((chat||row.choice).split('|')[1]||'项目默认');
    const same=choice===row?.choice;
    const level=inherited?inherited.split('|').pop():same?row?.current:model?.default;
    const caption=model?.levels[level];
    select.replaceChildren(new Option(caption?((same&&!inherited?'沿用':'默认')+' · '+caption):'随项目配置',''));
    const levels=Object.entries(model?.levels||{});
    select.disabled=levels.length<2;
    if(!select.disabled){
      for(const [code,label] of levels){
        const option=new Option(label,choice+'|'+code);
        select.add(option);
        if(option.value===value)select.value=value;
      }
    }
  }
}
// The menu and tooltip keep the original IDs. Show the source beside the current value.
function syncLaunchFields(form){
  syncThinking(form);
  for(const select of form.querySelectorAll('select')){
    select.title=select.selectedOptions[0]?.textContent || '';
    const field=select.closest('.model-choice');
    if(!field)continue;
    const [prefix, ...rest]=select.title.split(' · ');
    const source=rest.length ? prefix : '';
    const model=rest.length ? rest.join(' · ') : select.title;
    field.querySelector('.hint').textContent=source==='沿用项目设置' ? '项目默认' : source;
    field.querySelector('.model-value').textContent=model.replace(/^mlx-community\//,'');
  }
}

function bindCopy(button){
  button.onclick=async()=>{
    const item=button.closest('.environment-item');
    const value=item.querySelector('.environment-value');
    const feedback=button.closest('.environment').querySelector('[role="status"]');
    try{
      await navigator.clipboard.writeText(value.textContent);
      button.innerHTML=glyph('check');
      feedback.textContent='已复制'+item.querySelector('strong').textContent;
    }catch{
      feedback.textContent='请手动复制选中的内容';
      window.getSelection().selectAllChildren(value);
    }
    clearTimeout(feedback.timer);
    feedback.timer=setTimeout(()=>{
      feedback.textContent='';
      for(const b of feedback.parentElement.querySelectorAll('.copy'))b.innerHTML=glyph('copy');
    },1800);
  };
}

let launchConfig={};
function appSettings(){
  const subjects=Object.entries(launchConfig.subjects || {}).map(([id,name])=>'<option value="'+escapeText(id)+'">'+escapeText(name)+' · '+escapeText(id)+'</option>').join('');
  const option=(value,label)=>'<option value="'+escapeText(value)+'">'+escapeText(label)+'</option>';
  const modelOptions=catalog=>Object.entries(catalog||{}).flatMap(([service,models])=>
    models.map(model=>option(service+'|'+model,(service==='mlx'?'本机 MLX · ':'')+model))).join('');
  const chatModels=modelOptions(launchConfig.models), visionModels=modelOptions(launchConfig.visionModels);
  const voiceLabels={online:'火山在线',local:'本机离线',qwen:'本机 Qwen ASR',bailian:'阿里云百炼',deepgram:'Deepgram'};
  const voiceOptions=(names,defaultValue)=>option('project','沿用项目设置 · '+(voiceLabels[defaultValue] || defaultValue || '默认'))+names.map(n=>option(n,voiceLabels[n])).join('');
  if(launchConfig.error)return pageHeading('应用设置')+'<p role="alert">'+escapeText(launchConfig.error)+'</p>';
  const choice = (name,label,options) =>
    `<label>${label}<span class="model-choice">
      <select name="${name}">${options}</select>
      <span class="selection" aria-hidden="true"><span class="model-value"></span><span class="hint"></span></span>
    </span></label>`;
  const routeField = (name,label) => {
    const model = name==='chat' ? launchConfig.current : name==='vision' ? launchConfig.visionCurrent : launchConfig.routeModels?.[name];
    const defaults=option('', '沿用匠石 · '+(model || '项目默认'));
    return '<div class="launch-route">'+choice(name,label,defaults+(name==='vision'?visionModels:chatModels))+
      '<label>思考等级<select name="effort_'+name+'" data-effort="'+name+'" aria-label="'+label+'的思考等级"></select></label></div>';
  };
  const machineAddresses = Object.entries(launchConfig.phoneAddresses || {});
  // Older launchers accept only a LAN address listed by the server.
  const supportsPhoneHost = Object.hasOwn(launchConfig,'publicAddress');
  const publicAddress = launchConfig.publicAddress || '';
  const otherAddresses = machineAddresses.slice(1).map(([ip,label])=>label+' '+ip).join('，');
  const phoneChoices = machineAddresses.map(([ip,label])=>option(ip,label+' · '+ip));
  if(publicAddress && !machineAddresses.some(([ip])=>ip===publicAddress)) phoneChoices.push(option(publicAddress,'外网地址 · '+publicAddress));
  return `<div class="app-workspace">
    <h1 class="visually-hidden">应用设置</h1>
    <div class="app-switch segments" role="group" aria-label="选择应用">
      <button type="button" data-show-app="jshi" aria-pressed="true">匠石</button>
      <button type="button" data-show-app="webui" aria-pressed="false">Open WebUI</button>
    </div>
    <form class="launcher" data-app="jshi" aria-label="匠石">
      <div class="launch-controls">
        <div class="launch-actions">
          <button class="primary">${glyph('play')}启动并打开匠石</button>
        </div>
      </div>
      <div role="status" class="launch-status"></div>
      <div class="settings-sheet">
        <div class="settings-column">
          <section>
            <div class="section-heading">
              <h2>对话模型</h2>
              <button type="button" class="help-button" aria-expanded="false" aria-controls="prompt-guide">提示词分工${glyph('down')}</button>
            </div>
            <dl class="prompt-guide help" id="prompt-guide" hidden>
              <dt>快思考作答</dt><dd>读取当前环境场，判断谁在和谁说话、是否接话或转交慢思考。有新依据时可提出修订。</dd>
              <dt>慢思考作答</dt><dd>读取当前环境场，结合现场、对话和相关记忆决定怎样回应或行动，也可提出有依据的修订。</dd>
              <dt>思考</dt><dd>后台反思和回忆复查。可以单独启用本机模型深入思考，不影响前台作答。</dd>
              <dt>本机 MLX</dt><dd>须先启动项目配置的本机模型。限量档给出最多可用的思考 token 数，千问 4 另有原生低、高、超高三档。原生档由模型决定思考量，仍受总输出和超时限制。</dd>
              <dt>DeepSeek</dt><dd>可选择关闭、低、高或最高。提高等级可能增加等待时间和用量。</dd>
              <dt>慢看</dt><dd>对照新旧画面，记录现场有什么变化。</dd>
              <dt>快思考写场</dt><dd>整理交往片场，记录谁对谁说了什么、回应实际到了哪一步。环境场由后台整理，本轮只写交往片场。</dd>
              <dt>慢思考写场</dt><dd>接收已采纳的认识修订，结合本轮经历与未完事项整理当前人格的主认知片场。</dd>
            </dl>
            ${routeField('chat','默认对话模型')}
            ${routeField('voice_jev','快思考作答')}
            ${routeField('cognition','慢思考作答')}
            ${routeField('introspection','思考')}
            <p class="field-routing">思考用于后台反思与回忆复查。选择本机 MLX 前，请先启动已配置的本机模型服务。</p>
            <label class="launch-key" hidden>OpenAI API Key<input name="apiKey" type="password" autocomplete="off" placeholder="已配置可留空"></label>
          </section>
          <section>
            <div class="section-heading"><h2>视觉与写场</h2></div>
            ${routeField('vision','慢看')}
            ${routeField('voice_jev_scene','快思考写场')}
            ${routeField('write_zone','慢思考写场')}
            <p class="field-routing">慢看与两项片场写场可分别选用模型。选择「沿用匠石」会使用项目配置。</p>
          </section>
        </div>
        <div class="settings-column">
          <section>
            <div class="section-heading">
              <h2>会话设置</h2>
              <button type="button" class="help-button" aria-expanded="false" aria-controls="session-guide">设置说明${glyph('down')}</button>
            </div>
            <p class="help" id="session-guide" hidden>主体、网页入口和记忆模块在新进程启动时生效。选择手机采集会使用手机的麦克风和摄像头。火山语音识别可配合本地声纹库识别说话人。</p>
            <label>主体<select name="subject">${subjects}</select></label>
            ${choice('memory','记忆模块',option('','项目默认 · '+(launchConfig.defaultMemory || '默认'))+(launchConfig.memory || []).map(m=>option(m,m)).join(''))}
            ${toggleField('mode','网页入口',['vision','语音＋图像'],['voice','语音'])}
          </section>
          <section>
            <div class="section-heading"><h2>采集与识别</h2></div>
            ${toggleField('capture','采集来源',['desktop','电脑'],['phone','手机'])}
            <label class="phone-network" hidden>本机地址<select name="phoneIp">${phoneChoices.join('') || option('','未检测到网络地址')}</select></label>
            ${supportsPhoneHost ? '<label class="phone-network" hidden>手机打开的地址<input name="phoneHost" placeholder="选填域名，留空使用所选地址"></label>' : ''}
            <small class="phone-help" hidden>${supportsPhoneHost
              ? '手机和这台电脑连同一个 Wi-Fi 时，选当前网络地址。不在同一个 Wi-Fi 时，选外网地址；路由器要把手机端口转到这台电脑。要用域名时，写在「手机打开的地址」。'
              : '手机和电脑连接同一局域网。用配对码连接后，在交谈页开始采集。'}</small>
            ${choice('asr','语音识别',voiceOptions(['online','local','qwen','bailian','deepgram'],launchConfig.asr))}
            ${choice('tts','语音播报',voiceOptions(['online','local'],launchConfig.tts))}
            <label>本地声纹库<select name="speaker">${Object.entries(launchConfig.banks || {}).map(([name,count])=>option(name,name.toUpperCase()+' · '+count+' 条记录')).join('')}</select></label>
          </section>
        </div>
      </div>
      <div class="environment">
        ${environmentItem('当前网络地址',machineAddresses[0]?.[0] || '',
          '<small>'+escapeText(machineAddresses[0]?.[1] || '未检测到网络地址')+
          (otherAddresses?' · '+escapeText(otherAddresses):'')+
          (supportsPhoneHost?' · 外网地址 '+escapeText(publicAddress || '未检测到'):'')+'</small>')}
        ${environmentItem('存档位置',launchConfig.directory || '',launchConfig.directory?'':'<small>未找到目录</small>')}
        <small role="status"></small>
      </div>
    </form>
    <form class="launcher" data-app="webui" aria-label="Open WebUI" hidden>
      <div class="launch-controls">
        <div class="launch-actions"><button class="primary">${glyph('play')}启动并打开 Open WebUI</button></div>
      </div>
      <div role="status" class="launch-status"></div>
      <section class="panel webui-settings">
        <h2>Open WebUI</h2>
        <p class="muted">启动后打开聊天页。若服务已在运行，将直接打开。</p>
      </section>
    </form>
  </div>`;
}
function openLaunchTab(){
  const tab=window.open('about:blank','_blank');
  if(!tab)return null;
  tab.opener=null;
  const doc=tab.document;
  doc.title='正在打开应用 · Model Desk';
  doc.documentElement.lang='zh-CN';
  // The blank tab must render immediately, even if the service is busy starting.
  const style=doc.createElement('style');
  style.textContent=`
    body { margin:0; min-height:100vh; display:grid; align-content:center; justify-items:center;
           background:#fafafa;
           color:#55555e; font:15px/1.6 system-ui; text-align:center; overflow-wrap:anywhere }
    .brand { display:flex; align-items:center; gap:10px; font-size:24px; font-weight:700; color:#202025; letter-spacing:-1px }
    p { max-width:min(90vw,560px) }
    .loading::before { content:''; display:inline-block; width:13px; height:13px; margin-right:8px;
                       vertical-align:-.2em; border:2px solid #5941ce; border-right-color:transparent; border-radius:50% }
    @media(prefers-reduced-motion:no-preference) { .loading::before { animation:spin .9s linear infinite } }
    @keyframes spin { to { transform:rotate(360deg) } }`;
  doc.head.append(style);
  const message=doc.createElement('p');
  message.setAttribute('role','status');
  message.className='loading';
  message.textContent='正在检查服务，应用就绪后会自动打开…';
  doc.body.append($('.brand').cloneNode(true),message);
  return tab;
}

function bindLaunchers(){
  document.querySelectorAll('.environment .copy').forEach(bindCopy);
  for(const button of document.querySelectorAll('.help-button')){
    const help=document.getElementById(button.getAttribute('aria-controls'));
    button.onclick=()=>{
      help.hidden=!help.hidden;
      button.setAttribute('aria-expanded',String(!help.hidden));
    };
  }
  const switches = document.querySelectorAll('[data-show-app]');
  switches.forEach(button => button.onclick = () => {
    for (const target of switches) target.setAttribute('aria-pressed', String(target === button));
    for (const form of document.querySelectorAll('.launcher')) form.hidden = form.dataset.app !== button.dataset.showApp;
  });
  for(const form of document.querySelectorAll('.launcher')){
    const key='model-desk.launch.'+form.dataset.app;
    const saved=JSON.parse(localStorage.getItem(key) || '{}');
    if(saved.voice){saved.asr ??= saved.voice;saved.tts ??= saved.voice;}
    for(const radio of form.querySelectorAll('input[type=radio]')){
      if(saved[radio.name]===radio.value)radio.checked=true;
    }
    for(const select of form.querySelectorAll('select')){
      if([...select.options].some(o=>o.value===saved[select.name]))select.value=saved[select.name];
    }
    if(form.elements.phoneHost)form.elements.phoneHost.value=saved.phoneHost || '';
    const sync=()=>{
      syncLaunchFields(form);
      const field=form.querySelector('.launch-key');
      if(form.elements.capture){
        const phone=form.elements.capture.value==='phone';
        for(const node of form.querySelectorAll('.phone-network, .phone-help')) node.hidden=!phone;
      }
      if(field){
        field.hidden=![...form.querySelectorAll('select')].some(select=>select.value.startsWith('openai|'));
        field.querySelector('input').disabled=field.hidden;
      }
    };
    sync();
    form.onchange=()=>{
      sync();
      const data=new FormData(form);
      data.delete('apiKey');
      // The application owns saved levels. A stale browser selection must not overwrite later edits.
      for(const select of form.querySelectorAll('select[data-effort]'))data.delete(select.name);
      localStorage.setItem(key,JSON.stringify(Object.fromEntries(data)));
    };
    form.onsubmit=async event=>{
      event.preventDefault();
      const button=form.querySelector('.primary'), status=form.querySelector('.launch-status');
      const tab=openLaunchTab();
      button.disabled=true;status.textContent='正在检查并启动服务…';
      try{
        const response=await fetch('/launch/'+form.dataset.app,{method:'POST',headers:{'Content-Type':'application/json','X-Model-Desk':'1'},body:JSON.stringify(Object.fromEntries(new FormData(form)))});
        const result=await response.json();if(!response.ok)throw Error(result.error || '启动失败');
        if(form.dataset.app==='jshi'){
          try {
            const options=await fetch('/launch-options');
            if(options.ok){
              launchConfig=await options.json();
              const current={chat:launchConfig.current, vision:launchConfig.visionCurrent, ...launchConfig.routeModels};
              for(const [name,model] of Object.entries(current)){
                if(form.elements[name])form.elements[name].options[0].textContent='沿用匠石 · '+(model || '项目设置');
              }
              syncLaunchFields(form);
            }
          } catch {}
        }
        const destination=new URL(result.url,location.href);
        if(form.dataset.app==='jshi')destination.searchParams.set('source',result.phone?'phone':'');
        const link=document.createElement('a');link.href=destination.href;link.target='_blank';link.rel='noopener';link.textContent='打开应用网页';
        if(form.elements.apiKey)form.elements.apiKey.value='';
        status.replaceChildren(result.reused?'已复用运行中的服务。':'服务已就绪。',link);
        if(result.phone){
          const title=document.createElement('strong'), address=document.createElement('p'), cert=document.createElement('a');
          title.textContent='配对码　'+result.phone.code;
          address.textContent='用 iPhone 的 Safari 打开 '+result.phone.url;
          cert.href='/iphone-ca.cer';cert.download='iphone-ca.cer';cert.textContent='下载 iPhone 公开证书';
          status.replaceChildren(title,address,cert,'。首次连接时，把公开证书传到 iPhone，在 Safari 或「文件」中打开并安装，再到「设置 → 通用 → 关于本机 → 证书信任设置」启用完全信任。',document.createElement('br'),link);
        }
        if(tab && !tab.closed)tab.location.replace(destination.href);
      }catch(err){
        status.textContent=err.message;
        if(tab && !tab.closed){
          tab.document.title='启动失败 · Model Desk';
          const message=tab.document.querySelector('[role="status"]');
          if(message){
            message.classList.remove('loading');
            message.textContent='启动失败：'+err.message;
          }
        }
      }finally{button.disabled=false}
    };
  }
}
function chatPanel(options, model){
  const choices=options.map(m=>'<option value="'+m.id+'" '+(m.id===model.id?'selected':'')+'>'+escapeText(m.name||m.model)+' · '+escapeText(scopeName(m))+'</option>').join('');
  const attachment=chatInput(model)==='text'?'':`<input hidden id="chat-picture" name="picture" type="file" accept="image/png,image/jpeg,image/webp">
    <button type="button" id="attach" aria-label="附加图片" title="附加图片"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="m8 13 6-6a3 3 0 0 1 4 4l-8 8a5 5 0 0 1-7-7l9-9"/></svg></button>`;
  return `<form id="task" class="chat-layout">
    <div class="chat-scroll">
      <details class="chat-options"><summary>模型与对话设置</summary>${filters()}
        <label>当前模型<select id="selection">${choices}</select></label>
        <div class="thread-tools"><label>历史对话<select id="thread-picker"></select></label><button type="button" id="new-thread">＋ 新对话</button></div>
        <button type="button" data-edit="${model.id}">聊天参数</button> ${model.service?control(model):''}
      </details>
      <div class="result" id="history"></div><div id="output"></div>
      <details id="detail" hidden><summary>调用详情</summary><pre></pre></details>
    </div>
    <div class="composer"><p id="status" role="status"></p><span id="attached-name"></span>
      <div class="composer-line">${attachment}<textarea name="input" rows="1" aria-label="消息" placeholder="输入消息…"></textarea>
        <button class="primary" aria-label="发送消息" title="发送消息"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 19V5m-6 6 6-6 6 6"/></svg></button>
      </div>
    </div>
  </form>`;
}
function render(next=page) {
  page=next; renderVersion++;
  document.body.classList.remove("chat-open");
  if(scopeFilter && scopeFilter !== '*' && !projects().includes(scopeFilter))scopeFilter='*';
  if(audioUrl){URL.revokeObjectURL(audioUrl);audioUrl=null}
  const titles={home:'模型设置',apps:'应用设置',try:'简单调用'};
  const title=titles[page] || scenes[page][0];
  document.title=title+' · Model Desk';
  document.querySelectorAll('nav button').forEach(button=>{
    if(button.dataset.page===(titles[page]?page:'try'))button.setAttribute('aria-current','page');
    else button.removeAttribute('aria-current');
  });
  if(page==='home'){
    $('#content').innerHTML=pageHeading('模型设置','同一个模型可供多个项目使用，按需启动各自的服务。')+filters()+'<section><div class="line"><h2>模型服务</h2><small>'+available().length+' 个配置</small></div>'+list()+'<p class="muted footnote">语音识别与合成共用一个服务，首次调用时加载对应模型。</p></section>';
    return;
  }
  if(page==='apps'){$('#content').innerHTML=appSettings();bindLaunchers();return}
  if(page==='try'){
    $('#content').innerHTML=pageHeading('简单调用')+'<div class="cards">'+Object.entries(scenes).map(([k,s])=>'<button class="card" data-page="'+k+'"><strong>'+s[0]+'</strong><span>'+s[1]+'</span>'+glyph('open')+'</button>').join('')+'</div>';return;
  }
  const options=available().filter(m=>m.kind===page);
  if(!options.some(m=>m.id===activeId))activeId=options[0]?.id || '';
  const selectedModel=options.find(m=>m.id===activeId);
  if(page==='chat' && selectedModel){
    document.body.classList.add('chat-open');
    $('#content').innerHTML='<div class="chat-heading"><h1>多模态聊天</h1><small>'+escapeText(selectedModel.name||selectedModel.model)+'</small></div>'+chatPanel(options,selectedModel);
    const form=$('#task');
    if(form.picture){
      $('#attach').onclick=()=>form.picture.click();
      form.picture.onchange=()=>{$('#attached-name').textContent=form.picture.files[0]?.name || ''};
    }
  }else $('#content').innerHTML=pageHeading(title,scenes[page][1])+filters()+(options.length?'<form id="task" class="panel"><label>当前模型<select id="selection">'+options.map(m=>'<option value="'+m.id+'" '+(activeId===m.id?'selected':'')+'>'+escapeText(m.name||m.model)+' · '+escapeText(scopeName(m))+' · '+locationName(m)+'</option>').join('')+'</select></label>'+(page==='chat'?'<div class="thread-tools"><label>历史对话<select id="thread-picker"></select></label><button type="button" id="new-thread">＋ 新对话</button></div><button type="button" data-edit="'+activeId+'">聊天参数</button> ':'')+ (models.find(m=>m.id===activeId)?.service ? control(models.find(m=>m.id===activeId)) : '')+'<div class="result" id="history"></div>'+(page==='asr'?'<label>音频文件<input required type="file" accept="audio/*,.m4a,.mp4,.webm" name="file"></label>':'<label>'+ (page==='chat'?'消息':page==='image'?'画面描述':'合成文本')+'<textarea name="input" placeholder="在此输入文字…"></textarea></label>')+(page==='chat' && chatInput(selectedModel)!=='text'?'<label>附加图片（可选）<input name="picture" type="file" accept="image/png,image/jpeg,image/webp"></label>':'')+(page==='tts'?'<label>音色<input name="voice" required value="Vivian"></label>':'')+'<button class="primary">'+({chat:'发送消息',asr:'开始转写',tts:'生成语音',image:'生成图片'}[page])+'</button><p role="status" id="status"></p><div class="result" id="output"></div><details id="detail" hidden><summary>调用详情</summary><pre></pre></details></form>':'<div class="panel empty"><div><b>还没有'+title+'模型</b><p class="muted">可调整筛选条件，或接入支持此能力的模型。</p></div><button data-add>接入模型</button></div>');
  if(options.length){
    $('#selection').onchange=e=>{activeId=e.target.value;render()};
    $('#task').onsubmit=run;
    if(page==='chat')openChatHistory();
  }
}
function revealResult(element){
  if(!element)return;
  requestAnimationFrame(()=>{
    if(!element.isConnected || document.querySelector('dialog[open]'))return;
    const rect=element.getBoundingClientRect();
    if(rect.top<12 || rect.bottom>window.innerHeight-12){
      element.scrollIntoView({block:'start',behavior:'instant'});
    }
  });
}
function historyView(messages){
  const container=$('#history');container.replaceChildren();
  for(const msg of messages){
    const bubble=document.createElement('div');bubble.className='bubble '+msg.role;
    const who=document.createElement('b');who.textContent=msg.role==='user'?'你':'模型';bubble.append(who);
    const parts=Array.isArray(msg.content)?msg.content:[{type:'text',text:msg.content}];
    for(const part of parts){
      if(part.type==='text'){const p=document.createElement('p');p.textContent=part.text;bubble.append(p)}
      else if(part.image_url){const img=new Image();img.src=part.image_url.url;img.alt='附加图片';bubble.append(img)}
    }
    container.append(bubble);
  }
  const last=container.lastElementChild, scroll=container.closest('.chat-scroll');
  if(last && scroll)requestAnimationFrame(()=>{
    if(last.isConnected)scroll.scrollTop+=last.getBoundingClientRect().top-scroll.getBoundingClientRect().top-12;
  });
}
function configure(m){
  editing=m?.id || null;
  const f=$('#config'); f.reset();
  const project = m ? m.project : (scopeFilter === '*' ? '' : scopeFilter);
  f.scope.value = project ? 'special' : 'common';
  f.project.value = project;
  f.deployment.value = m?.deployment || (locationFilter === 'remote' ? 'remote' : 'local');
  $('#projects').replaceChildren(...projects().map(p => new Option(p,p)));
  updateScope();
  f.endpoint.value=m?.endpoint || (f.deployment.value==='local'?'http://127.0.0.1:11434/v1':'');
  f.model.value=m?.model || ''; f.kind.value=m?.kind || (scenes[page]?page:'chat');
  f.chatInput.value=chatInput(m);
  f.chatInput.disabled=Boolean(m?.service);
  f.paramLayer.value=Object.keys(m?.generation || {}).length?'override':'base';
  f.paramLayer.onchange=loadParamFields;
  f.model.onchange=loadParamFields;
  loadParamFields();
  $('#think-level').hidden=true;
  $('#input-limit').hidden=true;
  f.kind.onchange=()=>{
    const chat=f.kind.value==='chat';
    $('#input-capability').hidden=!chat;
    $('#generation').hidden=!chat;
    $('#generation').disabled=!chat;
  };
  f.kind.onchange();
  f.alias.value=m?.name || '';
  for(const input of [f.endpoint,f.model,f.deployment,f.kind])input.disabled=Boolean(m?.service);
  $('#discover').hidden=Boolean(m?.service);
  $('#formtitle').textContent=m?'编辑模型':'接入模型';
  $('#formmsg').textContent='';$('#discovered').replaceChildren();
  $('#remove')?.remove();
  if(m && !m.service){
    const b=document.createElement('button');b.id='remove';b.type='button';b.textContent='移除配置';f.querySelector(".settings-actions").prepend(b);
    b.onclick=()=>{if(confirm('移除此模型配置？')){models=models.filter(x=>x.id!==editing);save();$('#dialog').close();render()}};
  }
  $('#dialog').showModal();
}
async function api(endpoint,route,body){
  const headers={'X-Model-Endpoint':endpoint};
  if(body && !(body instanceof FormData)){headers['Content-Type']='application/json';body=JSON.stringify(body)}
  const r=await fetch('/api/'+route,{method:'POST',headers,body});
  window.lastCallStatus=r.status;
  if(!r.ok){let msg='服务返回 '+r.status;try{const data=await r.json();msg=data.error?.message || data.detail || msg}catch{}throw Error(msg)}
  return r;
}
$('#discover').onclick=async e=>{
  const b=e.currentTarget, f=$('#config');b.disabled=true;$('#formmsg').textContent='正在查询…';
  try{const r=await api(endpointFor(f),'models');const {data}=await r.json();
    $('#discovered').replaceChildren(...data.map(m=>new Option(m.id,m.id)));
    if(data.length && !f.model.value)f.model.value=data[0].id;
    $('#formmsg').textContent='发现 '+data.length+' 个模型，可在模型 ID 中选择。';
  }catch(err){$('#formmsg').textContent=err.message}finally{b.disabled=false}
};
function updateScope(){
  const f=$('#config'), special=f.scope.value==='special';
  $('#project-field').hidden=!special;
  f.project.required=special;
}
$('#config').scope.onchange=updateScope;
document.addEventListener('change',e=>{
  if(e.target.id==='location-filter'){locationFilter=e.target.value;render()}
});
function endpointFor(f) {
  const u=new URL(f.endpoint.value.trim());
  if(!['http:','https:'].includes(u.protocol)||u.username||u.password||u.search||u.hash)
    throw Error('请输入 HTTP 或 HTTPS 服务地址。');
  if(f.deployment.value==='local' && !['localhost','127.0.0.1','[::1]'].includes(u.hostname))
    throw Error('此地址位于其他主机，请选择远程服务器。');
  return u.href.replace(/\/+$/,'');
}
$('#config').onsubmit=e=>{
  e.preventDefault();const f=e.target;
  let endpoint;try{endpoint=endpointFor(f)}catch(err){$('#formmsg').textContent=err.message;return}
  const project=f.scope.value==='special'?f.project.value.trim():'';
  if(f.scope.value==='special' && (!project || project==='*')){$('#formmsg').textContent='请输入有效的项目或场景名称。';return}
  const item={...models.find(m=>m.id===editing),name:f.alias.value.trim(),id:editing||crypto.randomUUID(),endpoint,model:f.model.value.trim(),kind:f.kind.value,chatInput:f.kind.value==='chat'?f.chatInput.value:undefined,project,deployment:f.deployment.value};
  let pendingBase;
  if(item.kind==='chat'){
    const params={};
    for(const name of ['historyTurns','max_tokens','temperature','top_p','inputLimit']){
      const value=f.elements[name].value;
      if(value!=='')params[name]=Number(value);
    }
    if(f.thinking.value)params.thinking=f.thinking.value;
    if(f.systemPrompt.value.trim())params.systemPrompt=f.systemPrompt.value.trim();
    const common=f.paramLayer.value==='base';
    const shared=common?params:baseSettings.get(modelKey(item));
    const affected=common?[item,...models.filter(m=>m.id!==item.id && modelKey(m)===modelKey(item))]:[item];
    if(affected.some(m=>{
      const effective={...shared,...(common?m.generation:params)};
      return effective.max_tokens && Number(effective.thinking)>=effective.max_tokens;
    })){
      $('#formmsg').textContent='最大输出需大于思考预算，以便留出回答空间。';return;
    }
    if(common)pendingBase=params;
    else item.generation=params;
  }
  if(!item.model)return;
  if(models.some(m=>m.id!==editing&&m.endpoint===endpoint&&m.model===item.model&&m.kind===item.kind&&m.project===project&&m.deployment===item.deployment)){$('#formmsg').textContent='该模型已接入此场景。';return}
  if(pendingBase){
    baseSettings.set(modelKey(item),pendingBase);
    localStorage.setItem('model-desk.bases',JSON.stringify([...baseSettings]));
  }
  models=editing?models.map(m=>m.id===editing?item:m):[...models,item];save();$('#dialog').close();render();
};
async function chatRequest(model, history){
  const params=resolvedParams(model);
  const messages=params.historyTurns===undefined ? [...history] : history.slice(-(params.historyTurns*2+1));
  if(params.systemPrompt)messages.unshift({role:'system',content:params.systemPrompt});
  const body={model:model.model,messages,stream:false};
  for(const name of ['max_tokens','temperature','top_p'])
    if(params[name]!==undefined)body[name]=params[name];
  if(params.thinking){
    body.enable_thinking=params.thinking!=='off';
    if(body.enable_thinking)body.thinking_budget=Number(params.thinking);
  }
  if(params.inputLimit){
    const input=messages.filter(m=>m.role!=='system').map(m=>({
      role:m.role,content:Array.isArray(m.content)?m.content.map(part=>part.type==='text'
        ? {type:'input_text',text:part.text} : {type:'input_image',image_url:part.image_url.url}):m.content
    }));
    const count=await api(model.endpoint,'responses/input_tokens',{
      model:model.model,input,instructions:params.systemPrompt,enable_thinking:body.enable_thinking
    });
    const {input_tokens:tokens}=await count.json();
    if(!Number.isFinite(tokens))throw Error('服务未返回输入长度');
    if(tokens>params.inputLimit)throw Error('本次输入共 '+tokens+' token，超过设定的 '+params.inputLimit+'。请减少历史轮数、缩短消息或提高上限。');
  }
  return body;
}
async function run(e){
  e.preventDefault();const f=e.target, b=f.querySelector('.primary'), id=activeId, version=renderVersion;
  const m=models.find(m=>m.id===id), thread=m.kind==='chat'?currentThread(id):null;
  if(thread && pendingThreads.has(thread))return;
  if(thread)pendingThreads.add(thread);
  const submittedText=f.input?.value, submittedPicture=f.picture?.files[0];
  let messages=[];
  b.disabled=true;$('#status').textContent='正在处理…';$('#output').replaceChildren();
  const began=performance.now(); let route, metadata={}; window.lastCallStatus=null;
  try{
    let body;
    if(m.kind!=='asr' && !f.input.value.trim() && !(m.kind==='chat' && f.picture?.files.length))throw Error('请输入内容或添加图片');
    if(m.kind==='chat'){let content=f.input.value;
      messages=await threadMessages(thread);
      const picture=submittedPicture;
      if(picture){
        if(picture.size>8*1024*1024)throw Error('请选择小于 8 MB 的图片');
        const url=await new Promise((resolve,reject)=>{const reader=new FileReader();reader.onload=()=>resolve(reader.result);reader.onerror=()=>reject(Error('读取图片失败'));reader.readAsDataURL(picture)});
        content=[{type:'text',text:content||'请描述这张图片。'},{type:'image_url',image_url:{url}}];
      }
      messages.push({role:'user',content});route='chat/completions';body=await chatRequest(m,messages)}
    if(m.kind==='asr'){body=new FormData();body.set('file',f.file.files[0]);body.set('model',m.model);route='audio/transcriptions'}
    if(m.kind==='tts'){body={model:m.model,input:f.input.value,voice:f.voice.value,response_format:'mp3'};route='audio/speech'}
    if(m.kind==='image'){route='images/generations';body={model:m.model,prompt:f.input.value,n:1}}
    const r=await api(m.endpoint,route,body);
    const data=m.kind==='tts'?await r.blob():await r.json();
    if(thread){
      const reply=data.choices?.[0]?.message?.content;
      if(typeof reply!=='string')throw Error('模型返回了无法读取的回复。');
      const user=messages[messages.length-1], assistant={role:'assistant',content:reply};
      const firstText=typeof user.content==='string'?user.content:user.content.find(p=>p.type==='text')?.text;
      const record={id:thread,modelId:id,title:threads.get(thread)?.title || (firstText || '图片对话').slice(0,36),updated:Date.now()};
      await chatArchive.append(record,user,assistant);
      threads.set(thread,record);
      if(page==='chat' && activeId===id && currentThread(id)===thread){
        const restored=await threadMessages(thread);
        if(page==='chat' && activeId===id && currentThread(id)===thread){historyView(restored);refreshThreadPicker()}
      }
    }
    if(renderVersion!==version)return;
    metadata=m.kind==='tts'?{字节数:data.size,格式:data.type}:{返回模型:data.model,用量:data.usage,结束原因:data.choices?.[0]?.finish_reason};
    if(m.kind==='chat')metadata.聊天参数=resolvedParams(m);
    if(m.kind==='image'){
      const item=data.data?.[0];if(!item)throw Error('接口没有返回图片');
      const url=item.b64_json?'data:image/png;base64,'+item.b64_json:new URL(item.url,m.endpoint).href;
      if(!item.b64_json && !/^https?:/.test(url))throw Error('无效的图片地址');
      const img=new Image();img.src=url;img.alt='生成的图片';$('#output').append(img);
    }
    if(thread){
      if(f.input.value===submittedText)f.input.value='';
      if(f.picture && f.picture.files[0]===submittedPicture){f.picture.value='';$('#attached-name').textContent=''}
    }
    if(m.kind==='asr')$('#output').textContent=data.text;
    if(m.kind==='tts'){if(audioUrl)URL.revokeObjectURL(audioUrl);audioUrl=URL.createObjectURL(data);const a=new Audio(audioUrl);a.controls=true;$('#output').append(a)}
    $('#status').textContent='已完成';
    if(!thread)revealResult($('#output'));
  }catch(err){if(version===renderVersion)$('#status').textContent=err.message}finally{
    if(thread){
      pendingThreads.delete(thread);
      if(page==='chat' && activeId===id && currentThread(id)===thread)$('#task .primary').disabled=false;
    }
    b.disabled=false;if(version===renderVersion){
    $('#detail').hidden=false;$('#detail pre').textContent=JSON.stringify({模型:m.model,接口:m.endpoint,路径:route,HTTP:window.lastCallStatus,耗时秒:Number(((performance.now()-began)/1000).toFixed(2)),...metadata},null,2)
  }}
}
document.onclick=e=>{
  const b=e.target.closest('button');if(!b)return;
  if(b.hasAttribute('data-scope')){scopeFilter=b.dataset.scope;render()}
  if(b.dataset.page)render(b.dataset.page);
  if(b.id==='add'||b.hasAttribute('data-add'))configure();
  if(b.dataset.edit){
    configure(models.find(m=>m.id===b.dataset.edit));
    if(page==='chat')$('#generation').scrollIntoView({block:'center'});
  }
  if(b.dataset.check){const m=models.find(x=>x.id===b.dataset.check);b.disabled=true;b.textContent='检查中';api(m.endpoint,'models').then(()=>b.textContent='连接正常').catch(err=>{b.textContent='重试连接';b.title=err.message;alert(err.message)}).finally(()=>b.disabled=false)}
  if(b.dataset.run){activeId=b.dataset.run;render(models.find(m=>m.id===activeId).kind)}
  if(b.id==='close')$('#dialog').close();
};
window.addEventListener('storage',e=>{
  if(e.key==='model-desk.bases'){
    baseSettings.clear();
    for(const [key,value] of JSON.parse(e.newValue || '[]'))baseSettings.set(key,value);
  }
  if(e.key==='model-desk.models') models=JSON.parse(e.newValue || '[]');
});
async function boot(){
  try{for(const t of await chatArchive.list())threads.set(t.id,t)}
  catch{archiveAvailable=false}
  try{
    const launches=await fetch('/launch-options');
    launchConfig=await launches.json();
  }finally{
    const linkedModel=models.find(m=>location.hash==='#try/'+encodeURIComponent(m.id));
    if(linkedModel)activeId=linkedModel.id;
    render(linkedModel?.kind || 'apps');
  }
}
boot();
