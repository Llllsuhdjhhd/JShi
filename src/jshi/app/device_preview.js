// Direct video. Same-network host candidates connect immediately. A public STUN
// address is added as it arrives, so another network can still go peer to peer.
const PREVIEW_ICE = {iceServers:[{urls:['stun:stun.cloudflare.com:3478','stun:stun.l.google.com:19302']}]};
class DevicePreview {
  constructor(signal) {this.signal=signal;}
  close() {
    const pc=this.pc;this.pc=null;this.id=null;this.remote=false;this.queued=[];
    if(pc){pc.onicecandidate=null;pc.ontrack=null;pc.close();}
    if(this.track){this.track.stop();this.track=null;}
  }
  arm(pc,camera) {
    this.queued=[];this.remote=false;
    pc.onicecandidate=({candidate})=>{
      if(pc===this.pc&&candidate)
        this.signal({type:'preview_signal',camera,id:this.id,candidate:candidate.toJSON()});
    };
  }
  async flush() {
    const queued=this.queued||[];this.queued=[];
    for(const candidate of queued) await this.pc.addIceCandidate(candidate).catch(()=>{});
  }
  async describe(pc,description,camera) {
    await pc.setLocalDescription(description);
    if(pc===this.pc)this.signal({type:'preview_signal',camera,id:this.id,sdp:pc.localDescription.toJSON()});
  }
  async publish(canvas,camera) {
    this.close();
    if(!window.RTCPeerConnection||!canvas.captureStream)return;
    const pc=this.pc=new RTCPeerConnection(PREVIEW_ICE);this.id=crypto.randomUUID();
    try{
      this.arm(pc,camera);
      const stream=canvas.captureStream(24);
      this.track=stream.getVideoTracks()[0];pc.addTrack(this.track,stream);
      await this.describe(pc,await pc.createOffer(),camera);
    }catch{if(pc===this.pc)this.close();}
  }
  async answer(m,video) {
    if(!window.RTCPeerConnection||m.sdp?.type!=='offer')return;
    this.close();const pc=this.pc=new RTCPeerConnection(PREVIEW_ICE);this.id=m.id;
    try{
      this.arm(pc,m.camera);
      pc.ontrack=e=>{if(pc===this.pc){video.srcObject=e.streams[0];video.play().catch(()=>{});}};
      await pc.setRemoteDescription(m.sdp);
      this.remote=true;await this.flush();
      await this.describe(pc,await pc.createAnswer(),m.camera);
    }catch{if(pc===this.pc)this.close();}
  }
  accept(m) {
    if(m.candidate){
      if(!this.pc||this.id!==m.id||!this.remote){(this.queued||=[]).push(m.candidate);return;}
      this.pc.addIceCandidate(m.candidate).catch(()=>{});
      return;
    }
    if(this.pc&&this.id===m.id&&m.sdp?.type==='answer'){
      this.pc.setRemoteDescription(m.sdp).then(()=>{this.remote=true;return this.flush();}).catch(()=>{});
    }
  }
}
