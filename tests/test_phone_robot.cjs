const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

let now = 0, portrait = false;
const app = path.resolve(__dirname,'../src/jshi/app');
const scope = vm.createContext({
  performance:{now:()=>now}, Date:{now:()=>now},
  window:{matchMedia:()=>({matches:portrait})}
});
for (const file of ['phone_robot.js','phone_face.js']) {
  vm.runInContext(fs.readFileSync(path.join(app,file),'utf8'),scope);
}
const {RobotPerformance, PhoneFace, states, gestures} = vm.runInContext(
  '({RobotPerformance, PhoneFace, states:PHONE_FACE_STATES, gestures:PHONE_FACE_GESTURES})',scope);

for (const name of Object.keys(states)) {
  const actor = new RobotPerformance(name);
  for (const [gesture,[label,duration]] of Object.entries(gestures)) {
    actor.play(gesture,now);
    for (let i=0;i<8;i++) {
      const pose = actor.sample(now);
      assert.equal(pose.mood,name);
      for (const [key,value] of Object.entries(pose)) {
        if(key!=='mood')assert.ok(Number.isFinite(value),name+' '+label+' '+key);
      }
      now += duration/8;
    }
  }
}

const actor = new RobotPerformance();
actor.sample(0);
actor.play('happy',100,2700);
actor.play('nod',110);
const smiling = actor.sample(330,{speaking:true, shape:0});
assert.equal(smiling.mood,'happy');
assert.ok(smiling.bow>.5 && smiling.open>.9);
const after = actor.sample(1140,{speaking:true,shape:-1});
assert.equal(after.mood,'happy');
assert.equal(after.bow,0);
assert.ok(after.open<.01);
assert.equal(actor.sample(2800,{listening:true,thinking:true}).mood,'listen');
assert.equal(actor.sample(3100,{thinking:true}).mood,'think');
assert.equal(actor.sample(3400).mood,'wait');
assert.ok(actor.sample(3520).dots>0,'return to idle is gradual');
assert.ok(actor.sample(4800).dots<.001);
const reduced = new RobotPerformance('idle',false);
assert.deepEqual(reduced.sample(0),reduced.sample(2800),'reduced motion suppresses automatic blinking and movement');
reduced.play('wink',3000);
assert.equal(reduced.sample(3300).right,0);
assert.ok(reduced.sample(4000).right>0);

now=20000;
const ui={faceRemote:{checked:true},faceOrientation:{value:'landscape'},faceGaze:{checked:true}};
const camera={sending:true,actualLens:'user',sendingSince:19.5};
const face=Object.assign(Object.create(PhoneFace.prototype),{actor:reduced,ui:id=>ui[id],
  camera,paired:()=>true,view:'display',gazeSupported:()=>true});
const see=(at,point)=>face.apply({type:'gaze',at,point});
see(19.4,[.25,.75]);
assert.equal(face.direction(),null,'a frame before the current camera grant is stale');
see(19.9,[.25,.375]);
assert.deepEqual({...face.direction()},{x:.5,y:-.25});
portrait=true;
assert.deepEqual({...face.direction()},{x:-.25,y:-.5});
ui.faceOrientation.value='auto';
assert.deepEqual({...face.direction()},{x:.5,y:-.25});
see(20,null);
see(19.95,[0,0]);
see(20.01,[2,0]);
assert.equal(face.direction(),null);
camera.actualLens='environment';
see(20.02,[0,0]);
camera.actualLens='user';
assert.equal(face.direction(),null,'rear camera never sets a target');
see(20.03,[0,0]);
camera.sending=false;
assert.equal(face.direction(),null,'mask editing or paused upload suppresses tracking immediately');
camera.sending=true;
now=23000;
assert.equal(face.direction(),null);
see(21.5,[0,0]);
assert.equal(face.direction(),null,'a delayed measurement must not revive a lost target');
for(const expression of ['__proto__','toString','unknown'])face.apply({type:'expression',expression});
face.apply({type:'expression',expression:'happy',duration_ms:0});
ui.faceRemote.checked=false;
face.apply({type:'expression',expression:'sad'});
assert.equal(reduced.sample(now).mood,'idle');
console.log('Robot presets, gesture timing, playback, gaze and opt-out checks passed');
