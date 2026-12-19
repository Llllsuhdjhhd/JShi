'use strict';

// Both views share one pose. A gesture can overlap an expression and real playback.
const PHONE_FACE_STATES = {
  wait:'等待', idle:'平静', listen:'聆听', think:'思考', speak:'说话', sleep:'休息',
  happy:'微笑', curious:'疑惑', concerned:'关切', surprised:'惊讶',
  excited:'雀跃', shy:'害羞', proud:'得意', sad:'难过',
  skeptical:'狐疑', focused:'专注', sleepy:'犯困', amused:'大笑'
};
const PHONE_FACE_GESTURES = {
  blink:['眨眼',320], wink:['单眨',680], nod:['点头',880], shake:['摇头',880],
  tilt:['歪头',1250], wave:['招手',1750], bow:['鞠躬',1400], bounce:['蹦跳',1100]
};

const PHONE_POSES = {
  wait:      {smile:.59, blush:.63},
  idle:      {eyes:.88, smile:.23},
  listen:    {eyes:1.13, tilt:-.055, smile:.54, lift:3, light:1},
  think:     {left:.69, right:.88, tilt:.09, smile:0, x:.43, y:-.53, dots:1},
  speak:     {smile:.4, light:1},
  sleep:     {eyes:0, tilt:.08, smile:.26, lift:-5, dim:.65},
  happy:     {eyes:0, arch:1, smile:1, blush:.95, lift:3},
  curious:   {left:.8, right:1.16, tilt:.17, brow:1, smile:.12, open:.24, x:.16},
  concerned: {eyes:.86, brow:-1, smile:-.5, tilt:-.08, lift:-2},
  surprised: {eyes:1.24, open:.93, smile:0, lift:5, light:1},
  excited:   {eyes:1.08, open:.73, smile:1, blush:1, lift:5, arms:.86, star:1},
  shy:       {eyes:.75, tilt:-.12, smile:.78, blush:1, x:.41, y:.48, lift:-3},
  proud:     {eyes:.61, smile:.8, tilt:.06, lift:5, x:-.25, y:-.45, arms:.28},
  sad:       {eyes:.64, smile:-.8, brow:-1, y:.58, lift:-6},
  skeptical: {left:.47, right:.93, brow:.93, tilt:-.12, x:-.52, smile:-.08},
  focused:   {eyes:.75, brow:.54, smile:0, light:1, lift:1},
  sleepy:    {eyes:.32, smile:.09, open:.28, dim:.34, tilt:.13, lift:-4},
  amused:    {eyes:0, arch:1, smile:1, open:1, blush:1, arms:.55, lift:3}
};

class RobotPerformance {
  constructor(rest='wait', motion=true) {
    this.motion = motion;
    this.rest = rest;
    this.pose = {};
  }

  play(name, now, duration) {
    if (Object.hasOwn(PHONE_FACE_GESTURES, name)) {
      this.gesture = {name, start:now, duration:duration ?? PHONE_FACE_GESTURES[name][1]};
    } else if (Object.hasOwn(PHONE_FACE_STATES, name)) {
      if (duration) this.expression = {name, end:now + duration};
      else {
        this.rest = name;
        this.expression = null;
      }
    }
  }

  sample(now, activity={}, gaze=null) {
    const motion = this.motion;
    const dt = Math.max(0, now - (this.last ?? now));
    this.last = now;
    this.start ??= now;
    const t = motion ? (now-this.start) / 1000 : 0;
    const auto = activity.speaking ? 'speak' : activity.listening ? 'listen' : activity.thinking ? 'think' : '';
    const mood = now < this.expression?.end ? this.expression.name : auto || this.rest;
    const state = PHONE_POSES[mood];
    const target = {smile:0, blush:0, tilt:0, lift:0, light:0, dots:0, dim:0, open:0, arch:0,
      brow:0, arms:0, star:0, x:0, y:0, ...state,
      left:state.left ?? state.eyes ?? 1, right:state.right ?? state.eyes ?? 1};
    if (gaze && mood !== 'sleep') {
      target.x = gaze.x;
      target.y = gaze.y;
      target.tilt += .055 * gaze.x;
    } else if (mood === 'wait') {
      const phase = t % 15;
      target.x = phase > 5 && phase < 6.25 ? .45 : phase > 10.8 && phase < 11.6 ? -.34 : 0;
      target.y = phase > 5 && phase < 6.25 ? -.6 : 0;
      target.tilt = -.1*target.x;
    }
    if (activity.speaking || mood === 'speak') {
      // Indices follow the existing HeadAudio visemes (aa, E, I, O, U, PP ...).
      const shape = activity.speaking ? activity.shape : null;
      target.open = shape === -1 ? 0 :
        [1,.49,.3,.9,.55,0,.16,.29,.35,.15,.44,.23,.36,.26][shape] ?? .52 + .34*Math.sin(t*17);
      target.dots = 0;
      target.light = 1;
    }
    const pose = this.pose;
    for (const [key,value] of Object.entries(target)) {
      const speed = key === 'open' ? 48 : key === 'x' || key === 'y' ? 105 : 160;
      pose[key] = !motion || pose[key] == null ? value : value + (pose[key]-value)*Math.exp(-dt/speed);
    }
    const p = {...pose, t, mood, bob:Math.sin(t*1.8), wave:0, bow:0, turn:0, jump:0};
    const gesture = this.gesture;
    const phase = gesture ? (now-gesture.start) / gesture.duration : 1;
    const name = phase >= 0 && phase < 1 ? gesture.name : '';
    const amount = motion ? Math.sin(phase*Math.PI)**2 : 1;
    const pulse = motion ? Math.sin(phase*4*Math.PI)*Math.sin(phase*Math.PI) : 0;
    if (name === 'nod') p.bow = motion ? Math.sin(phase*2*Math.PI)**2 * .58 : .4;
    if (name === 'shake') p.turn = motion ? pulse : -.48;
    if (name === 'tilt') p.tilt += amount*.25;
    if (name === 'bow') p.bow = amount;
    if (name === 'wave') {
      p.wave = motion ? Math.min(1,amount*3) * (1 + .12*Math.sin(phase*6*Math.PI)) : 1;
      p.tilt -= amount*.12;
      p.smile += amount*.28;
    }
    if (name === 'bounce') p.jump = motion ? Math.sin(phase*2*Math.PI)**2 : .65;
    const blinkTime = t % 13.8;
    const blink = motion ? Math.max(0,1-Math.min(...[2.8,7.1,7.45,12.6].map(at=>Math.abs(at-blinkTime)))/.13) : 0;
    const close = name === 'blink' ? Math.min(1,amount*1.6) : blink;
    p.left *= 1-close;
    p.right *= 1-(name === 'wink' ? Math.min(1,amount*2) : close);
    return p;
  }
}

// Cache the combed fibres of each part. A fixed seed keeps the coat still
// while the head turns, even when the canvas changes size.
const phoneCoats = new Map();
function phoneCoat(part, rx, ry) {
  if (phoneCoats.has(part)) return phoneCoats.get(part);
  const surface = document.createElement('canvas');
  const scale = part === 'head' ? 5 : 3;
  const w = rx+23, h = ry+20;
  surface.width = 2*w*scale;
  surface.height = 2*h*scale;
  const c = surface.getContext('2d');
  c.scale(scale,scale);
  c.translate(w,h);
  let seed = 3287;
  const rand = () => (seed = Math.imul(seed,1664525) + 1013904223 >>> 0)/4294967296;
  const head = part === 'head';
  const shape = y => head ? 1 + y*.19 + Math.sin(y*9)*.019 : 1;
  const base = c.createRadialGradient(-rx*.21,-ry*.2,0,0,0,rx);
  const colors = head ? ['#fff8d4','#e9ffce','#83efc1','#22ad9e','#09567c'] :
    ['#7cecc2','#46cbaa','#198c88','#0f646f','#133656'];
  colors.forEach((color,i)=>base.addColorStop(i/4,color));
  c.beginPath();
  for (let a=0;a<=6.29;a+=.025) {
    const y = Math.sin(a), x = Math.cos(a);
    c.lineTo(rx*x*shape(y),ry*y);
  }
  c.fillStyle = base; c.fill();
  // Layer shadow, reflected sky light, tufts, then individual guard hairs.
  const count = head ? 41000 : Math.floor(rx*ry*2.6);
  c.lineCap = 'round';
  for (let i=0;i<count;i++) {
    const a = rand()*6.2832;
    const r = i<count*.9 ? Math.sqrt(rand()) : .965+rand()*.038;
    const u = Math.cos(a)*r, v = Math.sin(a)*r;
    const x = u*rx*shape(v), y = v*ry;
    const curl = Math.sin(31*v+6*u) * .14;
    const dx = u + .13*Math.sin(11*v + 5*u) + .24*(rand()-.5);
    const dy = v*.77 + .29 + curl + .18*Math.cos(13*u-4*v) + .28*(rand()-.5);
    const length = (1.6+6*rand())*(head ? 1.22 : .62);
    const edge = r > .96;
    const light = edge ? (v<-.15 ? '#fffdb9' : u<0 ? '#50ece2' : '#95f7c4') : '#ffffdc';
    const bright = rand() < (v<0 ? .64 : .44);
    c.strokeStyle = bright ? light : '#003b5b';
    c.globalAlpha = (edge ? .21 : bright ? .09 : .04)*(.25+rand());
    c.lineWidth = rand()*.65+.14;
    c.beginPath(); c.moveTo(x,y);
    c.quadraticCurveTo(x+dx*length*.65,y+(dy*.4+curl)*length,x+dx*length,y+dy*length);
    c.stroke();
  }
  phoneCoats.set(part,surface);
  return surface;
}

function drawPhoneRobot(canvas, model, p) {
  const ratio = Math.min(2, window.devicePixelRatio || 1, 1600 / Math.max(canvas.clientWidth,canvas.clientHeight));
  const w = Math.round(canvas.clientWidth*ratio), h = Math.round(canvas.clientHeight*ratio);
  if (!w || !h) return;
  if (canvas.width !== w || canvas.height !== h) { canvas.width = w; canvas.height = h; }
  const c = canvas.getContext('2d', {alpha:false});
  const full = model === 'body';
  const gradient = (g,colors) => {
    colors.forEach((color,i)=>g.addColorStop(i/(colors.length-1),color));
    return g;
  };
  const linear = (x,y,u,v,...colors) => gradient(c.createLinearGradient(x,y,u,v),colors);
  const radial = (x,y,r,...colors) => gradient(c.createRadialGradient(x,y,0,x,y,r),colors);
  function paint(fill, stroke, line=1) {
    if (fill) { c.fillStyle = fill; c.fill(); }
    if (stroke) { c.strokeStyle = stroke; c.lineWidth = line; c.stroke(); }
  }
  function oval(x,y,rx,ry,...style) {
    c.beginPath(); c.ellipse(x,y,rx,ry,0,0,Math.PI*2); paint(...style);
  }
  function path(d,fill,stroke,line=1) {
    const shape = new Path2D(d);
    if (fill) { c.fillStyle = fill; c.fill(shape); }
    if (stroke) { c.strokeStyle = stroke; c.lineWidth = line; c.stroke(shape); }
  }
  function glow(x,y,rx,ry,color) {
    c.save(); c.translate(x,y); c.scale(rx,ry);
    oval(0,0,1,1,radial(0,0,1,color,color.slice(0,7)+'00'));
    c.restore();
  }
  const ink = '#190f27';
  function coat(name,rx,ry) {
    c.drawImage(phoneCoat(name,rx,ry),-rx-23,-ry-20,rx*2+46,ry*2+40);
  }
  function spark(x,y,size,angle=0) {
    c.save(); c.translate(x,y); c.rotate(angle); c.scale(size,size);
    glow(0,0,3,3,'#ffb43c68');
    path('M0 -1.36 Q.23 -.26 1.07 0 Q.23 .22 0 1.36 Q-.24 .22 -1.07 0 Q-.24 -.22 0 -1.36',
      linear(0,-1,0,1,'#fffadb','#fff594','#ffb245'));
    path('M0 -1.36L0 0 1.07 0Q.23 -.26 0 -1.36M0 1.36L0 0 -1.07 0Q-.24 .22 0 1.36','#fffef6');
    c.restore();
  }

  function eye(side) {
    const open = side < 0 ? p.left : p.right;
    const x = side*46+p.x*6, y = 12+p.y*4;
    c.save(); c.translate(x,y); c.rotate(side*(p.brow*.25-.045));
    glow(0,1,21,22,'#07474646');
    if (Math.abs(p.brow)>.01) {
      c.save(); c.globalAlpha = Math.abs(p.brow);
      c.translate(0,-19*open-8-(side > 0 && p.brow>0 ? 6 : 0));
      path('M-9 0Q-1 -4 9 0',null,'#195157',3.1);
      c.restore();
    }
    const lid = Math.max(0,1-open*3.8);
    c.save();
    c.scale(1,Math.max(.04,open));
    c.globalAlpha *= 1-lid;
    oval(0,0,12.9,17,linear(0,-17,1,17,'#244a42','#0c4e4e','#ddffe0'));
    oval(0,0,12,16,linear(0,-16,2,16,'#161229','#0a0b1d','#0c0c20','#5a3926'));
    oval(0,1,10.8,14,radial(-1,-4,19,'#110c1e','#120d20','#58253b'));
    c.translate(p.x*2,p.y*2);
    oval(-3.5,-8,3.8,4.2,'#fffff3');
    oval(4,-3,1.5,1.5,'#fffcea');
    path('M-7 9Q-5 12 -2 12',null,'#ffb34bba',1.5);
    oval(2,12,.77,.8,'#ffee95');
    if (p.star>.01) {
      c.globalAlpha *= p.star;
      spark(0,0,9);
    }
    c.restore();
    if (lid>0) {
      c.globalAlpha *= lid;
      c.beginPath(); c.moveTo(-12,p.arch*4);
      c.quadraticCurveTo(0,6-p.arch*28,12,p.arch*4);
      paint(null,ink,4.4);
    }
    c.restore();
  }

  function face() {
    c.save();
    c.translate(p.x*6+p.turn*20,p.y*4+12*p.bow-p.lift);
    for (const side of [-1,1]) {
      c.save(); c.translate(70*side,31); c.rotate(-side*.16);
      c.globalAlpha = .24+.76*p.blush;
      glow(0,0,23,13,'#fe7860ed');
      c.fillStyle = '#f47944';
      for (const [x,y] of [[-6,1],[0,-3],[6,1]]) oval(x,y,1.45,1.55,'#bf4937c2');
      c.restore();
      eye(side);
    }
    c.translate(0,28);
    if (p.dots > .02) {
      c.save(); c.globalAlpha *= p.dots;
      for (let i=-1;i<=1;i++) oval(i*8,Math.sin(p.t*5-i*1.6)*2,2.3,2.3,ink);
      c.restore();
    }
    c.globalAlpha *= 1-p.dots;
    const width = 7.5 + Math.abs(p.smile)*6 - p.open*1.5;
    const base = -p.smile*4;
    c.beginPath(); c.moveTo(-width,base);
    c.quadraticCurveTo(0,p.smile*12-p.open*9,width,base);
    c.quadraticCurveTo(0,p.smile*12+p.open*24,-width,base);
    paint(ink,ink,3.6);
    if (p.open>.06) {
      c.clip();
      oval(1,6*p.smile+12*p.open+1,width*.84,7*p.open,'#ff796f');
    }
    c.restore();
  }

  function tuft() {
    // The tip follows a small orbiting star with a delay of its own.
    c.save(); c.translate(-4,-80);
    c.rotate(.095*Math.sin(p.t*1.8-.7) + p.x*.16 + p.bow*.21 - p.tilt*.48);
    const tip = p.dots*13+p.light*5+p.star*9-p.dim*24;
    c.scale(1,1+tip/92);
    path('M-32 3 Q-39 -26 9 -34 Q31 -38 34 -57 Q49 -17 19 -9 Q29 -8 38 -13 Q34 2 20 8Z',
      linear(-12,-55,0,6,'#ffea75','#caff99','#71edab','#55d4a400'));
    path('M-37 -7 Q-30 -34 7 -36 Q-20 -25 -13 -16 Q-30 -17 -37 -7M-10 -27Q26 -28 34 -56Q30 -28 -10 -18',
      '#c5ffab');
    path('M-31 -10Q-29 -26 8 -35Q32 -41 34 -56',null,'#fffab6',2.2);
    path('M-4 -12Q32 -20 35 -42 Q36 -21 12 -10','#85dc90');
    const drift = Math.sin(p.t*2.6)*3;
    glow(32,-56,47,45,'#ffbd3d71');
    spark(38+drift,-68-2*p.bob,12+3*p.star+1.5*p.open,Math.sin(p.t*2.3)*.16);
    spark(60,-53+drift,3.7);
    c.restore();
  }

  function head() {
    const tuftVisible = full || h > w;
    if (tuftVisible) tuft();
    coat('head',117,89);
    glow(9,-79,50,34,'#fff6a2be');
    if (!tuftVisible) {
      const x = 16 + 4*p.bob + p.x*10 - 16*Math.abs(p.brow);
      const y = -31 - p.light*3 + 3*Math.sin(p.t*2.1) + p.bow*8;
      glow(x,y,33,30,'#ffce3fa8');
      spark(x,y,10+2*p.star+p.open,.15*p.bob);
      spark(x+18,y+7,3.5);
    }
    face();
    if (p.dim>.01) glow(0,10,152,118,'#170937'+Math.round(190*p.dim).toString(16).padStart(2,'0'));
  }

  function scarf() {
    // The two scarf ends stream behind the left shoulder.
    c.save(); c.translate(-53,44);
    const wind = Math.sin(p.t*2.3+.5)*.09;
    c.rotate(.1+wind-.18*p.jump);
    path('M-3 0 Q-27 -5 -60 24 T-117 46 L-105 55 L-106 66 Q-63 66 -45 40 Q-20 17 5 27Z',
      linear(-108,54,-5,1,'#f77935','#df3332','#8b2032','#ff6143'));
    c.rotate(wind*1.2+.14);
    path('M8 0 C-52 16 -52 -35 -102 -18 Q-138 -8 -155 -24 L-143 -3 L-159 13 Q-135 27 -101 16 C-52 -1 -40 38 8 26Z',
      linear(-143,4,-3,5,'#ff933d','#f64424','#ae2032','#f64328','#a11934'));
    path('M-155 -24Q-133 -7 -102 -18C-56 -35 -47 16 8 0C-53 21 -55 -28 -102 -13Q-134 -2 -155 -24','#ffc455');
    path('M-132 -14Q-119 0 -130 20M-123 -14Q-111 0 -121 19',null,'#ffd773',3);
    c.restore();
  }
  function collar() {
    path('M-77 38 C-65 13 68 20 75 41 Q83 48 74 60 C49 84 -53 89 -77 62 Q-84 48 -77 38',
      linear(0,38,0,81,'#9c1526','#d31921','#fe5723','#ff8737','#98282e'));
    path('M-73 60Q-40 84 26 72Q-53 93 -73 60','#9a2435');
    path('M-65 59 Q-32 78 36 61 Q-20 82 -65 59','#ffba47');
    path('M27 65Q59 65 75 47Q72 63 27 65','#a32024');
    c.save(); c.translate(-42,69); c.rotate(.24+.08*p.bob);
    oval(0,1,13,13,'#752632');
    oval(0,0,12,12,linear(-8,-7,8,10,'#fffab0','#ffb839','#b45418'));
    oval(0,0,9,9,'#965327');
    spark(0,0,6.6);
    c.restore();
  }

  function arm(side) {
    const wave = side === 1 ? p.wave : 0;
    c.save(); c.scale(side,1);
    c.translate(61+6*wave,67-12*wave);
    c.rotate(-.4-p.arms*1.26*(1-wave)-p.jump*.54-wave*1.89+.065*p.bob);
    if (wave>0) oval(0,19,19,36,linear(-18,0,18,0,'#105467','#167c75','#399f83'));
    c.translate(0,29+23*wave);
    coat('paw',22,34);
    if (wave>.01) {
      c.globalAlpha = Math.min(1,wave);
      oval(0,4,9,7,'#ffb482');
      for (const dir of [-1,0,1]) oval(dir*10,16-4*Math.abs(dir),3.3,4.3,'#ffca8f');
    }
    c.restore();
  }
  function body() {
    const breath = p.bob*2;
    c.translate(0,-20*p.jump);
    scarf();
    for (const side of [-1,1]) {
      c.save(); c.translate(side*39,144+3*p.jump);
      c.rotate(-side*(.2+.26*p.jump));
      coat('foot',31,21);
      c.restore();
    }
    c.save(); c.translate(0,91); c.scale(1-breath*.007,1+breath*.012);
    coat('belly',74,62);
    glow(0,28,54,35,'#e0ffa48c');
    c.restore();
    arm(-1);
    collar();
    c.save();
    c.translate(4*p.turn,-40+13*p.bow-.9*p.lift-breath);
    c.rotate(p.tilt+.026*p.bob);
    c.scale(1-.055*Math.abs(p.turn),1-.07*p.bow);
    head();
    c.restore();
    arm(1);
  }

  function valley(scale) {
    c.save();
    c.scale(Math.max(1,w/scale/1020),1);
    const floor = linear(0,95,0,208,'#68426600','#34284a','#12132e');
    path('M-520 40 Q-412 -12 -310 62 T-128 109 Q-38 148 184 89 T514 20 V230 H-520Z',floor);
    path('M-540 81 Q-331 77 -187 137 Q18 183 199 125 T540 91 V231 H-540Z',
      linear(0,86,0,210,'#242141','#15142f'));
    for (let i=0;i<58;i++) {
      const x = 491*Math.sin(i*93.1);
      const y = 152+28*Math.sin(i*12.83+i*i)-x*x*.00034;
      if (Math.abs(x)<140) continue;
      const r = 1 + .64*Math.sin(p.t*1.6+i*7);
      glow(x,y,9*r,8*r,'#ff8f402a');
      oval(x,y,r,r,'#ffde99bb');
    }
    c.restore();
    glow(0,173,226,49,'#8e64a075');
    oval(0,166,87-p.jump*15,11,'#120e2aa1');
  }

  c.save();
  c.lineCap = c.lineJoin = 'round';
  c.fillStyle = '#14132c'; c.fillRect(0,0,w,h);
  c.translate(w/2,h/2);
  if (full) {
    const scale = Math.min(w/440,h/461);
    c.scale(scale,scale);
    c.translate(0,17);
    glow(0,-24,444,279,'#48418e');
    glow(31,96,320,174,'#d871753f');
    for (let i=0;i<96;i++) {
      const x = 498*Math.sin(i*53), y = 232*Math.sin(i*193)-13;
      const r = .27 + .56*(1+Math.sin(i*5+p.t));
      if (i%10 === 0) spark(x,y,r*2.7);
      else oval(x,y,r,r,i%3 ? '#ffe9aa98' : '#b8b3ede8');
    }
    valley(scale);
    body();
  } else {
    const scale = Math.min(w/Math.min(238,Math.max(162,142*w/h)),h/142);
    c.scale(scale,scale);
    c.translate(0,-14-6*p.jump-1.8*p.bob);
    if (h>w) {
      c.translate(0,40);
      body();
    } else {
      c.save(); c.translate(0,39); collar(); c.restore();
      c.rotate(.58*p.tilt);
      head();
      if (p.wave>0) {
        c.translate(3,53+68*(1-p.wave));
        arm(1);
      }
    }
  }
  c.restore();
}
