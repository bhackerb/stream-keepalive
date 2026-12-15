const test = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const tick = () => new Promise(resolve=>setImmediate(resolve));
function event() {
  const callbacks = new Set();
  return {addListener:f=>callbacks.add(f),removeListener:f=>callbacks.delete(f),
    fire:value=>[...callbacks].forEach(fn=>fn(value))};
}
async function fixture(race) {
  const url = 'https://gwaihir.bhackerb.com/sports/streams';
  const tab = {id:2,url,status:'complete',active:true};
  const messages = [];
  const port = {name:'ipad-v1',sender:{tab,id:'test',frameId:0,url},onMessage:event(),onDisconnect:event(),
    postMessage:m=>messages.push(m),disconnect(){this.closed=true;}};
  const record = {windowId:9,tabId:1,url:'https://streamed.pk/game',label:'One',token:'fixture'};
  const records = {game:record};
  const selection = {stream_id:'game',team:'One',url:record.url,browser:'firefox',parked:false};
  const frames = [{frameId:0,url:record.url,area:0,key:'top'},{frameId:3,url:'https://embed.st/player-a',area:100,key:'player'}];
  const source = {id:1,url:record.url,windowId:9,status:'complete',mutedInfo:{muted:true}};
  const chooser = {id:8,active:true};
  const browser = {
    permissions:{contains:async()=>true,onRemoved:event()},
    runtime:{id:'test',onConnect:event(),getURL:path=>'moz-extension://test/'+path},
    windows:{create:async()=>({id:9,tabs:[source]})},
    webNavigation:{onCompleted:event(),onBeforeNavigate:event(),onCommitted:event(),onHistoryStateUpdated:event(),
      onReferenceFragmentUpdated:event(),getAllFrames:async()=>frames},
    tabs:{get:async id=>id===2?tab:id===8?chooser:source,onRemoved:event(),
      create:async()=>chooser,remove:async()=>{},update:async(id,change)=>Object.assign(id===8?chooser:tab,change)},
    scripting:{executeScript:async ({args,func,target})=>{
      if (func.name!=='frameHealth') {
        race?.(browser);
        return frames.filter(f=>target.frameIds.includes(f.frameId)).map(f=>{
          f.documentKey=args[0];
          return {frameId:f.frameId,result:f.url};
        });
      }
      return frames.map(({frameId,url,area,key,documentKey})=>({frameId,
        result:{managed:true,key,documentKey,url,probe:args[0],count:1,area}}));
    }}
  };
  const world = {browser,URL,performance,markedURL:r=>r.url,
    crypto:require('node:crypto').webcrypto,owned:async()=>records,provesTab:async()=>true,
    frameOk:()=>true,setTimeout:()=>0,clearTimeout(){}};
  vm.runInNewContext(fs.readFileSync(__dirname+'/ipad.js','utf8'),world);
  await world.openForSharing(record,{url:record.url});
  for (const {frameId,url} of frames) {
    browser.webNavigation.onBeforeNavigate.fire({tabId:1,frameId,url});
    browser.webNavigation.onCommitted.fire({tabId:1,frameId,url});
  }
  browser.webNavigation.onCompleted.fire({tabId:1,frameId:0,url:record.url});
  await tick();
  return {tab,port,selection,messages,frames,records,browser,source,world,async start(beforeClick=()=>{}){
    browser.runtime.onConnect.fire(port);
    port.onMessage.fire([selection]);
    await tick();
    beforeClick();
    await world.ipadChoices.get(8)?.choose('game');
    if (messages[0]?.selected) { messages.shift(); port.onMessage.fire('verified'); }
    await tick();
  }};
}
test('reject untrusted sender, denied consent, changed game, ambiguous player and duplicate ownership', async()=>{
  for (const alter of [
    f=>f.port.sender.frameId=1, f=>f.port.sender.id='different',
    f=>f.port.sender.url=f.tab.url='https://gwaihir.bhackerb.com.evil.invalid/sports/streams',
    f=>f.port.sender.url=f.tab.url='https://gwaihir.bhackerb.com/sports',
    f=>f.browser.permissions.contains=async()=>false, f=>f.tab.active=false,
    f=>f.selection.url+='2', f=>f.selection.team='Two', f=>f.records.game.parked=true,
    f=>f.frames.push({...f.frames[1],frameId:4}), f=>f.records.second=f.records.game
  ]) {
    const f=await fixture();
    alter(f);
    await f.start();
    assert.equal(f.port.closed,true,String(alter));
    assert.ok(!f.messages.includes('begin'));
  }
});
test('pin primary and abort on permission loss, ownership loss, navigation or new primary',async()=>{
  for (const alter of [
    f=>f.browser.permissions.onRemoved.fire({data_collection:['websiteContent']}),
    f=>f.browser.webNavigation.onBeforeNavigate.fire({tabId:1,frameId:3}),
    f=>delete f.records.game, f=>f.frames.push({...f.frames[1],area:200,frameId:4})
  ]) {
    const f=await fixture();
    await f.start();
    assert.deepEqual(f.messages,['begin']);
    alter(f);
    f.port.onMessage.fire('ready');
    await tick();
    assert.equal(f.port.closed,true);
    assert.ok(f.messages[1].error);
  }
});
test('retained token never authorizes another document before listing or click',async()=>{
  for (const destination of ['https://streamed.pk/game-b','https://streamed.su/game-b','https://streamed.pk/game']) {
    for (const early of [true,false]) {
      const f=await fixture();
      const navigate=()=>{
        f.source.url=destination;
        f.browser.webNavigation.onCommitted.fire({tabId:1,frameId:0,url:destination});
      };
      if (early) navigate();
      await f.start(early?undefined:navigate);
      assert.equal(f.port.closed,true);
      assert.deepEqual(f.messages.filter(m=>m==='begin'),[]);
    }
  }
});
test('reject replaced record, frame, player, URL and navigation racing the last probe',async()=>{
  for (const change of [
    f=>f.records.game={...f.records.game},
    f=>f.frames[0].key='replaced',
    f=>f.frames[1].key='replaced',
    f=>f.source.url+='-other',
    f=>{
      const execute=f.browser.scripting.executeScript;
      f.browser.scripting.executeScript=async args=>{
        const result=await execute(args);
        f.browser.webNavigation.onBeforeNavigate.fire({tabId:1,frameId:0});
        return result;
      };
    }
  ]) {
    const f=await fixture();
    await f.start(()=>change(f));
    assert.equal(f.port.closed,true,String(change));
    assert.ok(!f.messages.includes('begin'));
  }
});
test('duplicate labels have distinct IDs and only a trusted extension click selects one',async()=>{
  const calls=[],buttons=[];
  const session={games:['left','right'].map(stream_id=>({team:'Same',stream_id})),choose:id=>calls.push(id)};
  const browser={runtime:{getBackgroundPage:async()=>({ipadChoices:new Map([[1,session]])})},
    tabs:{getCurrent:async()=>({id:1})}};
  const document={hasFocus:()=>true,getElementById:()=>({replaceChildren(){},append:b=>buttons.push(b)}),
    createElement:()=>({})};
  await vm.runInNewContext(fs.readFileSync(__dirname+'/choose.js','utf8'),
    {browser,document,crypto:require('node:crypto'),navigator:{userActivation:{isActive:true}}});
  assert.deepEqual(buttons.map(b=>b.textContent),['Share to iPad · Same · ID left','Share to iPad · Same · ID right']);
  buttons[0].onclick({button:0,isTrusted:false,target:buttons[0]});
  buttons[1].onclick({button:0,isTrusted:true,target:buttons[0]});
  assert.deepEqual(calls,[]);
  buttons[1].onclick({button:0,isTrusted:true,target:buttons[1]});
  assert.deepEqual(calls,['right']);
});

test('original iframe required before listing, during acquisition and across chooser round trips',async()=>{
  for (const kind of ['onCommitted','onHistoryStateUpdated','onReferenceFragmentUpdated']) {
    for (const when of ['acquire','before','chooser','probe']) {
      const navigate=browser=>{
        const event={tabId:1,frameId:3,url:'https://embed.st/player-a'};
        browser.webNavigation[kind].fire({...event,url:event.url+'#other'});
        browser.webNavigation[kind].fire(event);
      };
      const f=await fixture(when==='acquire'?navigate:undefined);
      if (when==='before') {
        f.frames[1].url='https://embed.st/player-b';
        f.browser.webNavigation[kind].fire({tabId:1,...f.frames[1]});
      }
      await f.start(()=>{
        if (when==='chooser') navigate(f.browser);
        if (when==='probe') {
          const run=f.browser.scripting.executeScript;
          f.browser.scripting.executeScript=async args=>{
            const rows=await run(args);
            navigate(f.browser);
            return rows;
          };
        }
      });
      assert.equal(f.port.closed,true,kind+' '+when);
      assert.ok(!f.messages.includes('begin'));
    }
  }
});
test('no lazy document binding when a same-URL iframe loses its isolated world',async()=>{
  const f=await fixture();
  delete f.frames[1].documentKey;
  await f.start();
  assert.equal(f.port.closed,true);
  assert.ok(!f.messages.includes('begin'));
});

test('paired publisher waits for an exact claim, checks identity again and binds only start',async()=>{
  for (const changed of [false,true]) {
    const requests=[],messages=[];
    let click, reads=0;
    const stop={},status={},button={matches:()=>true};
    const port={onMessage:event(),onDisconnect:event(),postMessage:value=>messages.push(value),disconnect(){}};
    const win={addEventListener(){}};
    const origin='https://gwaihir.bhackerb.com';
    const pair='1234567890abcdef';
    const document={visibilityState:'visible',hasFocus:()=>true,querySelectorAll:()=>[button],
      getElementById:id=>id==='sk-ipad-stop'?stop:status,addEventListener:(_,fn)=>click=fn};
    vm.runInNewContext(fs.readFileSync(__dirname+'/streaming.js','utf8'),{
      browser:{runtime:{connect:()=>port}},document,location:{origin,pathname:'/sports/streams'},
      MutationObserver:class {observe(){}},window:win,top:win,navigator:{userActivation:{isActive:true}},
      setTimeout:()=>0,clearTimeout(){},AbortSignal,fetch:async(url,options)=>{
        if (url.includes('stream-keeper?')) return {ok:true,json:async()=>({
          online:true,device:'ben-laptop',control_mode:'regular',browser_connections:{firefox:true},
          streams:[{stream_id:'game',url:'https://example.invalid/game',team:'One',browser:'firefox',
            parked:false,started_at:changed?++reads:1,health:{state:'PLAYING'}}]})};
        if (url.endsWith('/games')) return {ok:true,json:async()=>({games:[]})};
        if (url.endsWith('/register')) {
          assert.equal(options.headers['X-Picker-Pair'],pair);
          return {ok:true,json:async()=>({secret:'publisher'})};
        }
        if (url.endsWith('/poll')) return {ok:true,json:async()=>({id:'game'})};
        if (url.endsWith('/cancel')) return {ok:true,json:async()=>({})};
        requests.push([url.split('/').pop(),options.headers]);
        if (url.endsWith('/claim')) return {ok:true,status:200,json:async()=>({claim:'fixture'})};
        return {status:201,text:async()=>'12345678-1234-1234-1234-123456789abc'};
      }
    });
    click({isTrusted:true,button:0,target:button});
    await tick();
    assert.equal(requests.length,0);
    port.onMessage.fire({selected:'game',pair});
    await tick();
    assert.equal(requests[0][0],'claim');
    assert.equal(requests[0][1]['X-Picker-Secret'],'publisher');
    assert.equal(requests[0][1]['X-Game-Id'],'game');
    assert.equal(messages.includes('verified'),!changed);
    if (changed) {assert.equal(requests.length,1);continue;}
    port.onMessage.fire('begin');
    await tick();
    assert.equal(requests[1][0],'start');
    assert.equal(requests[1][1]['X-Picker-Claim'],'fixture');
    assert.equal(requests[1][1]['X-Game-Id'],'game');
    assert.equal(messages.at(-1),'ready');
  }
});

test('gym receipt is local, one-use and limited to the displayed game',async()=>{
  for (const attempt of ['valid','other','revoked','wrong-title']) {
    const f=await fixture();
    f.browser.runtime.onConnect.fire(f.port);
    f.port.onMessage.fire({games:[],catalog:[{id:'new',title:'Test'}],digest:'fixture'});
    await tick();
    await f.world.ipadChoices.get(8).choose(null,'0123456789abcdef');
    const {receipt}=f.messages[0];
    assert.ok(receipt);
    if (attempt==='revoked') f.browser.permissions.onRemoved.fire({});
    const command={ipadReceipt:receipt,stream_id:attempt==='other'?'other':'new',label:attempt==='wrong-title'?'Other':'Test'};
    assert.equal(await f.world.consumeIpadLaunch({...command,ipadReceipt:'forged'}),false);
    assert.equal(await f.world.consumeIpadLaunch(command),attempt==='valid');
    assert.equal(await f.world.consumeIpadLaunch(command),false);
  }
});
test('gym reuse rejects a replaced player in the original iframe',async()=>{
  const f=await fixture();
  f.browser.runtime.onConnect.fire(f.port);
  f.port.onMessage.fire({games:[f.selection],catalog:[{id:'game',title:'One'}],digest:'fixture'});
  await tick();
  await f.world.ipadChoices.get(8).choose(null,'0123456789abcdef');
  f.frames[1].key='substitute';
  f.port.onMessage.fire({id:'game',opened:false,source:f.selection.url});
  await tick();
  f.port.onMessage.fire('verified');
  await tick();
  assert.equal(f.port.closed,true);
  assert.ok(!f.messages.includes('begin'));
});
