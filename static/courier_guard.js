// The model, WASM and all frames stay on the device. Never serialize a frame.
const panel=document.getElementById('guard');
const [start,stop]=panel.querySelectorAll('button');
const video=panel.querySelector('video');
const warning=panel.querySelector('[role=alert]');
const unavailable=panel.querySelector('[data-off]');
let camera, reader, audio, generation=0, timer, closedAt, lastChime=0;
function shutdown() {
    generation++;
    clearTimeout(timer);
    camera?.getTracks().forEach(track=>track.stop());
    camera=null;
    video.srcObject=null;
    reader?.close();
    reader=null;
    audio?.close();
    audio=null;
    start.hidden=false;
    stop.hidden=warning.hidden=unavailable.hidden=true;
    closedAt=lastChime=0;
}
function chime() {
    const tone=audio.createOscillator(), gain=audio.createGain();
    tone.frequency.value=880;
    gain.gain.value=.12;
    tone.connect(gain).connect(audio.destination);
    tone.start();
    tone.stop(audio.currentTime+.55);
}
function tick() {
    try {
        const at=performance.now();
        const face=reader.detectForVideo(video, at).faceBlendshapes[0];
        unavailable.hidden=!!face;
        const closed=face && ['eyeBlinkLeft','eyeBlinkRight'].every(name=>
            face.categories.some(x=>x.categoryName===name && x.score>.58));
        closedAt=closed ? closedAt||at : 0;
        warning.hidden=!closedAt || at-closedAt<1500;
        if (!warning.hidden && at-lastChime>2000) { chime(); lastChime=at; }
        timer=setTimeout(tick,125);
    } catch { shutdown(); unavailable.hidden=false; }
}
start.onclick=async ()=>{
    const id=++generation;
    start.hidden=unavailable.hidden=true;
    stop.hidden=false;
    try {
        audio=new AudioContext();
        await audio.resume();
        if (id!==generation) return;
        const stream=await navigator.mediaDevices.getUserMedia({video:{facingMode:'user',width:480},audio:false});
        if (id!==generation) { stream.getTracks().forEach(track=>track.stop()); return; }
        camera=stream;
        video.srcObject=stream;
        await video.play();
        const root='/static/vendor/vision/';
        const {FilesetResolver,FaceLandmarker}=await import(root+'vision_bundle.mjs');
        const wasm=await FilesetResolver.forVisionTasks(root+'wasm');
        if (id!==generation) return;
        const model=await FaceLandmarker.createFromOptions(wasm,{
            baseOptions:{modelAssetPath:root+'eye.task'}, runningMode:'VIDEO',
            numFaces:1, outputFaceBlendshapes:true
        });
        if (id!==generation) { model.close(); return; }
        reader=model;
        tick();
    } catch { if (id===generation) { shutdown(); unavailable.hidden=false; } }
};
stop.onclick=shutdown;
window.addEventListener('pagehide',shutdown);
document.addEventListener('visibilitychange',()=>{ if (document.hidden) shutdown(); });
