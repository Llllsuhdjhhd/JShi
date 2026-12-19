// The canvas is the sole image upload source. Mask coordinates are fractions of the transmitted frame.
function maskRect(a, b) {
  return {x:Math.min(a.x,b.x), y:Math.min(a.y,b.y), w:Math.abs(a.x-b.x), h:Math.abs(a.y-b.y)};
}
function paintMask(ctx, r, w, h) {
  const left = Math.floor(r.x*w), top = Math.floor(r.y*h);
  ctx.fillRect(left, top, Math.ceil((r.x+r.w)*w) - left, Math.ceil((r.y+r.h)*h) - top);
}
class PhoneCamera {
  constructor(ui, session, notice, preview) {
    this.ui = ui; this.session = session; this.notice = notice; this.preview = preview;
    this.lens = 'environment'; this.epoch = 0; this.revision = 0;
    this.canvas = ui('preview'); this.ctx = this.canvas.getContext('2d', {alpha:false});
    this.video = ui('sensor');
    this.video.muted = true; this.video.playsInline = true;
    this.masks = [];
    ui('camera').onclick = () => {if(this.stream||this.opening){this.blocked=true;this.close();}else{this.blocked=false;this.pendingSend=!!this.session()?.camera&&!this.needsConfirmation;this.open();}};
    ui('switchLens').onclick = () => this.flip();
    ui('mask').onclick = () => {
      this.needsConfirmation=true;this.pause(); this.drawing = !this.drawing; this.drag = null; this.render();
    };
    ui('doneMask').onclick = () => { this.drawing=false; this.drag=null; this.render(); };
    ui('undo').onclick = () => { this.needsConfirmation=true;this.pause(); this.masks.pop(); this.saveMasks(); this.render(); };
    ui('sendFrame').onclick = () => {
      if (this.sending || this.pendingSend){this.needsConfirmation=true;this.pause();}
      else this.resume();
      this.render();
    };
    ui('confirmFrame').onclick = () => { this.resume(); this.render(); };
    this.canvas.onpointerdown = e => {
      if (!this.drawing || this.drag) return;
      this.canvas.setPointerCapture(e.pointerId);
      this.drag = {id:e.pointerId, start:this.point(e), end:this.point(e)};
    };
    this.canvas.onpointermove = e => { if (this.drag?.id === e.pointerId) this.drag.end = this.point(e); };
    this.canvas.onpointerup = e => {
      if (this.drag?.id !== e.pointerId) return;
      const r = maskRect(this.drag.start, this.point(e)); this.drag = null;
      if (r.w > .002 && r.h > .002) {this.masks.push(r); this.saveMasks();}
      this.render();
    };
    this.canvas.onpointercancel = () => {this.drag = null;};
    for (const id of ['resolution','interval']) {
      try {
        const saved = localStorage.getItem('phone.'+id);
        if ([...ui(id).options].some(o=>o.value === saved)) ui(id).value = saved;
      } catch {}
      ui(id).onchange = () => {
        try {localStorage.setItem('phone.'+id,ui(id).value);} catch {}
        // Only the size of the painted canvas changes. Fractional masks and
        // the live preview track stay attached to the same field of view.
        if (id === 'resolution' && this.sending) this.resetUploads();
        this.nextAt = 0;
        this.render();
      };
    }
  }
  request(enabled) {
    this.pause();
    if(!enabled||this.blocked||this.drawing||this.needsConfirmation){this.render();return;}
    if(this.shape)this.resume();
    else {this.pendingSend=true;this.open();}
    this.render();
  }
  resume(){
    const s=this.session();
    if(!this.stream||!this.shape||!s?.camera)return;
    this.drawing=false;this.drag=null;this.needsConfirmation=false;this.pendingSend=true;
  }
  point(e) {
    const box = this.canvas.getBoundingClientRect();
    const bounded = v => Math.max(0,Math.min(1,v));
    return {x:bounded((e.clientX-box.left)/box.width), y:bounded((e.clientY-box.top)/box.height)};
  }
  saveMasks() {try {localStorage.setItem(this.shape, JSON.stringify(this.masks));} catch {}}
  restoreMasks() {
    try {
      const rows = JSON.parse(localStorage.getItem(this.shape) || '[]');
      this.masks = rows.filter(r => [r.x,r.y,r.w,r.h].every(n => Number.isFinite(n) && n >= 0 && n <= 1));
    } catch {this.masks = [];}
  }
  async flip() {
    if (!this.stream || this.opening || this.switching || this.drawing) return;
    const previous = this.actualLens;
    const hot = !!this.session()?.camera && (this.sending || this.pendingSend)
      && !this.needsConfirmation && !this.masks.length;
    // The video hardware may be exclusive. Keep the masked canvas, peer
    // connection and audio graph alive while releasing just the old sensor.
    this.switching = {previous, orientation:this.orientation()};
    const s=this.session();
    if(s) s.lastSwitch=performance.now();
    s?.ctx?.resume().catch(()=>{});
    this.needsConfirmation = !!(this.needsConfirmation || this.masks.length);
    this.pause(hot && this.sending);
    this.pendingSend = hot;
    this.releaseSensor();
    this.lens = previous === 'user' ? 'environment' : 'user';
    return this.open();
  }
  orientation() { return screen.orientation?.angle ?? window.orientation ?? 0; }
  cameraFailure(message) {
    const change = this.switching;
    if (change && this.lens !== change.previous) {
      this.releaseSensor();
      this.lens = change.previous;
      change.restoring = true;
      this.render();
      return this.open();
    }
    this.close();
    this.notice(message);
  }
  async open() {
    if (!this.session()?.online || this.opening || this.stream) return;
    const epoch = ++this.epoch;
    this.opening = true; this.render();
    const fail = () => {
      if (epoch===this.epoch && !this.shape)
        this.cameraFailure('没有收到镜头画面，请点摄像头重试。');
    };
    if (this.switching) this.watchdog = setTimeout(fail, 5000);
    try {
      const portrait=window.innerHeight>window.innerWidth;
      const stream = await navigator.mediaDevices.getUserMedia({audio:false, video:{
        facingMode:this.switching ? {exact:this.lens} : {ideal:this.lens},
        width:{ideal:portrait?1080:1920}, height:{ideal:portrait?1920:1080}, resizeMode:{ideal:'none'}, frameRate:{ideal:24,max:30}}});
      if (epoch !== this.epoch) {stream.getTracks().forEach(t=>t.stop()); return;}
      this.stream = stream;
      const track = stream.getVideoTracks()[0];
      this.actualLens = track.getSettings().facingMode || this.lens;
      if (this.switching && this.actualLens !== this.lens) return this.cameraFailure('未能恢复镜头，请重新打开。');
      this.lens = this.actualLens;
      track.onended = () => {if(epoch===this.epoch)this.cameraFailure('摄像头已中断，请重新打开。');};
      // A temporary hardware interruption keeps the existing send request.
      track.onmute = () => {
        if (epoch !== this.epoch) return;
        const requested = this.sending || this.pendingSend;
        this.pause(this.holdingPreview);
        this.pendingSend = requested;
        this.render();
      };
      this.video.srcObject = stream;
      this.render();
      if (!this.switching) this.watchdog = setTimeout(fail,10000);
      await this.video.play();
      if (epoch !== this.epoch) return;
      this.opening = false; this.render();
      const update=()=>{
        if(epoch!==this.epoch)return;
        this.draw();
        if(this.video.requestVideoFrameCallback)this.loop=this.video.requestVideoFrameCallback(update);
      };
      if (this.switching && this.video.requestVideoFrameCallback)
        this.loop=this.video.requestVideoFrameCallback(update);
      else update();
      if(!this.video.requestVideoFrameCallback)this.loop=setInterval(()=>this.draw(),42);
    } catch(e) {
      if (epoch === this.epoch) return this.cameraFailure('无法打开摄像头：'+e.message);
    }
  }
  resetUploads() {
    this.recorder?.stop();this.recorder=null;
    this.revision++;
    this.upload?.abort(); this.upload = null;
    this.startRecording = true;
  }
  pause(keepPreview=false) {
    this.resetUploads();
    this.holdingPreview = keepPreview;
    if(!keepPreview)this.preview?.close();
    this.pendingSend=false;this.sending = false;
  }
  releaseSensor() {
    ++this.epoch;
    if(this.video.cancelVideoFrameCallback)this.video.cancelVideoFrameCallback(this.loop);
    else clearInterval(this.loop);
    clearTimeout(this.watchdog);
    if (this.stream) for (const track of this.stream.getTracks()) {track.onended = track.onmute = null; track.stop();}
    this.stream = null; this.opening = false; this.shape = null;
    this.video.pause(); this.video.srcObject = null; this.lastFrameTime = null; this.drawing = false; this.drag = null;
    this.ctx.clearRect(0,0,this.canvas.width,this.canvas.height);
  }
  close() {
    this.switching = null;
    this.pause();
    this.releaseSensor();
    this.render();
  }
  render() {
    const ui = this.ui, s = this.session();
    const hasVideo = !!(this.stream || this.opening);
    const busy = this.opening || !!this.switching;
    const lens = this.actualLens === 'user' ? '前置' : '后置';
    ui('camera').disabled = !s?.online || s.minInterval == null;
    ui('cameraLabel').textContent = hasVideo ? '关闭镜头' : '开启镜头';
    ui('camera').setAttribute('aria-pressed',String(hasVideo));
    ui('switchLens').disabled = !this.stream || busy || this.drawing;
    ui('mask').disabled = !this.shape || busy;
    ui('frameTools').hidden = !hasVideo;
    ui('maskTools').hidden = !this.drawing;
    ui('stage').hidden = !this.stream;
    ui('camEmpty').hidden = !!this.stream;
    ui('idleTitle').textContent = busy ? '正在切换画面' : s?.stream ? '语音通话中' :
      s?.call ? '正在接通' : '手机已连接';
    ui('idleDetail').textContent = busy ? '正在等待镜头就绪' : s?.stream ? '摄像头已关闭' :
      ui('app').classList?.contains?.('mobile-calls') ? '选择下方的通话方式' : '在电脑上选择这部手机开始对话';
    ui('cameraBar').hidden = !hasVideo;
    ui('camState').textContent = this.switching?.restoring ? '恢复原镜头中' : this.switching ? '切换镜头中' : this.opening ? '正在打开' :
      lens + (this.drawing ? ' · 编辑遮蔽' : this.sending ? ' · 传送中' : this.pendingSend ? ' · 等待画面' : ' · 仅预览');
    ui('cameraBar').classList?.toggle('live',this.sending);
    ui('quality').textContent = this.shape ? this.canvas.width+' × '+this.canvas.height+'  ·  '+Number(ui('interval').value)+' 秒' : '';
    ui('imageSize').textContent = this.shape ? '当前画面 '+this.canvas.width+' × '+this.canvas.height : '按长边设置，最高为镜头原始分辨率';
    let state;
    if (this.sending) state = '正在观察 · '+lens;
    else if (this.switching) state = '正在切换 iPhone 镜头';
    else if (this.opening) state = '正在打开 iPhone 镜头';
    else if (!this.stream) state = 'iPhone 摄像头已关闭，请在手机上打开';
    else if (this.pendingSend || !this.shape) state = '正在等待 iPhone 的下一帧画面';
    else state = 'iPhone 仅预览 · 请在手机画面上点「确认并传画面」';
    if(!this.holdingPreview && s?.camera&&s.videoState!==state){s.videoState=state;s.reportCamera?.(state,this.sending);}
    ui('mask').setAttribute('aria-pressed',String(Boolean(this.drawing)));
    ui('undo').disabled = !this.masks.length;
    ui('sendFrame').disabled = !s?.camera || !this.shape || !!this.drag || this.drawing;
    ui('confirmFrame').hidden = !s?.camera || !this.shape || this.sending || this.pendingSend || this.drawing || !!this.drag;
    ui('sendFrame').textContent = this.sending || this.pendingSend ? '暂停传画面' : '开始传画面';
    ui('camHint').textContent = this.drawing ? '完成遮蔽后再确认发送' : !s?.camera ? '仅本机预览，尚未请求画面' :
      this.sending ? (this.masks.length ? '正在传送遮蔽后的画面' : '正在传送画面') :
      this.pendingSend ? '收到新画面后继续发送' : '请确认取景和遮蔽范围';
  }
  draw() {
    const v = this.video, c = this.canvas, s = this.session();
    if (!s?.online || !this.stream || v.readyState < 2 || !v.videoWidth || this.stream.getVideoTracks()[0].muted) return;
    const orientation = this.orientation();
    const settings = this.stream.getVideoTracks()[0].getSettings();
    const shape = ['phone.mask', settings.deviceId || this.actualLens, this.actualLens, orientation, v.videoWidth, v.videoHeight].join('.');
    if (this.shape !== shape) {
      const initial=!this.shape;
      clearTimeout(this.watchdog);
      if (!initial || (this.switching && orientation !== this.switching.orientation)) {
        this.needsConfirmation=true;
        this.pause();
      }
      // The OS can interrupt audio while opening a different sensor, after
      // the resume requested by the original tap.
      if(this.switching && s.ctx && s.ctx.state!=='running')s.ctx.resume().catch(()=>{});
      if(this.switching?.restoring) this.notice('未能切换，已恢复原镜头。');
      this.switching=null;
      this.drag = null; this.shape = shape; c.style.setProperty('--ratio',String(v.videoWidth/v.videoHeight));
      this.restoreMasks(); this.render();
    }
    const scale = Math.min(1, Number(this.ui('resolution').value)/Math.max(v.videoWidth,v.videoHeight));
    const w = Math.max(1, Math.round(v.videoWidth*scale)), h = Math.max(1, Math.round(v.videoHeight*scale));
    if (c.width !== w || c.height !== h) {c.width = w; c.height = h;this.render();}
    const fresh = this.lastFrameTime !== v.currentTime;
    this.lastFrameTime = v.currentTime;
    const captured = Date.now()/1000;
    this.ctx.drawImage(v,0,0,w,h);
    this.ctx.fillStyle = '#000';
    for (const r of this.masks) paintMask(this.ctx,r,w,h);
    if (this.drag) paintMask(this.ctx,maskRect(this.drag.start,this.drag.end),w,h);
    if (fresh && this.pendingSend && s.camera) {
      this.pendingSend = false;
      this.sendingSince = captured;
      this.sending = true;
      this.nextAt = 0;
      if(!s.call && !this.holdingPreview)this.preview?.publish(c, s.camera);
      this.holdingPreview=false;
      this.startRecording=true;
      this.render();
    }
    if(fresh && this.sending && this.startRecording){
      this.startRecording=false;
      if(s.videoReview && c.captureStream && typeof RecentVideoRecorder!=='undefined'){
        // Only the surface already painted with the user's masks may leave the phone.
        const camera=s.camera,stream=s.stream,lens=this.actualLens==='user'?'user':'environment';
        try {
          this.recorder=RecentVideoRecorder.open(c.captureStream(24),(blob,start,end,run,signal)=>{
            if(s.congested())return;
            return fetch('/api/device/frame',{method:'POST',body:blob,signal,headers:{
              'Content-Type':blob.type,'X-Device-Stream':stream,'X-Device-Camera':camera,'X-Device-Lens':lens,
              'X-Video-Run':run,'X-Captured-At':String(start),'X-Video-End':String(end),'X-Clock-Offset':String(s.offset)}});
          },{ownTracks:true});
        }catch{}
      }
    }
    if (fresh && this.sending && !this.upload && !s.congested() && performance.now() >= this.nextAt)
      this.send(captured,s);
  }
  async send(captured,s) {
    const revision = this.revision, controller = new AbortController();
    this.upload = controller;
    const start = performance.now();
    const timeout = setTimeout(()=>controller.abort(),5000);
    try {
      const blob = await new Promise(resolve => this.canvas.toBlob(resolve,'image/jpeg',.78));
      if (!blob || revision !== this.revision || s.congested()) return;
      const response = await fetch('/api/device/frame',{method:'POST',body:blob,signal:controller.signal,
        headers:{'Content-Type':'image/jpeg','X-Device-Stream':s.stream,'X-Device-Camera':s.camera,
          'X-Device-Lens':this.actualLens === 'user' ? 'user' : 'environment',
          ...(this.recorder?.active?{'X-Video-Run':this.recorder.run}:{}),
          'X-Captured-At':String(captured),'X-Clock-Offset':String(s.offset),
          'X-Clock-Uncertainty':String(s.uncertainty)}});
      if (response.status === 429 || response.status === 408) return;
      if (!response.ok) throw new Error(await response.text() || String(response.status));
      if (revision === this.revision) this.failures = 0;
    } catch(e) {
      if (revision === this.revision && !controller.signal.aborted) {
        if (e instanceof TypeError && (this.failures = (this.failures || 0)+1) <= 2) return;
        this.needsConfirmation=true;
        this.pause(); this.render(); this.notice('画面已暂停：'+e.message);
      }
    } finally {
      clearTimeout(timeout);
      if (this.upload === controller) {
        this.upload = null;
        const interval = Math.max(s.minInterval, Number(this.ui('interval').value))*1000;
        const elapsed = performance.now() - start;
        this.nextAt = start + Math.max(interval, elapsed*2);
      }
    }
  }
}
