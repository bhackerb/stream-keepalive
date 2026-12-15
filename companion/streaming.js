// The page supplies display labels only. Never accept a page message, URL,
// native command, or relay credential. This world owns the publisher session.
(() => {
  const origin = 'https://gwaihir.bhackerb.com';
  const here = () => window === top && location.origin === origin && location.pathname === '/sports/streams';
  const byId = id => document.getElementById('sk-ipad-'+id);
  let current;
  function render() {
    if (current && (!here() || current.status !== byId('status') || current.stop !== byId('stop')))
      current.end('Streaming page changed.');
    if (!here() || !byId('stop') || !byId('status')) return;
    byId('stop').disabled = !current;
    for (const button of document.querySelectorAll('#sk-ipad-games > button[data-launch]'))
      button.disabled = !!current;
  }
  new MutationObserver(render).observe(document,{childList:true,subtree:true});
  render();
  window.addEventListener('pagehide',()=>current?.end('Sharing stopped.'));
  document.addEventListener('click', event => {
    if (!event.isTrusted || !here() || !navigator.userActivation.isActive || event.button !== 0) return;
    const button = event.target;
    if (button === current?.stop) return current.end('Sharing stopped.');
    if (current || !button.matches?.('#sk-ipad-games > button[data-launch]') || button.disabled ||
        document.visibilityState !== 'visible' || !document.hasFocus()) return;
    let expires = Date.now()+60000, secret;
    let team = 'Companion', games, binding = {};

    const status = byId('status'), stop = byId('stop');
    if (!status || !stop) return;
    let port, owner = '', sequence = 0, ended = false, timer;
    current = {status,stop,end};
    render();
    const say = message => { status.textContent = team+' · '+message; };
    say('Checking game…');
    function end(message) {
      if (ended) return;
      ended = true;
      clearTimeout(timer);
      if (secret && !owner) picker('cancel').catch(()=>{});
      current = null;
      port?.disconnect();
      if (owner) post('stop').catch(()=>{});
      say(message);
      render();
    }
    async function post(path,body) {
      const result = await fetch(origin+'/api/sports/display/'+path,{
        method:'POST',credentials:'same-origin',redirect:'error',cache:'no-store',
        headers:{...(path==='start' ? binding : {}),'X-Display':'publish','X-Session':owner,'X-Sequence':String(sequence),'X-Display-Readiness':'1'},
        signal:AbortSignal.timeout(5000),keepalive:path==='stop',body
      });
      if (result.status !== (path==='start'?201:204)) throw result.status;
      return result;
    }
    async function picker(action,headers={}) {
      const result = await fetch(origin+'/api/sports/display/picker/'+action,{
        method:'POST',credentials:'same-origin',redirect:'error',cache:'no-store',
        headers:{'X-Display':'publish',...(secret?{'X-Picker-Secret':secret}:{}),...headers},
        signal:AbortSignal.timeout(action==='poll'?42000:12000)
      });
      if (!result.ok) throw result.status;
      return result.json();
    }
    async function receive(data) {
      if (ended) return;
      if (!here()) return end('Sharing stopped.');
      if (data?.error) return end(data.error==='consent' ?
        'Allow iPad sharing in Companion preferences.' : 'Sharing stopped ('+data.error+'). Check the game and retry.');
      try {
        if (data?.pair) {
          if (!/^[a-f0-9]{16}$/.test(data.pair)) throw Error();
          if (data.gym) {
            clearTimeout(timer);
            expires = Date.now()+4*3600000;
            timer = setTimeout(()=>end('Gym permission expired.'),4*3600000);
          }
          secret = (await picker('register',{'X-Picker-Pair':data.pair,...(data.gym?
            {'X-Picker-List':data.gym,'X-Launch-Receipt':data.receipt}:{'X-Game-Id':data.selected})})).secret;
          if (ended) return await picker('cancel');
          say('Waiting for paired iPad request. Keep Streaming active.');
          while (!ended && here() && Date.now()<expires) {
            if (document.hidden) return end('Keep Streaming active.');
            const result = await picker('poll');
            if (ended || !here() || Date.now()>=expires) return;
            if (result.waiting) {
              await new Promise(resolve=>setTimeout(resolve,3000));
              continue;
            }
            if (!result.id || (!data.gym && result.id!==data.selected)) throw Error();
            if (data.gym) {
              const deadline = Math.min(expires,Date.now()+45000);
              while (!ended && here() && Date.now()<deadline) {
                games = await list();
                const row = games.find(g=>g.stream_id===result.id);
                if (row) return port.postMessage({...result,source:row.url});
                await new Promise(resolve=>setTimeout(resolve,2000));
              }
              return end('Playback unavailable.');
            }
            break;
          }
        }
        if (data?.selected) {
          const game = games.find(row=>row.stream_id===data.selected);
          if (secret) {
            const {claim} = await picker('claim',{'X-Game-Id':data.selected});
            if (!claim) throw Error();
            binding = {'X-Picker-Claim':claim,'X-Game-Id':data.selected};
          }
          const fresh = (await list()).find(row=>row.stream_id===data.selected);
          if (ended || Date.now()>=expires || !game || !fresh || game.started_at!==fresh.started_at || game.url!==fresh.url ||
              game.team!==fresh.team || !here()) return end('Game changed. Refresh and retry.');
          clearTimeout(timer);
          timer = setTimeout(()=>end('No playable stream after 30 seconds. Try again.'),30000);
          team = game.team;
          port.postMessage('verified');
          return;
        }
        if (data==='begin' && !owner) {
          owner = await (await post('start')).text();
          if (!/^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/.test(owner)) { owner=''; throw Error(); }
          if (ended) return await post('stop');
          say('Starting capture…');
          port.postMessage('ready');
          return;
        }
        if (!owner || !(data instanceof ArrayBuffer)) throw Error();
        const response = await post('chunk',data);
        if (ended) return;
        sequence++;
        if (response.headers.get('X-Display-Live')==='1') {
          clearTimeout(timer);
          say('Live on relay. Tap Play live in Safari.');
        } else say('Accepted. Preparing Safari playback…');
        port.postMessage('ack');
      } catch (error) {
        end(error===409 && !owner ? 'Relay busy. Stop the existing share first.' :
          error===403 ? 'Sign in to Gwaihir and retry.' : 'Relay failed. Check sign-in and retry.');
      }
    }
    async function list() {
      const result = await fetch(origin+'/api/sports/stream-keeper?device=ben-laptop',{
        credentials:'same-origin',redirect:'error',cache:'no-store',signal:AbortSignal.timeout(5000)
      });
      const device = await result.json();
      if (!result.ok || !here() || device.configured===false || device.device!=='ben-laptop' ||
          !device.online || device.control_mode!=='regular' || !device.browser_connections?.firefox) return [];
      return device.streams.filter(row=>Number.isFinite(row.started_at) && row.browser==='firefox' &&
        row.parked===false && row.health?.state==='PLAYING' &&
        device.streams.filter(other=>other.stream_id===row.stream_id).length===1)
        .map(({stream_id,team,url,started_at})=>({stream_id,team,url,started_at}));
    }
    async function start() {
      games = await list();
      if (ended) return;
      let catalog=[],digest;
      try {
        const response = await fetch(origin+'/api/sports/display/picker/games',{
          credentials:'same-origin',redirect:'error',cache:'no-store',signal:AbortSignal.timeout(10000)});
        const result = await response.json();
        if (response.ok) {
          catalog=result.games.filter(g=>result.gym.includes(g.id));
          digest=result.digest;
        }
      } catch {}
      if (ended) return;
      if (!games.length && !catalog.length) return end('No verified games. Refresh and retry.');
      say('Choose a game in the Companion tab.');
      port = browser.runtime.connect({name:'ipad-v1'});
      port.onDisconnect.addListener(()=>end('Sharing stopped. Check Companion permissions and game ownership.'));
      port.onMessage.addListener(receive);
      port.postMessage({games,catalog,digest});
    }
    timer = setTimeout(()=>end('Selection expired.'),60000);
    start().catch(()=>end('Could not verify game. Check sign-in and refresh.'));
  },true);
})();
