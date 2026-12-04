'use strict';

const PHONE_FACE_STATES = {
  wait:'等待', idle:'平静', listen:'聆听', think:'思考', speak:'说话', happy:'微笑',
  curious:'疑惑', concerned:'关切', surprised:'惊讶', sleep:'休息'
};
const PHONE_FACE_GESTURES = {blink:420, wink:680, nod:880, shake:880};
const PHONE_FACE_GESTURE_LABELS = {blink:'眨眼', wink:'单眨', nod:'点头', shake:'摇头'};

function drawPhoneFace(canvas, mood, gesture, elapsed, motion) {
  const ratio = Math.min(2, window.devicePixelRatio || 1);
  const width = Math.round(canvas.clientWidth * ratio);
  const height = Math.round(canvas.clientHeight * ratio);
  if (!width || !height) return;
  if (canvas.width !== width || canvas.height !== height) {
    canvas.width = width;
    canvas.height = height;
  }
  const ctx = canvas.getContext('2d');
  const unit = Math.max(1, Math.floor(Math.min(width / 45, height / 23)));
  const x = Math.round((width - 42 * unit) / 2);
  const y = Math.round((height - 21 * unit) / 2);
  const seconds = elapsed / 1000;
  const wave = motion ? Math.sin(seconds * 7) : 0;
  const waiting = motion && mood === 'wait';
  const waitPhase = seconds % 12;
  const glance = waiting && waitPhase >= 4.2 && waitPhase < 5.5 ? -1 :
    waiting && waitPhase >= 7.5 && waitPhase < 8.9 ? 1 : 0;
  const offsetX = gesture === 'shake' ? motion ? Math.round(Math.sin(seconds * 30) * 2) : 1 : 0;
  const offsetY = gesture === 'nod' ? motion ? Math.round(Math.sin(seconds * 5) * 2) : 1 : 0;
  const glow = {happy:'#a3ffce', sleep:'#6caaad', curious:'#a2bdff', concerned:'#ffcd92',
    surprised:'#dbf7ff', think:'#a0c4ff', listen:'#adffed'}[mood] || '#89ffe6';
  const cell = (column, row, w, h, color) => {
    ctx.fillStyle = color;
    ctx.fillRect(x + column * unit, y + row * unit, w * unit, h * unit);
  };
  const pixel = (column, row, w = 1, h = 1, color = glow) =>
    cell(column + offsetX, row + offsetY, w, h, color);
  ctx.fillStyle = '#000';
  ctx.fillRect(0, 0, width, height);
  const slowBlink = waiting && ((waitPhase > 2.8 && waitPhase < 3.03) ||
    (waitPhase > 10 && waitPhase < 10.18));
  const blink = gesture === 'blink' || slowBlink ||
    (motion && mood !== 'wait' && seconds % 5.7 > 5.55);
  for (const [index, eye] of [8, 27].entries()) {
    const wink = gesture === 'wink' && index === 1;
    const think = mood === 'think' && index === 1;
    if (mood === 'sleep' || blink || wink) {
      pixel(eye, 9, 7, 1);
      pixel(eye + 2, 10, 3, 1);
    } else if (mood === 'happy') {
      pixel(eye, 9, 2, 1);
      pixel(eye + 2, 8, 3, 1);
      pixel(eye + 5, 9, 2, 1);
    } else {
      const top = think ? 9 : mood === 'surprised' ? 7 : mood === 'curious' && index === 1 ? 8 : 8;
      const h = think ? 2 : mood === 'surprised' ? 4 : 3;
      pixel(eye + 1, top, 5, h);
      const pupil = mood === 'curious' || mood === 'think' ? 4 : 3 + glance;
      pixel(eye + pupil, top + 1, 2, Math.min(2, h - 1), '#164a4d');
      pixel(eye + pupil, top + 1, 1, 1, '#f0fff6');
      if (mood === 'concerned') pixel(eye + (index ? 0 : 4), top - 2, 3, 1);
    }
  }
  for (const cheek of [5, 35]) {
    pixel(cheek, 13, 2, 1, mood === 'happy' ? '#62bda5' : '#284d4e');
  }
  if (mood === 'speak' || mood === 'surprised') {
    const open = mood === 'surprised' ? 4 : Math.round(2.5 + wave * 1.5);
    pixel(19, 14, 4, 1);
    pixel(18, 15, 6, open);
    pixel(19, 15 + open, 4, 1);
    pixel(19, 15, 4, open, '#194341');
  } else if (mood === 'happy' || mood === 'listen') {
    pixel(17, 14, 1, 2);
    pixel(24, 14, 1, 2);
    pixel(18, 16, 6, 1);
  } else if (mood === 'think') {
    for (let i = 0; i < 3; i++) pixel(18 + i * 2, 16, 1, 1,
      Math.floor(seconds * 2) % 3 === i || !motion ? glow : '#427271');
  } else {
    pixel(mood === 'curious' ? 21 : 19, 16, mood === 'sleep' ? 4 : 5, 1);
  }
}

class PhoneFace {
  constructor(ui, {paired, goToPair}) {
    this.ui = ui;
    this.paired = paired;
    this.goToPair = goToPair;
    this.view = '';
    this.selected = 'wait';
    this.motion = !window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    for (const [id, label] of Object.entries(PHONE_FACE_STATES)) {
      const button = document.createElement('button');
      button.textContent = label;
      button.dataset.mood = id;
      button.setAttribute('aria-pressed', String(id === this.selected));
      button.onclick = () => {
        this.selected = id;
        for (const preset of ui('facePresets').querySelectorAll('[data-mood]')) {
          preset.setAttribute('aria-pressed', String(preset === button));
        }
        this.setExpression(id);
      };
      ui('facePresets').appendChild(button);
    }
    for (const [id, label] of Object.entries(PHONE_FACE_GESTURE_LABELS)) {
      const button = document.createElement('button');
      button.textContent = label;
      button.onclick = () => this.setExpression(id);
      ui('facePresets').appendChild(button);
    }
    ui('faceOptions').onclick = () => this.show('settings');
    ui('faceBack').onclick = () => this.show('');
    ui('faceEnter').onclick = () => this.enter();
    ui('faceExit').onclick = () => this.show('settings');
    ui('faceRemote').onchange = () => {
      if (ui('faceRemote').checked && !paired()) {
        this.show('');
        goToPair();
      }
      this.status();
    };
    ui('faceDisplay').addEventListener('pointerup', event => {
      if (!event.isPrimary || event.button !== 0 || event.target === ui('faceExit')) return;
      const now = performance.now();
      const previous = this.lastTap;
      if (previous && now - previous.time <= 440 &&
          Math.hypot(event.clientX - previous.x, event.clientY - previous.y) <= 48) {
        this.show('settings');
      } else {
        this.lastTap = {time:now, x:event.clientX, y:event.clientY};
      }
    });
    document.addEventListener('keydown', event => {
      if (event.key === 'Escape' && this.view) this.show(this.view === 'display' ? 'settings' : '');
    });
    document.addEventListener('visibilitychange', () => {
      if (document.hidden) {
        this.stopLink();
        this.releaseWake();
      } else if (this.view === 'display') {
        this.link();
        this.keepAwake();
      }
    });
    window.addEventListener('pagehide', () => { this.stopLink(); this.releaseWake(); });
  }

  status(message) {
    this.ui('faceConnection').textContent = message ||
      (this.ui('faceRemote').checked
        ? this.paired() ? '进入全屏后连接匠石' : '先输入主机的配对码'
        : '本机表情可离线使用');
  }

  enter() {
    this.show('display');
    const display = this.ui('faceDisplay');
    if (document.fullscreenEnabled && display.requestFullscreen) {
      display.requestFullscreen().then(() => {
        if (this.view !== 'display' && document.fullscreenElement === display) {
          document.exitFullscreen().catch(() => {});
        }
      }).catch(() => {});
    }
  }

  show(view) {
    const ui = this.ui;
    this.view = view;
    ui('app').inert = !!view;
    ui('faceSettings').hidden = view !== 'settings';
    ui('faceDisplay').hidden = view !== 'display';
    this.lastTap = null;
    cancelAnimationFrame(this.frame);
    this.frame = null;
    this.setExpression(this.selected);
    if (view) {
      const canvas = ui(view === 'display' ? 'faceCanvas' : 'facePreview');
      let last = -Infinity;
      const update = now => {
        if (now - last >= 45) {
          if (now >= this.until) this.setExpression(this.resting);
          drawPhoneFace(canvas, this.mood, this.gesture, Math.max(0, now - this.started), this.motion);
          last = now;
        }
        this.frame = requestAnimationFrame(update);
      };
      this.frame = requestAnimationFrame(update);
      if (view === 'settings') ui('faceEnter').focus({preventScroll:true});
    } else {
      ui('faceOptions').focus({preventScroll:true});
    }
    if (view === 'display') {
      this.link();
      this.keepAwake();
    } else {
      if (document.fullscreenElement === ui('faceDisplay')) document.exitFullscreen().catch(() => {});
      this.stopLink();
      this.releaseWake();
      this.status();
    }
  }

  setExpression(expression, duration) {
    this.started = performance.now();
    this.gesture = Object.hasOwn(PHONE_FACE_GESTURES, expression) ? expression : '';
    this.mood = this.gesture ? this.mood || this.selected : expression;
    if (!this.gesture && !duration) this.resting = expression;
    this.until = this.started + (duration || PHONE_FACE_GESTURES[this.gesture] || Infinity);
  }

  apply(message) {
    const {expression, duration_ms:duration} = message;
    if (this.view !== 'display' || message.type !== 'expression' ||
        !(Object.hasOwn(PHONE_FACE_STATES, expression) || Object.hasOwn(PHONE_FACE_GESTURES, expression)) ||
        (duration !== undefined && (!Number.isInteger(duration) || duration < 100 || duration > 120000))) return;
    this.setExpression(expression, duration);
  }

  link() {
    if (this.view !== 'display' || document.hidden || this.socket || !this.ui('faceRemote').checked || !this.paired()) return;
    const socket = this.socket = new WebSocket('wss://' + location.host + '/expression-link');
    socket.onmessage = event => {
      if (this.socket !== socket) return;
      try { this.apply(JSON.parse(event.data)); } catch {}
    };
    socket.onclose = () => {
      if (this.socket !== socket) return;
      this.socket = null;
      this.reconnect = setTimeout(() => this.link(), 3000);
    };
  }

  stopLink() {
    clearTimeout(this.reconnect);
    const socket = this.socket;
    this.socket = null;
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
