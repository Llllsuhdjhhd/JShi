// Each finished recording is a standalone movie, including its container header.
class RecentVideoRecorder {
  static open(stream, send, {ownTracks=false}={}) {
    const recorder = new RecentVideoRecorder(stream, send, ownTracks);
    try { recorder.run=crypto.randomUUID(); recorder.rotate(); return recorder; }
    catch { recorder.stop(); return null; }
  }
  constructor(stream, send, ownTracks) {
    this.stream=stream; this.send=send; this.ownTracks=ownTracks;
    this.active=true; this.upload=null;
  }
  rotate() {
    if(!this.active)return;
    const previous=this.current;
    const mimeType=['video/webm;codecs=vp8','video/mp4'].find(t=>MediaRecorder.isTypeSupported(t));
    if(!mimeType)throw Error('当前浏览器未提供视频录制格式');
    const recorder=new MediaRecorder(this.stream,{mimeType,videoBitsPerSecond:1500000});
    const clip={recorder,start:Date.now()/1000,chunks:[],bytes:0};
    recorder.ondataavailable=e=>{
      clip.bytes+=e.data.size;
      if(clip.bytes<=4*1024*1024)clip.chunks.push(e.data);
      else clip.chunks=[];
    };
    recorder.onstop=async()=>{
      if(!this.active||!clip.end||clip.end-clip.start>4||!clip.bytes||!clip.chunks.length||this.upload)return;
      const controller=new AbortController();
      this.upload=controller;
      const timeout=setTimeout(()=>controller.abort(),2500);
      try {await this.send(new Blob(clip.chunks,{type:mimeType.split(';')[0]}),clip.start,clip.end,this.run,controller.signal);}
      catch {} // Missing clips leave a gap in the host's reported coverage.
      finally {clearTimeout(timeout);if(this.upload===controller)this.upload=null;}
    };
    recorder.onerror=()=>{if(this.current===clip)this.stop();};
    recorder.start(400);
    this.current=clip;
    if(previous){previous.end=clip.start;previous.recorder.stop();}
    this.timer=setTimeout(()=>{try{this.rotate();}catch{this.stop();}},1000);
  }
  stop() {
    this.active=false; clearTimeout(this.timer); this.upload?.abort();
    if(this.current?.recorder.state==='recording')this.current.recorder.stop();
    if(this.ownTracks)for(const track of this.stream.getTracks())track.stop();
  }
}
