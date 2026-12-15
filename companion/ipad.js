(() => {
// Only a newly opened exact source can establish a binding. Never reconstruct
// it from a persisted tab token, a recovered window or a post-navigation URL.
const bindings = new WeakMap();
const launches = new Map();
globalThis.consumeIpadLaunch = async command => {
  const accept = launches.get(command.ipadReceipt);
  launches.delete(command.ipadReceipt);
  return !!accept && await accept(command);
};
const changes = ['onBeforeNavigate','onCommitted','onHistoryStateUpdated','onReferenceFragmentUpdated'];
globalThis.openForSharing = async (record, options) => {
  // Firefox may dispatch commits before windows.create resolves. Replay only
  // the new tab's events and never inject into another tab during discovery.
  const queued = [], frames = new Map(), pending = new Set();
  let id, windowId, sealed = false, disposed = false;
  function observe(kind, event) {
    if (disposed) return;
    if (id === undefined) return queued.push([kind,event]);
    if (event.tabId !== id) return;
    const {frameId,url} = event;
    if (kind === 'onCompleted') {
      if (frameId !== 0) return;
      if (sealed || pending.size || frames.get(0)!==url) return dispose();
      sealed = true;
      acquire().catch(dispose);
      return;
    }
    // Permit the first load of each initial frame only. Any subsequent
    // navigation (including same-document changes) permanently retires it.
    if (sealed || frames.has(frameId) || (frameId!==0 && !frames.has(0))) return dispose();
    if (kind === 'onBeforeNavigate' && !pending.has(frameId)) {
      pending.add(frameId);
      return;
    }
    if (kind !== 'onCommitted' || (frameId===0 && url!==options.url)) return dispose();
    pending.delete(frameId);
    frames.set(frameId,url);
  }
  async function acquire() {
    const initial = new Map([...frames].filter(([,url])=>frameOk(url)));
    if (!initial.has(0)) return dispose();
    const key = crypto.randomUUID();
    const rows = await browser.scripting.executeScript({
      target:{tabId:id,frameIds:[...initial.keys()]},args:[key],
      func:nonce=>{
        if (globalThis.__ipadDocument) return null;
        globalThis.__ipadDocument = nonce;
        return location.href;
      }
    });
    if (disposed || rows.length!==initial.size) return dispose();
    const observed = new Map(rows.map(row=>[row.frameId,row.result]));
    for (const [frameId,url] of initial) if (observed.get(frameId)!==url) return dispose();
    const binding = {key,initial};
    bindings.set(record,()=>record.tabId===id && record.windowId===windowId && binding);
  }
  const listeners = [...changes,'onCompleted'].map(kind=>[browser.webNavigation[kind],observe.bind(null,kind)]);
  function removed(tabId) { if (tabId===id) dispose(); }
  function dispose() {
    disposed = true;
    bindings.delete(record);
    listeners.forEach(([event,fn])=>event.removeListener(fn));
    browser.tabs.onRemoved.removeListener(removed);
  }
  listeners.forEach(([event,fn])=>event.addListener(fn));
  browser.tabs.onRemoved.addListener(removed);
  try {
    const w = await browser.windows.create(options);
    id = w.tabs?.[0]?.id ?? (await browser.tabs.query({windowId:w.id}))[0]?.id;
    windowId = w.id;
    if (!Number.isInteger(id)) dispose();
    else for (const args of queued.splice(0)) observe(...args);
    return w;
  } catch (e) { dispose(); throw e; }
};
function frameHealth(probe) {
  const videos = [...document.querySelectorAll('video')];
  const player = videos[0];
  if (!globalThis.__ipadPin || globalThis.__ipadPin.player !== player ||
      globalThis.__ipadPin.src !== player?.currentSrc || globalThis.__ipadPin.object !== player?.srcObject)
    globalThis.__ipadPin = {player,src:player?.currentSrc,object:player?.srcObject,key:crypto.randomUUID()};
  return {documentKey:globalThis.__ipadDocument,key:globalThis.__ipadPin.key,managed:globalThis.__streamKeeperContentLoaded === true, url:location.href,
    probe, count:videos.length,
    area:Math.max(0,...videos.map(v=>v.videoWidth*v.videoHeight))};
}

// Only an isolated Streaming document can supply the private upload port.
const streamingOrigin = 'https://gwaihir.bhackerb.com';
const consent = {data_collection:['websiteContent']};
function streamingPage(value) {
  if (!URL.canParse(value)) return false;
  const url = new URL(value);
  return url.origin === streamingOrigin && url.pathname === '/sports/streams';
}
browser.runtime.onConnect.addListener(port => {
  if (port.name !== 'ipad-v1') return;
  const {tab,frameId,url,id} = port.sender;
  if (id !== browser.runtime.id || frameId !== 0 || !tab || !streamingPage(url) || tab.url !== url)
    return port.disconnect();
  let ended = false;
  const close = reason => {
    if (ended) return;
    ended = true;
    expire();
    try { port.postMessage({error:reason}); } catch {}
    port.disconnect();
  };
  port.onDisconnect.addListener(()=>{ ended = true; });
  let chooser, session;
  function expire() {
    if (chooser === undefined) return;
    globalThis.ipadChoices.delete(chooser);
    try { session?.expire?.(); } catch {}
    browser.tabs.onRemoved.removeListener(removed);
  }
  function removed(id) { if (id===chooser) { expire(); close('cancelled'); } }
  port.onDisconnect.addListener(expire);
  async function select(payload) {
    const {games,catalog=[],digest} = Array.isArray(payload)?{games:payload}:payload;
    port.onMessage.removeListener(select);
    try {
      if (!await browser.permissions.contains(consent)) return close('consent');
      const records = await owned();
      const current = await browser.tabs.get(tab.id);
      if (ended || current.url !== url || !current.active || current.status !== 'complete' ||
          !Array.isArray(games)) return close('selection');
      const entries = new Map();
      for (const {stream_id,team,url:source} of games) {
        if (ended || !await browser.permissions.contains(consent)) return close('consent');
        const record = records[stream_id];
        if (!/^[a-zA-Z0-9_-]{1,180}$/.test(stream_id) || !team || /[\p{Cc}\p{Cf}]/u.test(team) ||
            !record?.token || record.parked || record.label !== team || record.url !== source ||
            !bindings.get(record)?.() || record.tabId===tab.id ||
            Object.values(records).filter(r=>r.tabId===record.tabId).length!==1) continue;
        const pin = await snapshot(record).catch(()=>null);
        if (pin) entries.set(stream_id,{record,pin,team,stream_id,source});
      }
      if (ended || (!entries.size && !catalog.length)) return close('selection');
      // Register before navigating, so a fast extension page cannot miss its session.
      chooser = (await browser.tabs.create({url:'about:blank'})).id;
      if (ended) return;
      session = {catalog,games:[...entries.values()].map(({team,stream_id})=>({team,stream_id})),
        async choose(id, pair) {
          if (ended || globalThis.ipadChoices.get(chooser)!==session) return;
          expire();
          try {
            const gym = id===null && pair && catalog.length;
            let entry = entries.get(id);
            const page = await browser.tabs.get(chooser);
            if ((!gym && !entry) || !page.active || page.url!==browser.runtime.getURL('choose.html')) return close('selection');
            await browser.tabs.update(tab.id,{active:true});
            await browser.tabs.remove(chooser);
            if (ended) return;
            if (gym) {
              const revoke = () => close('consent');
              browser.permissions.onRemoved.addListener(revoke);
              port.onDisconnect.addListener(()=>browser.permissions.onRemoved.removeListener(revoke));
              const deadline = Date.now()+4*3600000;
              async function accept(message) {
                port.onMessage.removeListener(accept);
                try {
                  id = message.id;
                  const game = catalog.find(g=>g.id===id);
                  const record = (await owned())[id];
                  if (!game || !record || record.label!==game.title || record.parked ||
                      record.url!==message.source || !record.token || record.tabId===tab.id ||
                      Date.now()>=deadline || !await browser.permissions.contains(consent)) return close('selection');
                  entry = entries.get(id);
                  if (message.opened===true) {
                    if (message.receipt!==receipt) return close('receipt');
                    if (entry || !message.receipt || record.ipadReceipt!==message.receipt) return close('receipt');
                    const pin = await snapshot(record);
                    if (!pin) return close('player');
                    entry = {pin,record,source:record.url,team:record.label};
                  }
                  if (!entry || entry.record!==record || ended) return close('selection');
                  port.onMessage.addListener(verify);
                  port.postMessage({selected:id});
                } catch { close('selection'); }
              }
              port.onMessage.addListener(accept);
              const receipt = crypto.randomUUID().replaceAll('-','');
              launches.set(receipt,async command=>{
                const publisher = await browser.tabs.get(tab.id);
                return publisher.active && publisher.url===url && await browser.permissions.contains(consent) &&
                  !ended && Date.now()<deadline && !entries.has(command.stream_id) &&
                  catalog.some(g=>g.id===command.stream_id && g.title===command.label);
              });
              port.onDisconnect.addListener(()=>launches.delete(receipt));
              port.postMessage({gym:digest,pair,receipt});
              return;
            }
            async function verify(message) {
              port.onMessage.removeListener(verify);
              try {
                const publisher = await browser.tabs.get(tab.id);
                if (ended || message!=='verified' || publisher.url!==url || !publisher.active ||
                    entry.record.url!==entry.source || entry.record.label!==entry.team ||
                    !await browser.permissions.contains(consent) || ended) return close('selection');
                shareGame(id,entry.record,port,close,entry.pin);
              } catch { close('selection'); }
            }
            port.onMessage.addListener(verify);
            port.postMessage({selected:id, pair});
          } catch { close('selection'); }
        }};
      globalThis.ipadChoices.set(chooser,session);
      browser.tabs.onRemoved.addListener(removed);
      await browser.tabs.update(chooser,{url:browser.runtime.getURL('choose.html')});
    } catch { expire(); close('preflight'); }
  }
  port.onMessage.addListener(select);
});

globalThis.ipadChoices = new Map();
async function snapshot(record) {
  const binding = bindings.get(record)?.();
  if (!binding) return;
  const tabId = record.tabId;
  const tab = await browser.tabs.get(tabId);
  if (tab.status!=='complete' || tab.url!==markedURL(record) || !await provesTab(tab,record)) return;
  const frames = (await browser.webNavigation.getAllFrames({tabId})).filter(f=>frameOk(f.url));
  if (frames.length!==binding.initial.size || frames.some(f=>binding.initial.get(f.frameId)!==f.url)) return;
  const rows = await browser.scripting.executeScript({
    target:{tabId,frameIds:frames.map(f=>f.frameId)},func:frameHealth,args:[crypto.randomUUID()]
  });
  if (bindings.get(record)?.()!==binding || rows.length!==frames.length) return;
  const byFrame = new Map(rows.map(({frameId,result})=>[frameId,result]));
  if (!byFrame.has(0) || frames.some(f=>{
    const row = byFrame.get(f.frameId);
    return !row?.key || row.documentKey!==binding.key || !row.managed || row.url!==f.url;
  })) return;
  const [primary,next] = rows.filter(row=>row.result.area>0).sort((a,b)=>b.result.area-a.result.area);
  if (!primary || primary.result.count!==1 || primary.result.area===next?.result.area) return;
  return {binding,byFrame,primary:primary.frameId,token:record.token,session:record.session_id};
}

function shareGame(streamId, record, publisherPort, close, pin) {
  const {tabId, token, windowId} = record;
  const publisher = publisherPort.sender.tab.id;
  let frameId = pin.primary;
  const ticket = crypto.randomUUID();
  const revision = record.audioRevision, session = record.session_id;
  let cancelled = false, frameURL, topURL, tabMuted, primaryArea;
  let started = false, stage = 'selection';
  const navigation = event => {
    if (event.tabId === publisher) stop('publisher-navigation');
    if (event.tabId === tabId) stop(event.frameId === 0 ? 'top-navigation' :
      event.frameId === frameId ? 'player-navigation' : 'other-frame-navigation');
  };
  const events = ['onBeforeNavigate','onCommitted','onHistoryStateUpdated','onReferenceFragmentUpdated']
    .map(key => browser.webNavigation[key]);
  async function check() {
    const records = await owned();
    const tab = await browser.tabs.get(tabId);
    const frames = await browser.webNavigation.getAllFrames({tabId});

    if (token!==pin.token || session!==pin.session || bindings.get(record)?.()!==pin.binding || tab.url!==markedURL(record) || cancelled || record.parked || record.windowId !== windowId || records[streamId] !== record || record.token !== token || record.tabId !== tabId ||
        record.session_id !== session || record.audioRevision !== revision) return stop('ownership-changed');
    if (typeof tab.mutedInfo?.muted !== 'boolean' ||
        Object.values(records).filter(r => r.tabId === tabId).length !== 1 ||
        tab.windowId !== windowId || tab.status !== 'complete') return stop('tab-state');

    if (!await provesTab(tab,record)) return stop('ownership-proof');
    const eligible = frames.filter(f=>frameOk(f.url));
    // Firefox can round clocks differently across isolated worlds. Bind each
    // measurement to this invocation and time the full round trip locally.
    const probe = crypto.randomUUID();
    const before = performance.now();
    const rows = await browser.scripting.executeScript({
      target:{tabId,frameIds:eligible.map(f=>f.frameId)}, func:frameHealth, args:[probe]
    });
    const elapsed = performance.now()-before;
    if (rows.length !== pin.byFrame.size || rows.length !== eligible.length) return stop('frame-missing');
    if (!Number.isFinite(elapsed) || elapsed < 0 || elapsed >= 6000) return stop('frame-timeout');
    const candidates = [];
    for (const f of eligible) {
      const health = rows.find(row=>row.frameId===f.frameId)?.result;
      if (!health?.managed || health.documentKey!==pin.binding.key || !health.key || pin.byFrame.get(f.frameId)?.key!==health.key || pin.byFrame.get(f.frameId)?.url!==f.url) return stop(f.frameId === frameId ? 'player-unmanaged' : 'other-frame-unmanaged');
      if (health.url !== f.url || health.probe !== probe || !Number.isFinite(health.area)) return stop('frame-stale');
      if (health.area > 0) candidates.push({id:f.frameId,...health});
    }
    candidates.sort((a,b)=>b.area-a.area);
    const [primary, next] = candidates;
    if (!primary) return stop('no-player');
    const frame = frames.find(f => f.frameId === frameId);
    if (primary.id !== frameId || primary.count !== 1 || primary.area === next?.area) return stop('primary-ambiguous');
    primaryArea ??= primary.area;
    tabMuted ??= tab.mutedInfo.muted;
    frameURL ??= frame.url;
    topURL ??= tab.url;
    if (primaryArea !== primary.area) return stop('area-changed');
    if (tabMuted !== tab.mutedInfo.muted) return stop('mute-changed');
    if (frameURL !== frame.url || topURL !== tab.url) return stop('url-changed');
    return !cancelled && record.tabId === tabId && record.windowId === windowId &&
      record.session_id === session && Object.values(records).filter(r=>r.tabId===tabId).length === 1 &&
      records[streamId] === record &&
      record.token === token && record.audioRevision === revision && !record.parked;
  }
  // Only extension ports in the two selected documents. No page messaging.
  let source, sink, deadline, lifetime, pending = false;
  function stop(stopped) {
    if (cancelled) return;
    cancelled = true;
    browser.permissions.onRemoved.removeListener(revoked);
    close(stopped);
    clearTimeout(deadline);
    clearTimeout(lifetime);
    browser.runtime.onConnect.removeListener(connect);
    events.forEach(event => event.removeListener(navigation));
    source?.disconnect();
  }
  function revoked(change) {
    if (change.data_collection?.includes('websiteContent')) stop('consent');
  }
  function renew() {
    clearTimeout(deadline);
    deadline = setTimeout(()=>stop('watchdog'), 12000);
  }
  function connect(port) {
    if (port !== publisherPort && port.name !== ticket) return;
    const {tab, frameId:id, url} = port.sender;
    port.onDisconnect.addListener(()=>stop(port === sink ? 'publisher-disconnected' : 'recorder-disconnected'));
    if (port === publisherPort) {
      sink = port;
      stage = 'start-post';
      port.onMessage.addListener(async message => {
        try {
          if (cancelled) return;
          if (message === 'ready' && !started) {
            started = true;
            if (!await check()) return stop('ownership-changed');
            stage = 'recorder-injection';
            const rows = await browser.scripting.executeScript({
              target:{tabId,frameIds:[frameId]}, func:recordGame, args:[ticket,frameURL,pin.byFrame.get(frameId).key]
            });
            if (rows[0]?.result !== true) return stop('recorder-injection');
            if (!source) stage = 'recorder-port';
          } else if (message === 'ack' && pending && stage === 'chunk-post') {
            stage = 'recording';
            pending = false;
            renew();
            source.postMessage('ack');
          } else stop('publisher-protocol');
        } catch { stop('publisher-handler'); }
      });

    } else if (sink && started && !source && tab?.id === tabId && id === frameId && url === frameURL) {
      source = port;
      stage = 'recorder-begin';
      port.onMessage.addListener(async bytes => {
        try {
          if (cancelled) return;
          if (bytes === 'recording' && stage === 'recorder-begin') {
            stage = 'first-data';
            return;
          }
          if (['video-invalid','video-event','capture','tracks','track-change','recorder-create',
               'recorder-start','recorder-error','recorder-stop','queue-limit','read-data'].includes(bytes))
            return stop(bytes);
          if (pending || !(bytes instanceof ArrayBuffer) || !bytes.byteLength || bytes.byteLength > 2097152)
            return stop('chunk-invalid');
          pending = true;
          if (!await check() || cancelled) return stop('ownership-changed');
          stage = 'chunk-post';
          sink.postMessage(bytes);
        } catch { stop('recorder-handler'); }
      });
      source.postMessage('begin');
    } else stop('port-sender');
  }
  async function setup() {
    events.forEach(event => event.addListener(navigation));
    browser.runtime.onConnect.addListener(connect);
    renew();
    lifetime = setTimeout(()=>stop('lifetime'), 6*3600000);
    browser.permissions.onRemoved.addListener(revoked);
    connect(publisherPort);
    if (!await browser.permissions.contains(consent) || !await check() || cancelled || bindings.get(record)?.()!==pin.binding) return stop('preflight');
    sink.postMessage('begin');
  }
  setup().catch(()=>stop('setup'));
}

// Runs only in the chosen companion content world.
function recordGame(ticket, url, key) {
  const port = browser.runtime.connect({name:ticket});
  const [video] = document.querySelectorAll('video');
  const src = video?.currentSrc, object = video?.srcObject;
  const pin = globalThis.__ipadPin;
  const valid = () => pin?.key===key && pin.player===video && pin.src===src && pin.object===object &&
    video?.isConnected && location.href === url &&
    document.querySelectorAll('video').length === 1 && !video.mediaKeys &&
    video.currentSrc === src && video.srcObject === object &&
    video.videoWidth && !video.paused && !video.ended;
  let stream, recorder, ended = false, sending = false, size = 0;
  const queue = [];
  const events = ['emptied','loadstart','pause','ended','encrypted','abort','error'];
  const observer = new MutationObserver(() => { if (!valid()) stop('video-invalid'); });
  function stop(reason) {
    if (ended) return;
    ended = true;
    observer.disconnect();
    events.forEach(e => video?.removeEventListener(e, stop));
    window.removeEventListener('pagehide', stop);
    if (recorder && recorder.state !== 'inactive') recorder.stop();
    stream?.getTracks().forEach(t => t.stop());
    queue.length = 0;
    try { port.postMessage(typeof reason === 'string' ? reason : 'video-event'); }
    catch { port.disconnect(); }
  }
  async function pump() {
    if (ended || sending || !queue.length) return;
    sending = true;
    try {
      const bytes = await queue[0].arrayBuffer();
      if (!ended && valid()) port.postMessage(bytes);
      else stop('video-invalid');
    } catch { stop('read-data'); }
  }
  port.onDisconnect.addListener(stop);
  port.onMessage.addListener(message => {
    if (ended) return;
    if (message === 'begin') return begin();
    size -= queue.shift().size;
    sending = false;
    pump();
  });
  function begin() {
    let step = 'capture';
    try {
      if (ended || !valid()) return stop('video-invalid');
      window.addEventListener('pagehide', stop);
      events.forEach(e => video.addEventListener(e, stop));
      observer.observe(document,{subtree:true,childList:true,attributes:true,attributeFilter:['src']});
      stream = video.captureStream ? video.captureStream() : video.mozCaptureStream();
      if (stream.getAudioTracks().length !== 1 || stream.getVideoTracks().length !== 1) return stop('tracks');
      stream.onaddtrack = stream.onremovetrack = () => stop('track-change');
      stream.getTracks().forEach(t => t.onended = stream.onremovetrack);
      step = 'recorder-create';
      recorder = new MediaRecorder(stream,{mimeType:'video/webm;codecs=vp8,opus',videoBitsPerSecond:1800000});
      recorder.onstop = () => stop('recorder-stop');
      recorder.onerror = () => stop('recorder-error');
      recorder.ondataavailable = ({data}) => {
        if (ended || !data.size) return;
        size += data.size;
        if (!valid()) return stop('video-invalid');
        if (data.size > 2097152 || size > 8388608 || queue.length >= 8) return stop('queue-limit');
        queue.push(data);
        pump();
      };
      step = 'recorder-start';
      recorder.start(1000);
      port.postMessage('recording');
    } catch { stop(step); }
  }
  return true;
}
})();
