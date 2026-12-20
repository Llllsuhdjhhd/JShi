'use strict';

class PhoneFace {
  constructor(ui, {paired, recheckPairing, goToPair, camera, activity, gazeSupported, mediaWarning}) {
    this.ui = ui;
    this.paired = paired;
    this.recheckPairing = recheckPairing;
    this.camera = camera;
    this.gazeSupported = gazeSupported;
    this.activity = activity;
    this.mediaWarning = mediaWarning;
    this.view = '';
    this.selected = 'wait';
    this.motion = !window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    this.model = 'body';
    this.remote = true;
    try {
      if (localStorage.getItem('phone.model') === 'face') this.model = 'face';
      if (localStorage.getItem('phone.orientation') === 'auto') ui('faceOrientation').value = 'auto';
      this.remote = localStorage.getItem('phone.remote') !== 'false';
      ui('faceGaze').checked = localStorage.getItem('phone.gaze') !== 'false';
    } catch {}
    for (const button of document.querySelectorAll('[data-model]')) {
      button.onclick = () => {
        this.model = button.dataset.model;
        this.save('model',this.model);
        this.mark('[data-model]', 'model', this.model);
        if (this.view === 'display') this.tools(false);
      };
    }
    this.mark('[data-model]', 'model', this.model);
    for (const button of document.querySelectorAll('[data-group]')) {
      button.onclick = () => this.presets(button.dataset.group);
    }
    this.presets('state');
    ui('faceOrientation').onchange = () => this.save('orientation',ui('faceOrientation').value);
    ui('faceOptions').onclick = () => this.enter();
    ui('faceBack').onclick = ui('faceDebug').onclick = ui('faceConfirm').onclick = () => this.show('');
    ui('faceEnter').onclick = () => this.enter();
    ui('faceExit').onclick = () => this.show('settings');
    ui('faceRemote').onchange = () => {
      this.setRemote(ui('faceRemote').checked);
      if (this.remote && !paired()) {
        this.show('');
        goToPair();
      }
      this.status();
    };
    ui('faceGaze').onchange = () => this.save('gaze', ui('faceGaze').checked);
    ui('faceCanvas').addEventListener('pointerup', event => {
      if (!event.isPrimary || event.button !== 0) return;
      const now = performance.now(), previous = this.lastTap;
      if (previous && now - previous.time <= 440 &&
          Math.hypot(event.clientX - previous.x, event.clientY - previous.y) <= 48) {
        this.show('settings');
      } else {
        this.lastTap = {time:now, x:event.clientX, y:event.clientY};
        this.tools(!ui('faceTools').classList.contains('visible'));
      }
    });
    document.addEventListener('keydown', event => {
      if (event.key === 'Escape' && this.view) this.show(this.view === 'display' ? 'settings' : '');
    });
    document.addEventListener('fullscreenchange', () => {
      if (this.full && !document.fullscreenElement && this.view === 'display') this.show('settings');
      this.full = document.fullscreenElement === ui('faceDisplay');
    });
    const suspend = () => {
      this.stopLink();
      this.releaseWake();
      this.tools(false);
    };
    document.addEventListener('visibilitychange', () => {
      if (document.hidden) suspend();
      else if (this.view === 'display') {
        this.link();
        this.keepAwake();
      }
    });
    window.addEventListener('pagehide', suspend);
  }

  save(key, value) {
    try { localStorage.setItem('phone.'+key, String(value)); } catch {}
  }

  setRemote(enabled) {
    this.remote = enabled;
    this.save('remote',enabled);
  }

  mark(selector, key, id) {
    for (const button of document.querySelectorAll(selector)) {
      button.setAttribute('aria-pressed', String(button.dataset[key] === id));
    }
  }

  presets(group) {
    this.mark('[data-group]', 'group', group);
    const container = this.ui('facePresets');
    container.replaceChildren();
    const gestures = group === 'gesture';
    const options = gestures ? Object.entries(PHONE_FACE_GESTURES) :
      Object.entries(PHONE_FACE_STATES).filter(([id]) => (group === 'state') ===
        ['wait','idle','listen','think','speak','sleep'].includes(id));
    for (const [id, value] of options) {
      const button = document.createElement('button');
      button.textContent = gestures ? value[0] : value;
      if (!gestures) button.dataset.mood = id;
      button.onclick = () => {
        if (!gestures) {
          this.selected = id;
          this.mark('[data-mood]', 'mood', id);
        }
        this.actor.play(id, performance.now());
      };
      container.appendChild(button);
    }
    this.mark('[data-mood]', 'mood', this.selected);
  }

  status() {
    const ui = this.ui;
    const linked = this.remote && this.paired();
    ui('faceRemote').checked = linked;
    ui('faceGaze').disabled = !linked || !this.gazeSupported();
    ui('faceGazeHint').textContent = !linked ? '开启动作联动后可用。' : !this.gazeSupported() ?
      '主机未开启人脸或人体检测。' : '前置镜头传送中，跟随画面中单个人的位置。';
    ui('faceConnection').textContent = linked ? '全屏时自动联动，预览仅在本机显示。' :
      this.paired() ? '使用本机选定的表情。' : '可离线显示，打开联动需先配对。';
    if (this.view === 'display') this.link();
  }

  tools(visible) {
    clearTimeout(this.hideControls);
    const bar = this.ui('faceTools');
    bar.classList.toggle('visible',visible);
    if (visible) this.hideControls = setTimeout(() => this.tools(false),3200);
    else if (bar.contains(document.activeElement) && !document.activeElement.matches(':focus-visible')) {
      document.activeElement.blur();
    }
  }

  enter() {
    this.show('display');
    const display = this.ui('faceDisplay');
    if (document.fullscreenEnabled && display.requestFullscreen) {
      display.requestFullscreen().then(() => {
        if (this.view !== 'display' && document.fullscreenElement === display) {
          document.exitFullscreen().catch(() => {});
        }
      }).catch(() => {}); // The fixed surface also fills browsers without native fullscreen.
    }
  }

  updateMediaNotice() {
    const warning = this.mediaWarning();
    if (warning !== null) this.hadDevice = true;
    const text = !this.ui('confirmFrame').hidden ? '画面已暂停，返回调试确认取景' :
      warning ?? (this.hadDevice ? '设备已断开，返回调试重连' : '');
    if (text === this.lastNotice) return;
    this.lastNotice = text;
    const button = this.ui('faceConfirm');
    if (text) button.textContent = text;
    button.hidden = !text;
  }

  show(view) {
    const ui = this.ui;
    this.view = view;
    ui('app').inert = !!view;
    ui('faceSettings').hidden = view !== 'settings';
    ui('faceDisplay').hidden = view !== 'display';
    ui('faceSurface').classList.toggle('landscape', ui('faceOrientation').value === 'landscape');
    this.lastTap = null;
    cancelAnimationFrame(this.frame);
    this.tools(view === 'display');
    if (view === 'display') {
      this.updateMediaNotice();
      this.keepAwake();
    } else {
      if (document.fullscreenElement === ui('faceDisplay')) document.exitFullscreen().catch(() => {});
      this.stopLink();
      this.releaseWake();
      ui(view ? 'faceEnter' : 'faceOptions').focus({preventScroll:true});
    }
    this.status();
    if (!view) {
      this.hadDevice = false;
      return;
    }
    const canvas = ui(view === 'display' ? 'faceCanvas' : 'facePreview');
    this.actor = new RobotPerformance(this.linked() ? 'wait' : this.selected, this.motion);
    let last = -Infinity;
    const update = now => {
      if (now-last >= (this.motion ? 31 : 100)) {
        const live = this.linked();
        const gaze = live ? this.direction() : null;
        const pose = this.actor.sample(now, live ? this.activity() : {}, gaze);
        drawPhoneRobot(canvas, this.model, pose);
        if (view === 'display') this.updateMediaNotice();
        last = now;
      }
      this.frame = requestAnimationFrame(update);
    };
    this.frame = requestAnimationFrame(update);
  }

  linked() {
    return this.view === 'display' && this.ui('faceRemote').checked && this.paired();
  }

  direction() {
    const camera = this.camera, gaze = this.gaze;
    if (!gaze?.point || !camera.sending || camera.actualLens !== 'user' ||
        gaze.at < camera.sendingSince || Date.now()/1000 - gaze.at > 2.4) return null;
    // The sent canvas is unmirrored. Match the viewer once, then undo CSS rotation.
    const x = 1-2*gaze.point[0], y = 2*gaze.point[1]-1;
    const rotated = this.ui('faceOrientation').value === 'landscape' &&
      window.matchMedia('(orientation: portrait)').matches;
    return rotated ? {x:y,y:-x} : {x,y};
  }

  apply(message) {
    if (!this.linked()) return;
    if (message.type === 'gaze') {
      const {at, point} = message, now = Date.now()/1000;
      if (!this.gazeSupported() || !this.ui('faceGaze').checked || !this.camera.sending || this.camera.actualLens !== 'user' ||
          !Number.isFinite(at) || at < this.camera.sendingSince || at <= this.gaze?.at || now-at > 1.2 || at > now+.25 ||
          !(point === null || (Array.isArray(point) && point.length === 2 &&
            point.every(n => Number.isFinite(n) && n >= 0 && n <= 1)))) return;
      this.gaze = {at, point};
      return;
    }
    const {expression, duration_ms:duration} = message;
    if (message.type !== 'expression' || typeof expression !== 'string' ||
        (duration !== undefined && (!Number.isInteger(duration) || duration < 100 || duration > 120000))) return;
    this.actor.play(expression, performance.now(), duration);
  }

  link() {
    if (!this.linked() || document.hidden || this.socket) return;
    const path = '/expression-link' + (this.ui('faceGaze').checked && this.gazeSupported() ? '?gaze=1' : '');
    const socket = this.socket = new WebSocket('wss://' + location.host + path);
    socket.onopen = () => {
      if (this.socket === socket) this.ui('faceLink').textContent = '';
    };
    socket.onmessage = event => {
      if (this.socket !== socket) return;
      try { this.apply(JSON.parse(event.data)); } catch {}
    };
    socket.onclose = async () => {
      if (this.socket !== socket) return;
      this.socket = this.gaze = null;
      this.ui('faceLink').textContent = '动作连接中断，正在重连…';
      await this.recheckPairing?.();
      if (this.linked() && !document.hidden && !this.socket) {
        this.reconnect = setTimeout(() => this.link(), 3000);
      }
    };
  }

  stopLink() {
    clearTimeout(this.reconnect);
    const socket = this.socket;
    this.socket = this.gaze = null;
    this.ui('faceLink').textContent = '';
    socket?.close();
  }

  async keepAwake() {
    if (this.wake || this.wakePending || !navigator.wakeLock || document.hidden) return;
    this.wakePending = true;
    try {
      const lock = await navigator.wakeLock.request('screen');
      if (this.view === 'display' && !document.hidden) {
        this.wake = lock;
        lock.addEventListener('release', () => { if (this.wake === lock) this.wake = null; });
      } else {
        await lock.release();
      }
    } catch {}
    finally { this.wakePending = false; }
  }

  releaseWake() {
    const lock = this.wake;
    this.wake = null;
    lock?.release().catch(() => {});
  }
}
