const doc=document;
const $=id=>doc.getElementById(id);
const input=$("number-input"),display=$("dial-display"),hint=$("dial-hint"),state=$("connection-state");
const installBtn=$("install-btn"),remoteAudio=$("remote-audio"),holdAudio=$("hold-audio"),settingsDialog=$("settings-dialog"),loginScreen=$("login-screen"),phoneApp=$("phone-app");
let deferredInstall=null,ua=null,currentSession=null,currentCallAnswered=false,currentCallStatus="completed",callStartedAt=null,timer=null,muted=false,held=false,remoteHeld=false;
let currentSipSettings=null,remoteStream=null,audioPlayPending=false,holdAudioBlocked=false,holdNegotiating=false,sipEverRegistered=false;
let remoteAudioAttempt=0,holdAudioAttempt=0;
let keepaliveTimer=null,reconnectTimer=null,qualityTimer=null,preparationTimer=null,currentIceCleanup=null;
let ringerContext=null,ringerSource=null,ringerSession=null,ringbackSource=null,consoleRingerRequested=false;
/* Give NAT discovery a short head start and prefer reflexive/relay candidates;
   retain the longer fallback when TURN is configured so a usable relay is not
   discarded just because a host candidate appeared first. */
const ICE_HOST_WAIT_MS=4000,ICE_TURN_WAIT_MS=8000,ICE_SETTLE_MS=250,CALL_SETUP_LIMIT_MS=20000;
/* A REGISTER is both a contact refresh and a WebSocket keepalive. Some reverse
   proxies/CDNs close an idle WSS around 100-120 seconds; without traffic the
   phone silently stops receiving calls until the page is reloaded. */
const KEEPALIVE_MS=30000,RECONNECT_WATCHDOG_MS=9000;

/* A sign-in the admin console handed this window for one extension. It lives in
   memory only: nothing from it is written to storage. */
let handoff=null;
const storeKey="eip-phone-settings";
const secretKey="eip-phone-sip-password";
const recentsKey="eip-phone-recents";
const contactsKey="eip-phone-contacts";

function settings(){
  if(handoff)return {...handoff};
  const saved=localStorage.getItem(storeKey);
  const publicSettings=JSON.parse(saved||"{}");
  // Older builds persisted the SIP domain as the default socket host.
  // Migrate that exact legacy default once; keep other custom endpoints.
  if (saved && !publicSettings.wssOriginVersion) {
    const legacy="wss://"+String(publicSettings.domain||"").replace(/^https?:\/\//,"").replace(/\/$/,"")+"/ws";
    if (publicSettings.wss===legacy) publicSettings.wss=defaultWss();
    publicSettings.wssOriginVersion=1;
    localStorage.setItem(storeKey,JSON.stringify(publicSettings));
  }
  return {...publicSettings,password:sessionStorage.getItem(secretKey)||""};
}
function saveSettings(s){
  if(handoff){handoff={...s};return}
  const publicSettings={extension:s.extension||"",username:s.username||"",domain:s.domain||"",wss:s.wss||"",apiToken:s.apiToken||"",wssOriginVersion:1};
  localStorage.setItem(storeKey,JSON.stringify(publicSettings));
  if(s.password)sessionStorage.setItem(secretKey,s.password);
}
/* Microphone capture for a phone call: the browser's echo canceller, noise
   suppression and automatic gain keep the far end intelligible on a laptop or a
   handset without a headset, which is what a softphone is judged on. */
const MIC_CONSTRAINTS={audio:{echoCancellation:true,noiseSuppression:true,autoGainControl:true},video:false};
/* How the browser finds a path its audio can travel. With no STUN server a
   browser behind a router only offers its private address - Asterisk has
   nothing to send audio to and the call rings in silence. These public STUN
   servers let it discover its own public address; the console can hand the
   phone a different list (own STUN, or TURN where the network needs it) with
   the extension's sign-in. */
const DEFAULT_ICE_SERVERS=[{urls:"stun:stun.l.google.com:19302"},{urls:"stun:stun1.l.google.com:19302"}];
let iceServers=DEFAULT_ICE_SERVERS;
const iceConfig=()=>({iceServers:Array.isArray(iceServers)&&iceServers.length?iceServers:DEFAULT_ICE_SERVERS});
const hasTurnServer=()=>iceConfig().iceServers.some(server=>{
  const urls=Array.isArray(server?.urls)?server.urls:[server?.urls];
  return urls.some(url=>/^turns?:/i.test(String(url||"")))
});
const candidateType=candidate=>String(candidate?.type||(/\btyp\s+(host|srflx|prflx|relay)\b/i.exec(candidate?.candidate||"")||[])[1]||"").toLowerCase();
const cleanNumber=v=>String(v||"").replace(/[^0-9+*#]/g,"");
const sipDomain=()=>settings().domain||location.hostname;
/* Where the SIP WebSocket lives: this page's own host, never the SIP domain.
   The SIP address is for REGISTER addressing only - it is deliberately a bare
   IP or an unproxied DNS record (SIP/RTP are UDP and cannot traverse a web
   proxy), so a wss:// URL built from it either fails TLS outright (an IP
   literal cannot hold a certificate) or needs a second HTTPS vhost nobody
   builds. The host serving this page already has HTTPS with a real
   certificate; one proxied /ws path on it carries the signaling. */
const defaultWss=()=>"wss://"+location.host+"/ws";
const sipTarget=n=>{const d=sipDomain();return /^sip:/i.test(n)?n:"sip:"+cleanNumber(n)+"@"+d};

function tickClock(){$("sb-time").textContent=new Date().toLocaleTimeString([],{hour:"numeric",minute:"2-digit"})}
tickClock();setInterval(tickClock,15000);
function setState(text,mode=false){
  const cls=mode===true?"online":mode==="connecting"?"connecting":"offline";
  state.className="state "+cls;state.innerHTML="<i></i> "+text
}
function setCallStatus(text){const el=$("active-status");if(el)el.textContent=text}
function setCallPhase(phase){const el=$("active-call-view");if(el)el.dataset.phase=phase}
function updateAudioUnlock(){
  const btn=$("enable-audio-btn");if(!btn)return;
  btn.classList.toggle("hidden",!audioPlayPending&&!holdAudioBlocked);
  btn.textContent=holdAudioBlocked?"🔊 Tap to play hold music":"🔊 Tap to enable call audio"
}
function syncConsoleRinger(ready){
  const requested=!!ringerSession&&!ready;
  if(requested===consoleRingerRequested)return;
  consoleRingerRequested=requested;
  // The opener only accepts messages from one of its own same-origin phone
  // windows. It can ring using the gesture that opened this window, even if
  // autoplay is still locked in the new window itself.
  try{if(window.opener&&!window.opener.closed)window.opener.postMessage({type:requested?"eip-softphone:ring-start":"eip-softphone:ring-stop"},location.origin)}catch{}
}
/* The remote audio element cannot ring before a call is answered. Generate a
   short local tone instead, with no microphone, extra asset or RTP changes.
   Browsers can require a gesture before audio is allowed; keep a visible bell
   on the dialer and an actionable prompt on the incoming-call screen. */
function updateRingerUi(){
  const ready=!!ringerContext&&ringerContext.state==="running"&&(!ringerSession||!!ringerSource);
  const bell=$("enable-ringer-btn"),prompt=$("enable-ringing-btn"),notice=$("ringer-notice");
  if(bell)bell.classList.toggle("hidden",ready);
  if(notice)notice.classList.toggle("hidden",ready);
  if(prompt)prompt.classList.toggle("hidden",!ringerSession||ready);
  syncConsoleRinger(ready);
}
function ringerPrompt(text){const prompt=$("enable-ringing-btn");if(prompt)prompt.textContent=text}
function getRingerContext(){
  if(ringerContext&&ringerContext.state!=="closed")return ringerContext;
  if(ringerSource){try{ringerSource.stop()}catch{};try{ringerSource.disconnect()}catch{};ringerSource=null}
  ringerContext=null;
  const Context=window.AudioContext||window.webkitAudioContext;
  if(!Context)return null;
  try{
    ringerContext=new Context();
    ringerContext.onstatechange=updateRingerUi;
    return ringerContext
  }catch{return null}
}
function unlockRinger(){
  const context=getRingerContext();
  if(!context){
    ringerPrompt("Incoming sound unavailable in this browser");
    updateRingerUi();return
  }
  ringerPrompt("🔔 Tap to enable ringing");
  if(ringerSession&&!ringerSource)startRingtone(ringerSession);
  if(context.state==="running"){updateRingerUi();return}
  try{
    const resumed=context.resume();
    if(resumed&&typeof resumed.then==="function")resumed.then(updateRingerUi).catch(updateRingerUi);
  }catch{}
  updateRingerUi()
}
function stopRingtone(){
  ringerSession=null;
  const source=ringerSource;ringerSource=null;
  if(source){try{source.stop()}catch{};try{source.disconnect()}catch{}}
  updateRingerUi()
}
function startRingtone(session){
  stopRingtone();ringerSession=session;
  try{
    const context=getRingerContext();
    if(!context){ringerPrompt("Incoming sound unavailable in this browser");updateRingerUi();return}
    // A looping buffer is independent of background-tab timer throttling.
    // Two audible bursts are easier to recognise than the previous quiet tone.
    const rate=context.sampleRate,buffer=context.createBuffer(1,rate*4,rate),samples=buffer.getChannelData(0);
    for(let i=0;i<rate*1.5;i++){
      const t=i/rate,segment=t<0.65?t:t>=0.85?t-0.85:-1;
      if(segment<0)continue;
      const envelope=Math.min(1,segment/0.02,(0.65-segment)/0.02);
      samples[i]=0.22*envelope*(Math.sin(2*Math.PI*440*t)+Math.sin(2*Math.PI*480*t))
    }
    const source=context.createBufferSource();source.buffer=buffer;source.loop=true;source.connect(context.destination);
    ringerSource=source;source.start();updateRingerUi()
  }catch{
    // Ringing is an enhancement, never a reason to drop a SIP INVITE.
    stopRingtone();ringerSession=session;
    ringerPrompt("Incoming sound unavailable in this browser");updateRingerUi()
  }
}
if($("enable-ringer-btn"))$("enable-ringer-btn").onclick=unlockRinger;
if($("enable-ringing-btn"))$("enable-ringing-btn").onclick=unlockRinger;
if($("ringer-notice"))$("ringer-notice").onclick=unlockRinger;
function stopRingback(){
  const source=ringbackSource;ringbackSource=null;
  if(source){try{source.stop()}catch{};try{source.disconnect()}catch{}}
}
function startRingback(session){
  if(currentSession!==session||currentCallAnswered||ringbackSource)return;
  try{
    const context=getRingerContext();if(!context)return;
    const rate=context.sampleRate,buffer=context.createBuffer(1,rate*4,rate),samples=buffer.getChannelData(0);
    for(let i=0;i<rate*1.5;i++){
      const t=i/rate,segment=t<0.65?t:t>=0.85?t-0.85:-1;
      if(segment<0)continue;
      const envelope=Math.min(1,segment/0.02,(0.65-segment)/0.02);
      samples[i]=0.16*envelope*(Math.sin(2*Math.PI*425*t)+Math.sin(2*Math.PI*450*t))
    }
    const source=context.createBufferSource();source.buffer=buffer;source.loop=true;source.connect(context.destination);
    ringbackSource=source;source.start()
  }catch{stopRingback()}
}
function playRemoteAudio(){
  const token=++remoteAudioAttempt;audioPlayPending=true;
  remoteAudio.muted=false;
  let attempt;
  try{attempt=remoteAudio.play()}catch{updateAudioUnlock();return}
  if(attempt&&typeof attempt.then==="function"){
    attempt.then(()=>{if(token===remoteAudioAttempt){audioPlayPending=false;updateAudioUnlock()}})
      .catch(()=>{if(token===remoteAudioAttempt)updateAudioUnlock()})
  }else{audioPlayPending=false;updateAudioUnlock()}
}
function stopHoldMusic(){
  holdAudioAttempt++;holdAudioBlocked=false;
  try{holdAudio.pause();holdAudio.currentTime=0}catch{}
  updateAudioUnlock()
}
function playHoldMusic(session){
  if(!session||currentSession!==session||!remoteHeld)return;
  const token=++holdAudioAttempt;let attempt;
  try{attempt=holdAudio.play()}catch{holdAudioBlocked=true;updateAudioUnlock();return}
  if(attempt&&typeof attempt.then==="function"){
    attempt.then(()=>{if(token===holdAudioAttempt){holdAudioBlocked=false;updateAudioUnlock()}})
      .catch(()=>{if(token===holdAudioAttempt&&currentSession===session&&remoteHeld){holdAudioBlocked=true;updateAudioUnlock()}})
  }else{holdAudioBlocked=false;updateAudioUnlock()}
}
function resetRemoteAudio(){
  remoteAudioAttempt++;
  try{remoteAudio.pause()}catch{}
  remoteStream=null;remoteAudio.srcObject=null;remoteAudio.muted=false;
  audioPlayPending=false;stopHoldMusic();updateAudioUnlock()
}
/* The call/answer gesture unlocks media; a later tap can retry either stream
   if a browser or OS blocks playback. */
doc.addEventListener("pointerdown",()=>{if(audioPlayPending)playRemoteAudio();if(holdAudioBlocked)playHoldMusic(currentSession);unlockRinger()},{capture:true,passive:true});
doc.addEventListener("keydown",()=>unlockRinger(),{capture:true});
function showNumber(){const v=input.value.trim();display.textContent=v||"Enter number";hint.classList.remove("error");hint.textContent=v?"Ready to call":"Direct paste is supported"}
function showDialError(message){nav("dialer-view");hint.classList.add("error");hint.textContent=message}
function addRecent(number,direction="outgoing",status="completed"){const rows=JSON.parse(localStorage.getItem(recentsKey)||"[]");rows.unshift({number,direction,status,at:Date.now()});localStorage.setItem(recentsKey,JSON.stringify(rows.slice(0,100)))}
function formatTime(ts){const d=new Date(ts);return d.toLocaleTimeString([], {hour:"numeric",minute:"2-digit"})}
function renderRecents(rows){
  const box=$("recents-list");box.innerHTML="";
  if(!rows.length){box.innerHTML='<div class="empty-state compact"><div class="empty-icon">◷</div><h3>No recent calls</h3><p>Your calls will appear here.</p></div>';return}
  rows.forEach(r=>{
    const el=doc.createElement("div");el.className="list-item";
    el.innerHTML='<div class="avatar">'+(r.direction==="incoming"?"↓":"↑")+'</div><div class="item-main"><strong>'+escapeHtml(r.number||"Unknown")+'</strong><small>'+escapeHtml(r.status||"completed")+'</small></div><div class="item-side"><small>'+formatTime(r.at||Date.now())+'</small><button class="quick-call" title="Call">☎</button></div>';
    el.querySelector(".quick-call").onclick=()=>{input.value=r.number||"";showNumber();startCall()};
    box.appendChild(el)
  })
}
function escapeHtml(v){return String(v).replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#039;"}[c]))}
async function loadRecents(){
  let rows=JSON.parse(localStorage.getItem(recentsKey)||"[]");const s=settings();
  if(s.apiToken){
    try{const r=await fetch("/api/v1/calls?limit=50",{headers:{Authorization:"Bearer "+s.apiToken}});
      if(r.ok){const d=await r.json();rows=(d.calls||[]).map(c=>({number:c.customer_number||c.destination||c.phone||c.call_id,status:c.status,direction:c.direction||"outgoing",at:c.started_at?Date.parse(c.started_at):Date.now()}))}
    }catch{}
  }
  renderRecents(rows)
}
function apiHeaders(s){return s&&s.apiToken?{Authorization:"Bearer "+s.apiToken}:null}
async function loadSmsNumbers(){
  const s=settings(),headers=apiHeaders(s);if(!headers)return;
  try{const r=await fetch("/api/v1/numbers",{headers});
    if(r.ok){const d=await r.json();const sel=$("sms-from");const keep=sel.value;
      sel.innerHTML='<option value="">Select a number</option>'+(d.numbers||[]).filter(n=>n.active).map(n=>'<option value="'+escapeHtml(n.number)+'">'+escapeHtml(n.number)+(n.name?" — "+escapeHtml(n.name):"")+'</option>').join("");
      if(keep)sel.value=keep}
  }catch{}
}
function renderMessages(rows){
  const box=$("sms-list");box.innerHTML="";
  $("sms-empty").style.display=rows.length?"none":"";
  rows.forEach(m=>{
    const inbound=m.direction==="inbound";
    const el=doc.createElement("div");el.className="list-item";
    el.innerHTML='<div class="avatar">'+(inbound?"↓":"↑")+'</div><div class="item-main"><strong>'+escapeHtml(inbound?m.from_number:m.to_number)+'</strong><small>'+escapeHtml(m.body||"")+'</small></div><div class="item-side"><small>'+escapeHtml(m.status||"")+'</small><small>'+formatTime(m.created_at?Date.parse(m.created_at):Date.now())+'</small></div>';
    box.appendChild(el)
  })
}
async function loadMessages(){
  const s=settings(),headers=apiHeaders(s);
  if(!headers){renderMessages([]);$("sms-feedback").textContent="Add an API token in settings to send and view messages.";return}
  await loadSmsNumbers();
  try{const r=await fetch("/api/v1/sms/messages?limit=50",{headers});
    if(r.ok){const d=await r.json();renderMessages(d.messages||[]);return}
    $("sms-feedback").textContent=r.status===503?"SMS is not enabled by your administrator.":"Could not load messages (HTTP "+r.status+").";
  }catch{$("sms-feedback").textContent="Could not load messages. Check your connection."}
  renderMessages([])
}
$("sms-compose").addEventListener("submit",async e=>{
  e.preventDefault();
  const s=settings(),headers=apiHeaders(s);
  const from=$("sms-from").value,to=$("sms-to").value.trim(),body=$("sms-body").value.trim();
  if(!headers){$("sms-feedback").textContent="Add an API token in settings to send messages.";return}
  if(!from||!to||!body){$("sms-feedback").textContent="Choose a From number, enter a recipient and a message.";return}
  $("sms-feedback").textContent="Sending…";
  try{const r=await fetch("/api/v1/sms/send",{method:"POST",headers:{...headers,"Content-Type":"application/json"},body:JSON.stringify({to,from,body})});
    const d=await r.json().catch(()=>({}));
    if(r.ok){$("sms-body").value="";$("sms-feedback").textContent="Message accepted by SignalWire. Delivery status updates here.";await loadMessages()}
    else $("sms-feedback").textContent=d.error||("Send failed (HTTP "+r.status+").");
  }catch{$("sms-feedback").textContent="Could not send. Check your connection."}
});
$("refresh-messages").onclick=loadMessages;
function nav(viewId){doc.querySelectorAll(".view").forEach(v=>v.classList.remove("active"));$(viewId).classList.add("active");doc.querySelectorAll(".nav-item").forEach(n=>n.classList.toggle("active",n.dataset.view===viewId));if(viewId==="recents-view")loadRecents();if(viewId==="messages-view")loadMessages()}
doc.querySelectorAll(".nav-item").forEach(b=>b.onclick=()=>nav(b.dataset.view));

doc.querySelectorAll(".keypad button").forEach(b=>b.onclick=()=>{input.value+=b.dataset.key;showNumber()});
$("clear-btn").onclick=()=>{input.value="";showNumber();input.focus()};
$("backspace-btn").onclick=()=>{input.value=input.value.slice(0,-1);showNumber()};
$("paste-btn").onclick=async()=>{try{input.value=cleanNumber(await navigator.clipboard.readText());showNumber();input.focus()}catch{input.focus()}};
input.addEventListener("input",showNumber);
/* A physical keyboard is the fastest dial pad in a desktop browser: the digits
   behave like the on-screen keys, Enter calls and Escape hangs up. Anything
   typed into a field - the search box, the sign-in form, the settings dialog -
   keeps its own behaviour. */
doc.addEventListener("keydown",e=>{
  if(e.ctrlKey||e.metaKey||e.altKey)return;
  const target=e.target||doc.body;
  const typing=/^(INPUT|TEXTAREA|SELECT)$/.test(target.tagName||"");
  const dialogOpen=settingsDialog.hasAttribute("open");
  const phoneVisible=!phoneApp.classList.contains("hidden");
  if(dialogOpen||!phoneVisible)return;
  // Enter dials from anywhere the phone owns - but a focused button or link
  // keeps its native Enter activation instead of being hijacked into a call.
  if(e.key==="Enter"){
    if(currentSession)return;
    if(!/^(BUTTON|A|SUMMARY)$/.test(target.tagName||"")){e.preventDefault();startCall()}
    return
  }
  if(e.key==="Escape"){if(currentSession){e.preventDefault();endCall("Call ended",true,"completed")}return}
  if(typing)return;
  // During a call, the keyboard is an IVR keypad rather than a second dialer.
  if(currentSession&&/^[0-9*#]$/.test(e.key)){e.preventDefault();sendDtmf(e.key);return}
  if(/^[0-9*#]$/.test(e.key)){e.preventDefault();input.value+=e.key;showNumber();return}
  if(e.key==="Backspace"){e.preventDefault();input.value=input.value.slice(0,-1);showNumber()}
});
input.addEventListener("paste",()=>setTimeout(()=>{input.value=cleanNumber(input.value);showNumber()},0));

/* One screen at a time: the sign-in form, the console hand-off, or the phone. */
function showPhone(){loginScreen.classList.add("hidden");$("console-screen").classList.add("hidden");phoneApp.classList.remove("hidden")}
function showConsoleScreen(title,text){
  loginScreen.classList.add("hidden");phoneApp.classList.add("hidden");$("console-screen").classList.remove("hidden");
  $("console-title").textContent=title;$("console-status").textContent=text;
}
function showLogin(message="",error=false){
  $("console-screen").classList.add("hidden");
  phoneApp.classList.add("hidden");loginScreen.classList.remove("hidden");
  $("login-status").className="login-status"+(error?" error":"");$("login-status").textContent=message;
  $("login-password").value="";
  $("login-username").value=settings().username||"";
  $("login-domain").value=settings().domain||"";
  $("login-wss").value=settings().wss||"";
}
function setLoginBusy(busy){$("login-btn").disabled=busy;$("login-btn").textContent=busy?"Authenticating…":"Connect & Sign In"}

/* ---------------------------------------------------------------- HD audio --
   Wideband codecs (G.722, Opus) are negotiated by the SIP stack, not by this
   page, so the phone reports what was actually negotiated and how the network
   is treating it. That is also the honest answer to "is this call HD": the far
   end and the carrier have a say, and the badge names the codec in use. */
const WIDEBAND=/g722|opus|slin16/i;

function statsRows(report){
  const rows=[];
  if(!report)return rows;
  if(typeof report.forEach==="function")report.forEach(row=>rows.push(row));
  else if(Array.isArray(report))rows.push(...report);
  else if(typeof report[Symbol.iterator]==="function")rows.push(...report);
  return rows;
}
function readQuality(report){
  const rows=statsRows(report);
  const codecs=new Map(rows.filter(r=>r.type==="codec").map(r=>[r.id,r]));
  const audio=r=>r.type.endsWith("-rtp")&&(r.kind==="audio"||r.mediaType==="audio");
  const inbound=rows.filter(r=>r.type==="inbound-rtp"&&audio(r));
  const leg=[...inbound,...rows.filter(r=>r.type==="outbound-rtp"&&audio(r))]
    .find(r=>r.codecId&&codecs.get(r.codecId)&&!/telephone-event/i.test(codecs.get(r.codecId).mimeType||""));
  if(!leg)return null;
  const name=String(codecs.get(leg.codecId).mimeType||"").split("/").pop().toUpperCase();
  const received=Number(inbound[0]?.packetsReceived)||0;
  const lost=Number(inbound[0]?.packetsLost)||0;
  const loss=(received+lost)>0?lost/(received+lost):0;
  const jitter=Number(inbound[0]?.jitter)||0;
  // Wideband is "HD" (G.722 is 16 kHz); anything else is a normal narrowband
  // call. High loss or jitter means the network, not the codec, is the problem.
  const hd=WIDEBAND.test(name);
  const unstable=loss>0.05||jitter>0.04;
  return {name,hd,unstable,label:(hd?"HD · ":"Standard · ")+name+(unstable?" · unstable network":"")};
}
function stopQualityWatch(){clearInterval(qualityTimer);qualityTimer=null;$("call-quality").classList.add("hidden")}
function startQualityWatch(session){
  stopQualityWatch();
  const badge=$("call-quality");
  const show=report=>{
    const quality=readQuality(report);
    if(!quality){badge.classList.add("hidden");return}
    badge.textContent=quality.label;
    badge.classList.toggle("good",quality.hd&&!quality.unstable);
    badge.classList.toggle("warn",quality.unstable);
    badge.classList.remove("hidden")
  };
  const tick=async()=>{
    const pc=session.connection;
    if(!pc||typeof pc.getStats!=="function"){badge.classList.add("hidden");return}
    try{show(await pc.getStats())}catch{badge.classList.add("hidden")}
  };
  badge.textContent="Checking audio…";badge.classList.remove("hidden","good","warn");
  tick();
  qualityTimer=setInterval(tick,2000)
}

function ensureRemoteStream(preferred){
  if(preferred)remoteStream=preferred;
  else if(!remoteStream){
    const Stream=window.MediaStream||window.webkitMediaStream;
    if(Stream)remoteStream=new Stream();
    else{
      // jsdom/older engines: a minimal MediaStream-compatible holder.
      const tracks=[];
      remoteStream={getTracks:()=>tracks.slice(),addTrack:t=>{if(!tracks.includes(t))tracks.push(t)}};
    }
  }
  remoteAudio.srcObject=remoteStream;
  return remoteStream
}
function addRemoteTrack(ev){
  const preferred=ev&&ev.streams&&ev.streams[0];
  const track=ev&&ev.track;
  if(!preferred&&!track)return;
  if(!preferred&&track.kind&&track.kind!=="audio")return;
  const stream=ensureRemoteStream(preferred);
  if(track&&(!track.kind||track.kind==="audio")&&typeof stream.getTracks==="function"&&typeof stream.addTrack==="function"&&!stream.getTracks().includes(track)){
    try{stream.addTrack(track)}catch{}
  }
  playRemoteAudio()
}
function bindPeer(pc){
  if(!pc||pc.__eipAudioBound)return;
  pc.__eipAudioBound=true;
  const handler=ev=>{if(!currentSession||currentSession.connection!==pc)return;if(ev)ev.__eipHandled=true;addRemoteTrack(ev)};
  if(typeof pc.addEventListener==="function"){
    pc.addEventListener("track",handler);
    // Keep ontrack for browsers/tests that dispatch through the property, but
    // never handle one event twice when both dispatchers fire.
    pc.ontrack=ev=>{if(!ev||!ev.__eipHandled)handler(ev)};
    pc.addEventListener("iceconnectionstatechange",()=>{
      if(!currentSession||currentSession.connection!==pc)return;
      const ice=pc.iceConnectionState;
      if(ice==="checking")setCallStatus(currentCallAnswered?"Connecting audio…":"Preparing call and network connection…");
      else if((ice==="connected"||ice==="completed")&&currentCallAnswered){if(held||remoteHeld)updateHoldUi();else setCallStatus("Connected")}
      else if(ice==="disconnected")setCallStatus("Network interrupted — reconnecting audio…");
      else if(ice==="failed")setCallStatus("Media connection failed. Check ICE/TURN and the server's RTP UDP ports.")
    })
  }else{
    const previous=pc.ontrack;
    pc.ontrack=ev=>{if(typeof previous==="function")previous(ev);if(!ev||!ev.__eipHandled)handler(ev)}
  }
  // An outgoing ua.call() creates its peer connection and emits the
  // "peerconnection" event synchronously, before attachSession() can subscribe.
  // Bind the already-created connection too, and recover any receiver tracks.
  if(typeof pc.getReceivers==="function"){
    try{pc.getReceivers().forEach(receiver=>{if(receiver.track)addRemoteTrack({track:receiver.track,streams:[]})})}catch{}
  }
}
function attachRemoteAudio(session){
  bindPeer(session&&session.connection);
  session.on("peerconnection",e=>{if(currentSession===session)bindPeer((e&&e.peerconnection)||e)})
}
function clearPreparationTimer(){if(preparationTimer){clearTimeout(preparationTimer);preparationTimer=null;}}
function startPreparationTimer(session){
  clearPreparationTimer();
  preparationTimer=setTimeout(()=>{
    preparationTimer=null;
    if(currentSession!==session||currentCallAnswered)return;
    endCall("Call setup timed out. Allow microphone access and check the ICE/STUN/TURN connection, then try again.",true,"failed");
  },CALL_SETUP_LIMIT_MS)
}
function updateHoldUi(){
  const button=$("hold-btn"),notice=$("hold-notice");
  button.classList.toggle("active",held);button.setAttribute("aria-pressed",held?"true":"false");
  button.querySelector(".control-label").textContent=held?"Resume":"Hold";
  button.disabled=!currentCallAnswered||holdNegotiating;
  $("mute-btn").disabled=held||remoteHeld;
  const text=held&&remoteHeld?"Both sides are on hold":remoteHeld?"The other person put you on hold":held?"You put this call on hold":"";
  notice.textContent=text;notice.classList.toggle("hidden",!text);
  if(text)setCallStatus("On hold");
  else if(currentCallAnswered){
    const ice=currentSession?.connection?.iceConnectionState;
    setCallStatus(ice==="connected"||ice==="completed"?"Connected":"Connecting audio…")
  }
}
function attachSession(session,incoming=false){
  currentSession=session;currentCallAnswered=false;currentCallStatus="completed";
  muted=false;held=false;remoteHeld=false;holdNegotiating=false;stopRingback();resetRemoteAudio();
  ["mute-btn","hold-btn","dtmf-btn"].forEach(id=>$(id).classList.remove("active"));
  updateHoldUi();
  $("dtmf-panel").classList.add("hidden");$("dtmf-btn").setAttribute("aria-expanded","false");
  $("active-number").textContent=input.value||"Unknown";
  $("active-call-view").classList.remove("hidden");
  $("incoming-actions").classList.toggle("hidden",!incoming);
  $("hangup-btn").classList.toggle("hidden",incoming);
  $("active-label").textContent=incoming?"Incoming call":"Calling";
  $("call-btn").disabled=true;
  callStartedAt=null;startTimer();
  setCallStatus(incoming?"Incoming call":"Preparing call… Allow microphone access if prompted.");setCallPhase(incoming?"incoming":"dialing");
  const active=()=>currentSession===session;
  // Never send a candidate-free offer. A reflexive candidate (or a relay if
  // TURN is configured) can be used promptly instead of waiting on a second,
  // unreachable STUN server. Host-only fallback is bounded, but TURN gets the
  // longer window needed for relays; ordinary gathering completion still wins.
  let candidateTimer=null,fastCandidateTimer=null,releaseCandidate=null,earlyMedia=false,earlyProbeTimer=null,earlyProbeToken=0;
  const stopEarlyMediaProbe=()=>{earlyProbeToken++;if(earlyProbeTimer!==null)clearTimeout(earlyProbeTimer);earlyProbeTimer=null};
  const watchEarlyRinging=()=>{
    stopEarlyMediaProbe();const token=earlyProbeToken;
    const probe=async()=>{
      earlyProbeTimer=null;
      const pc=session.connection;if(!active()||currentCallAnswered||token!==earlyProbeToken||!pc||typeof pc.getStats!=="function")return;
      let rows;try{rows=statsRows(await pc.getStats())}catch{return}
      if(!active()||currentCallAnswered||token!==earlyProbeToken)return;
      const heard=rows.some(row=>row.type==="inbound-rtp"&&(row.kind==="audio"||row.mediaType==="audio")&&
        (typeof row.totalAudioEnergy==="number"?row.totalAudioEnergy>0:(row.packetsReceived||0)>0));
      if(heard){stopRingback();stopEarlyMediaProbe();return}
      startRingback(session);earlyProbeTimer=setTimeout(probe,500)
    };
    earlyProbeTimer=setTimeout(probe,800)
  };
  const clearCandidateTimer=()=>{
    if(candidateTimer!==null)clearTimeout(candidateTimer);
    if(fastCandidateTimer!==null)clearTimeout(fastCandidateTimer);
    candidateTimer=null;fastCandidateTimer=null;releaseCandidate=null
  };
  const releaseIce=()=>{const ready=releaseCandidate;clearCandidateTimer();if(active()&&ready)ready()};
  currentIceCleanup=()=>{clearCandidateTimer();stopEarlyMediaProbe()};
  session.on("icecandidate",event=>{
    if(!active()||!event||typeof event.ready!=="function")return;
    releaseCandidate=event.ready;
    const turn=hasTurnServer(),type=candidateType(event.candidate);
    if(candidateTimer===null)candidateTimer=setTimeout(releaseIce,turn?ICE_TURN_WAIT_MS:ICE_HOST_WAIT_MS);
    if(fastCandidateTimer===null&&(type==="relay"||(!turn&&type==="srflx")))fastCandidateTimer=setTimeout(releaseIce,ICE_SETTLE_MS)
  });
  session.on("sdp",event=>{
    if(event?.originator==="local")clearCandidateTimer();
    else if(active()&&!incoming&&!currentCallAnswered&&event?.sdp){earlyMedia=true;stopEarlyMediaProbe();stopRingback()}
  });
  session.on("sending",()=>{if(active())clearPreparationTimer()});
  session.on("progress",event=>{
    if(!active()||incoming||currentCallAnswered)return;
    const code=Number(event?.response?.status_code);
    if(code!==180&&code!==183)return;
    if(event?.response?.body){
      earlyMedia=true;stopRingback();
      // A 180 can carry SDP but still send silence. Add ringback only while
      // no decoded audio has arrived, and stop as soon as it does. A 183 with
      // media is left entirely to the carrier (it may be an announcement).
      if(code===180)watchEarlyRinging();else stopEarlyMediaProbe()
    }else if(!earlyMedia)startRingback(session);
    setCallStatus(code===180?"Ringing…":"Connecting…");setCallPhase("ringing")
  });
  const accepted=()=>{
    if(!active())return;
    clearPreparationTimer();stopEarlyMediaProbe();stopRingtone();stopRingback();currentCallAnswered=true;$("active-label").textContent="Call";
    const ice=session.connection?.iceConnectionState;
    setCallStatus(ice==="connected"||ice==="completed"?"Connected":"Connecting audio…");
    setCallPhase("connected");updateHoldUi();playRemoteAudio();callStartedAt=callStartedAt||Date.now();startTimer();startQualityWatch(session)
  };
  session.on("accepted",accepted);session.on("confirmed",accepted);
  session.on("hold",event=>{
    if(!active())return;
    if(event?.originator==="remote"){remoteHeld=true;playHoldMusic(session)}
    else if(event?.originator==="local")held=true;
    updateHoldUi()
  });
  session.on("unhold",event=>{
    if(!active())return;
    if(event?.originator==="remote"){remoteHeld=false;stopHoldMusic()}
    else if(event?.originator==="local")held=false;
    updateHoldUi()
  });
  session.on("getusermediafailed",()=>{if(active())endCall("Microphone unavailable. Allow microphone access and retry.",true,"failed")});
  // JsSIP can emit failed before getusermediafailed, and an incoming SDP
  // creation error may otherwise leave the screen stuck after it replies 500.
  ["peerconnection:createofferfailed","peerconnection:createanswerfailed","peerconnection:setlocaldescriptionfailed"].forEach(name=>
    session.on(name,()=>{if(active()&&!currentCallAnswered)endCall("Could not prepare call audio. Check microphone and browser audio permissions.",true,"failed")})
  );
  const mediaFailure="Media connection failed. Check ICE/TURN and the server's RTP UDP ports.";
  session.on("ended",e=>{
    clearCandidateTimer();if(!active())return;
    if(/RTP Timeout/i.test(String(e?.cause||"")))endCall(mediaFailure,false,"failed");
    else endCall("Call ended",false,"completed")
  });
  session.on("failed",e=>{
    clearCandidateTimer();if(!active())return;
    const cause=String(e?.cause||"");
    const message=/user denied media access/i.test(cause)?"Microphone unavailable. Allow microphone access and retry.":/RTP Timeout/i.test(cause)?mediaFailure:"Call failed"+(cause?": "+cause:"");
    endCall(message,false,"failed")
  });
  attachRemoteAudio(session);
  if(incoming){
    // Return to JsSIP immediately so it can send 180 even if audio setup is
    // slow. The caller may cancel or the user may answer before this runs.
    setTimeout(()=>{if(active()&&!$("incoming-actions").classList.contains("hidden"))startRingtone(session)},0)
  }else startPreparationTimer(session)
}
function startTimer(){
  clearInterval(timer);timer=setInterval(()=>{
    if(!callStartedAt)return;
    const sec=Math.max(0,Math.floor((Date.now()-callStartedAt)/1000));
    $("call-timer").textContent=String(Math.floor(sec/60)).padStart(2,"0")+":"+String(sec%60).padStart(2,"0")
  },500)
}
/**
 * Close the active call: end the SIP session if this call ends it, file the
 * call in recents once, and put the dialer back.
 *
 * A session can also end itself - the far end hangs up, or terminate()
 * reports back through the session's own "ended" event synchronously. Claim
 * currentSession before terminating, so that nested event cannot overwrite the
 * reason (for example "Microphone unavailable") with a generic "Call ended".
 */
function endCall(message="Call ended",terminate=true,status="completed"){
  const session=currentSession;
  if(!session)return;
  currentSession=null;stopRingtone();stopRingback();remoteHeld=false;held=false;holdNegotiating=false;
  clearPreparationTimer();if(currentIceCleanup)currentIceCleanup();currentIceCleanup=null;
  if(terminate){currentCallStatus=status;try{if(!session.isEnded?.())session.terminate()}catch{}}
  const number=input.value.trim();
  const direction=session.direction==="incoming"?"incoming":"outgoing";
  const outcome=status==="completed"?currentCallStatus:status;
  if(number)addRecent(number,direction,outcome==="completed"&&direction==="incoming"&&!currentCallAnswered?"missed":outcome);
  clearInterval(timer);callStartedAt=null;stopQualityWatch();resetRemoteAudio();setCallPhase("ended");
  $("dtmf-panel").classList.add("hidden");$("dtmf-btn").setAttribute("aria-expanded","false");
  setCallStatus(message);$("active-call-view").classList.add("hidden");$("call-timer").textContent="00:00";
  if(status==="failed")showDialError(message); // Keep the reason visible after the call view closes.
  $("call-btn").disabled=false;$("incoming-actions").classList.add("hidden");$("hangup-btn").classList.remove("hidden");loadRecents()
}

/* The SIP stack is vendored at /jssip.min.js and loaded before this file, with
   the pinned upstream build as a fallback in the page. A copy of the page
   cached from before the vendoring - or a fetch that failed while the page was
   loading - can still arrive here with no JsSIP, so try both copies again
   before giving up. */
function loadScript(src){return new Promise(resolve=>{const el=doc.createElement("script");el.src=src;el.onload=()=>resolve(true);el.onerror=()=>resolve(false);doc.head.appendChild(el)})}
async function ensureSipLibrary(){
  if(window.JsSIP)return true;
  await loadScript("/jssip.min.js");
  if(!window.JsSIP)await loadScript("https://cdn.jsdelivr.net/gh/versatica/JsSIP@3.10.1/dist/jssip.min.js");
  return !!window.JsSIP;
}

/* "SIP WebSocket disconnected." cannot say on its own whether the reverse
   proxy has no /ws route, cannot reach Asterisk's listener, or the host is
   unreachable. Ask the HTTPS endpoint behind the wss:// URL what it answers
   and report the evidence. A plain HTTP probe is not a WebSocket handshake:
   a 404 may come from the proxy OR Asterisk, and 400/426 can be normal for a
   handler that requires Upgrade and the SIP subprotocol. */
async function wssDiagnosis(wssUrl){
  let probe;
  try{probe=new URL(wssUrl)}catch{return" "+wssUrl+" is not a valid WebSocket address."}
  const isIp=/^\d{1,3}(\.\d{1,3}){3}$/.test(probe.hostname)||probe.hostname.includes(":");
  if(isIp){
    return" The WebSocket address points at a bare IP ("+probe.hostname+"): a TLS certificate cannot cover an IP literal, so every browser refuses it before connecting. Use the host this page is served from (wss://"+location.host+"/ws) or a DNS name with a valid certificate.";
  }
  probe.protocol=probe.protocol==="wss:"?"https:":"http:";
  try{
    const r=await fetch(probe.href);
    if(r.status===404)return" "+probe.href+" answered HTTP 404. This path has no working WebSocket handler: nginx may be sending /ws to the web app, or Asterisk may not have its WebSocket handler loaded. Check the active HTTPS vhost routes /ws to Asterisk and that res_http_websocket and res_pjsip_transport_websocket are loaded. Rebuilding the web app does not install a host nginx route.";
    if(r.status===400||r.status===426)return" "+probe.href+" answered HTTP "+r.status+" to a plain HTTP probe; a WebSocket handler may be reachable. Verify a real HTTP 101 upgrade with the SIP subprotocol and check nginx forwards Upgrade, Connection and Sec-WebSocket-Protocol. This probe alone cannot identify why the socket closed.";
    if(r.status===502||r.status===503||r.status===504)return" "+probe.href+" answered HTTP "+r.status+" - the reverse proxy cannot reach Asterisk's WebSocket listener: check the asterisk container is up and docker-compose publishes 127.0.0.1:8088:8088.";
    if(r.status>=500)return" "+probe.href+" answered HTTP "+r.status+" - the reverse proxy cannot reach Asterisk's WebSocket listener.";
    return" "+probe.href+" answered HTTP "+r.status+" instead of a WebSocket upgrade.";
  }catch{
    return" The WebSocket connection to "+wssUrl+" failed. The HTTP diagnostic probe was also blocked (possibly CORS on a different host); it cannot determine whether DNS, TLS, the proxy or Asterisk caused the disconnect. The default socket for this page is "+defaultWss()+".";
  }
}

/* Registration and connection resilience ---------------------------------- */
function stopKeepalive(){clearInterval(keepaliveTimer);keepaliveTimer=null}
function stopReconnectWatchdog(){clearTimeout(reconnectTimer);reconnectTimer=null}
function sendRegistrationKeepalive(){
  if(!ua)return;
  if(typeof ua.isConnected==="function"&&!ua.isConnected())return;
  try{if(typeof ua.register==="function")ua.register()}catch{}
}
function startKeepalive(){
  stopKeepalive();
  keepaliveTimer=setInterval(sendRegistrationKeepalive,KEEPALIVE_MS)
}
function ensureSipConnection(){
  if(!ua)return;
  try{
    if(typeof ua.isConnected==="function"&&!ua.isConnected()){
      // JsSIP auto-recovers with exponential backoff; this is a bounded
      // watchdog for a browser that suspended timers while the tab slept.
      ua.start()
    }else if(typeof ua.isRegistered==="function"&&!ua.isRegistered()){
      ua.register()
    }
  }catch{}
}
function scheduleReconnect(delay=RECONNECT_WATCHDOG_MS){
  stopReconnectWatchdog();
  reconnectTimer=setTimeout(()=>{reconnectTimer=null;ensureSipConnection()},delay)
}

async function connectSip(s){
  if(!(await ensureSipLibrary())){
    /* "Not loaded" alone cannot tell a stale cached page from a server that is
       running an image without the vendored stack at all, so probe the one URL
       that matters and put the answer in the error. */
    let why="the SIP stack could not be downloaded";
    try{
      const probe=await fetch("/jssip.min.js",{method:"HEAD"});
      why=probe.ok?"/jssip.min.js loaded but did not start":"/jssip.min.js answered HTTP "+probe.status+" - the server is running an image without the phone's SIP stack";
    }catch{}
    throw new Error("SIP library is not loaded: "+why+". Reload the page; if this persists, rebuild the telephony-api image - it must contain web/jssip.min.js.");
  }
  if(!s.username||!s.password||!s.domain||!s.wss)throw new Error("Enter SIP username, password and domain.");
  return new Promise((resolve,reject)=>{
    try{
      stopKeepalive();stopReconnectWatchdog();sipEverRegistered=false;
      if(ua){try{ua.stop()}catch{}ua=null}
      currentSipSettings={...s};
      const socket=new JsSIP.WebSocketInterface(s.wss);
      ua=new JsSIP.UA({
        sockets:[socket],uri:"sip:"+s.username+"@"+s.domain,password:s.password,
        // Session timers keep long WebRTC calls and NAT bindings refreshed.
        session_timers:true,session_timers_refresh_method:"UPDATE",
        register:true,register_expires:300,
        connection_recovery_min_interval:2,connection_recovery_max_interval:8
      });
      let settled=false;
      const fail=message=>{if(settled)return;settled=true;setState("Registration failed");reject(new Error(message||"SIP registration failed"))};
      ua.on("connected",()=>{
        setState(sipEverRegistered?"Reconnecting…":"Online",sipEverRegistered?"connecting":true);
        if(sipEverRegistered)scheduleReconnect(12000)
      });
      ua.on("disconnected",()=>{
        stopKeepalive();setState("Reconnecting…","connecting");
        if(sipEverRegistered)scheduleReconnect();
        if(settled)return;
        /* A refused proxy path, an unreachable listener and a dead host all
           arrive as this one event before registration - probe the endpoint
           and report the evidence without assuming which hop failed. */
        wssDiagnosis(s.wss).then(hint=>fail("SIP WebSocket disconnected."+hint))
      });
      ua.on("registered",()=>{
        sipEverRegistered=true;stopReconnectWatchdog();startKeepalive();
        setState("Ready",true);showPhone();
        $("login-status").className="login-status ok";$("login-status").textContent="Authenticated and registered.";
        if(!settled){settled=true;resolve(true)}
      });
      ua.on("unregistered",()=>{if(sipEverRegistered&&settled)setState("Reconnecting…","connecting")});
      ua.on("registrationFailed",e=>{
        if(settled){setState("Registration failed");setCallStatus("SIP registration failed. Check credentials or tap Reconnect.");return}
        fail(e.cause||"SIP authentication failed.")
      });
      ua.on("newRTCSession",e=>{
        const session=e.session;
        if(session.direction==="incoming"){
          if(currentSession){try{session.terminate()}catch{};return}
          const caller=session.remote_identity?.uri?.user||"Unknown";
          input.value=caller;showNumber();attachSession(session,true)
        }
      });
      ua.start()
    }catch(err){stopKeepalive();stopReconnectWatchdog();ua=null;reject(err)}
  })
}

async function startCall(){
  const number=cleanNumber(input.value);if(!number){input.focus();return}
  if(!ua){showLogin("Sign in to your SIP account first.");return}
  const disconnected=(typeof ua.isConnected==="function"&&!ua.isConnected())||
                     (typeof ua.isRegistered==="function"&&!ua.isRegistered());
  if(disconnected){ensureSipConnection();$("dial-hint").textContent="Reconnecting to SIP — try the call again in a moment.";return}
  if(currentSession)return;
  showNumber();playRemoteAudio();  // Unlock the media element inside the user's click.
  try{
    const session=ua.call(sipTarget(number),{mediaConstraints:MIC_CONSTRAINTS,pcConfig:iceConfig(),rtcOfferConstraints:{offerToReceiveAudio:true,offerToReceiveVideo:false}});
    attachSession(session,false)
  }catch(err){showDialError("Could not start call: "+(err?.message||err))}
}
$("call-btn").onclick=startCall;

$("answer-btn").onclick=()=>{
  const session=currentSession;if(!session)return;
  stopRingtone();
  playRemoteAudio();  // The answer gesture is the best chance to unlock audio.
  setCallStatus("Preparing answer… Allow microphone access if prompted.");setCallPhase("answering");
  $("incoming-actions").classList.add("hidden");$("hangup-btn").classList.remove("hidden");$("active-label").textContent="Answering";
  startPreparationTimer(session);
  try{
    session.answer({mediaConstraints:MIC_CONSTRAINTS,pcConfig:iceConfig(),rtcAnswerConstraints:{offerToReceiveAudio:true,offerToReceiveVideo:false}});
    // Some JsSIP builds create the peer connection during answer(); bind it
    // even if the peerconnection event was emitted before this returned.
    if(currentSession===session)attachRemoteAudio(session)
  }catch(e){if(currentSession===session)endCall("Could not answer: "+(e?.message||e),true,"failed")}
};
$("decline-btn").onclick=()=>endCall("Call declined",true,"declined");
$("hangup-btn").onclick=()=>endCall("Call ended",true,"completed");
$("mute-btn").onclick=()=>{
  if(!currentSession||held||remoteHeld)return;
  try{
    const next=!muted;
    if(next)currentSession.mute({audio:true});else currentSession.unmute({audio:true});
    muted=next;$("mute-btn").classList.toggle("active",muted)
  }catch{setCallStatus("Could not change microphone mute. Try again.")}
};
$("hold-btn").onclick=()=>{
  const session=currentSession;if(!session||!currentCallAnswered||holdNegotiating)return;
  holdNegotiating=true;updateHoldUi();
  try{
    const done=()=>{if(currentSession===session){holdNegotiating=false;updateHoldUi()}};
    const accepted=held?session.unhold({},done):session.hold({},done);
    if(accepted===false){holdNegotiating=false;updateHoldUi();setCallStatus("Hold is not ready yet — try again.")}
  }catch{
    holdNegotiating=false;updateHoldUi();setCallStatus("Could not change hold — try again.")
  }
};
/* In-call DTMF: a real softphone must be able to navigate an IVR without
   leaving the call screen. The same keys work from the physical keyboard. */
function sendDtmf(tone){
  if(!currentSession||!/^[0-9*#]$/.test(String(tone)))return;
  try{if(typeof currentSession.sendDTMF==="function")currentSession.sendDTMF(String(tone))}catch{}
  const key=doc.querySelector(`#dtmf-panel [data-dtmf="${tone}"]`);
  if(key){key.classList.add("pressed");setTimeout(()=>key.classList.remove("pressed"),120)}
}
$("dtmf-btn").onclick=()=>{
  const panel=$("dtmf-panel"),open=panel.classList.toggle("hidden")===false;
  $("dtmf-btn").classList.toggle("active",open);
  $("dtmf-btn").setAttribute("aria-expanded",open?"true":"false")
};
doc.querySelectorAll("#dtmf-panel [data-dtmf]").forEach(key=>key.onclick=()=>sendDtmf(key.dataset.dtmf));
$("enable-audio-btn").onclick=()=>{if(audioPlayPending)playRemoteAudio();if(holdAudioBlocked)playHoldMusic(currentSession)};

$("login-form").onsubmit=async e=>{
  e.preventDefault();
  const domain=$("login-domain").value.trim().replace(/^https?:\/\//,"").replace(/\/$/,"");
  const s={...settings(),username:$("login-username").value.trim(),password:$("login-password").value,domain,wss:$("login-wss").value.trim()||defaultWss()};
  if(!s.username||!s.password||!s.domain)return;
  saveSettings(s);setLoginBusy(true);$("login-status").className="login-status";$("login-status").textContent="Connecting to SIP server…";
  try{await connectSip(s)}catch(err){$("login-status").className="login-status error";$("login-status").textContent=err.message||"Authentication failed.";setState("Offline");stopKeepalive();stopReconnectWatchdog();sipEverRegistered=false;try{if(ua)ua.stop()}catch{}ua=null}
  finally{setLoginBusy(false)}
};

$("settings-btn").onclick=()=>{
  const s=settings();
  $("sip-extension").value=s.extension||"";
  $("sip-username").value=s.username||"";
  $("sip-domain").value=s.domain||"";
  $("sip-wss").value=s.wss||defaultWss();
  $("api-token").value=s.apiToken||"";
  settingsDialog.showModal()
};
$("connect-btn").onclick=async()=>{
  const old=settings(),domain=$("sip-domain").value.trim().replace(/^https?:\/\//,"").replace(/\/$/,"");
  const s={...old,extension:$("sip-extension").value.trim(),username:$("sip-username").value.trim(),domain,
           wss:$("sip-wss").value.trim()||defaultWss(),apiToken:$("api-token").value.trim()};
  saveSettings(s);$("settings-status").className="settings-status";$("settings-status").textContent="Reconnecting…";
  try{await connectSip(s);$("settings-status").className="settings-status ok";$("settings-status").textContent="Phone connected."}catch(err){$("settings-status").className="settings-status error";$("settings-status").textContent=err.message}
};
$("logout-btn").onclick=()=>{
  stopKeepalive();stopReconnectWatchdog();sipEverRegistered=false;
  try{if(ua)ua.stop()}catch{}ua=null;handoff=null;iceServers=DEFAULT_ICE_SERVERS;
  currentSession=null;stopRingtone();stopRingback();remoteHeld=false;held=false;holdNegotiating=false;clearPreparationTimer();if(currentIceCleanup)currentIceCleanup();currentIceCleanup=null;resetRemoteAudio();clearInterval(timer);stopQualityWatch();
  sessionStorage.removeItem(secretKey);localStorage.removeItem(storeKey);settingsDialog.close();setState("Offline");showLogin("You have been logged out.");$("login-password").focus()
};
$("refresh-recents").onclick=loadRecents;
$("contacts-btn").onclick=()=>nav("contacts-view");
$("sms-from").onchange=()=>{$("sms-to").focus()};
$("add-contact").onclick=()=>{
  const name=prompt("Contact name"),phone=prompt("Phone number");if(!name||!phone)return;
  const rows=JSON.parse(localStorage.getItem(contactsKey)||"[]");rows.push({name,phone});localStorage.setItem(contactsKey,JSON.stringify(rows));renderContacts()
};
function renderContacts(){
  const rows=JSON.parse(localStorage.getItem(contactsKey)||"[]"),box=$("contacts-list");box.innerHTML="";$("contacts-empty").classList.toggle("hidden",!!rows.length);
  rows.forEach(r=>{const el=doc.createElement("div");el.className="list-item";el.innerHTML='<div class="avatar">'+escapeHtml((r.name||"?")[0].toUpperCase())+'</div><div class="item-main"><strong>'+escapeHtml(r.name)+'</strong><small>'+escapeHtml(r.phone)+'</small></div><button class="quick-call">☎</button>';el.querySelector("button").onclick=()=>{input.value=r.phone;showNumber();nav("dialer-view");startCall()};box.appendChild(el)})
}
window.addEventListener("beforeinstallprompt",e=>{e.preventDefault();deferredInstall=e;installBtn.classList.remove("hidden")});
installBtn.onclick=async()=>{if(!deferredInstall)return;deferredInstall.prompt();await deferredInstall.userChoice;deferredInstall=null;installBtn.classList.add("hidden")};
window.addEventListener("appinstalled",()=>installBtn.classList.add("hidden"));
/* Mobile and laptop browsers throttle timers in background tabs. Recover the
   signalling connection as soon as the network or the tab becomes active,
   instead of waiting for a call that Asterisk can no longer deliver. */
window.addEventListener("online",()=>{if(ua)ensureSipConnection()});
window.addEventListener("offline",()=>{stopKeepalive();setState("Offline")});
window.addEventListener("beforeunload",()=>{stopRingtone();stopRingback()});
doc.addEventListener("visibilitychange",()=>{if(!doc.hidden&&ua)ensureSipConnection()});
if("serviceWorker" in navigator)navigator.serviceWorker.register("/sw.js").catch(()=>{});

const fromConsole=new URLSearchParams(location.search).get("connect")==="extension"&&!!window.opener;
const saved=settings();
$("login-username").value=saved.username||"";
$("login-domain").value=saved.domain||"";
$("login-wss").value=saved.wss||"";
renderContacts();loadRecents();showNumber();setState("Offline");
if(!fromConsole&&saved.username&&saved.domain&&saved.password){
  $("login-status").textContent="Previous SIP session found. Reconnecting…";
  connectSip(saved).catch(()=>showLogin("Please sign in again.",true));
}

/* Opened from the admin console's Softphone button (`/phone?connect=extension`).
   The console hands this window one extension's sign-in by postMessage - never in
   the URL - and only from the window that opened it. A previous phone session in
   this browser is not reused. Until that sign-in arrives the window says so; if it
   never does, the sign-in form is offered instead of a spinner that never stops. */
let consoleHandoffSeen=false;
if(fromConsole){
  showConsoleScreen("Softphone","Waiting for the EngineerIP console to sign this window in…");
  window.addEventListener("message",event=>{
    if(event.source!==window.opener||event.origin!==location.origin)return;
    const m=event.data||{};
    if(m.type==="eip-softphone:connect"&&m.sip_username&&m.sip_password){consoleHandoffSeen=true;startConsoleSession(m)}
  });
  setTimeout(()=>{if(!consoleHandoffSeen&&!ua)showLogin("The console did not sign this window in. Enter the extension's SIP details here, or close this window.",true)},15000);
  window.opener.postMessage({type:"eip-softphone:ready"},location.origin);
}
async function startConsoleSession(m){
  const label=m.label||m.sip_username;
  // The console may hand over the platform's ICE servers (its own STUN/TURN);
  // without them the built-in STUN list applies.
  iceServers=Array.isArray(m.iceServers)&&m.iceServers.length?m.iceServers:DEFAULT_ICE_SERVERS;
  handoff={extension:m.extension||"",username:m.sip_username,password:m.sip_password,domain:m.domain,wss:m.wss||defaultWss(),apiToken:""};
  try{if(ua)ua.stop()}catch{}ua=null;
  showConsoleScreen(label,`Signing in as ${label}…`);
  try{await connectSip(handoff);doc.title=`Softphone · ${label}`;$("brand-title").textContent=label}
  catch(err){showLogin(err.message||"Could not sign this extension in.",true)}
}
