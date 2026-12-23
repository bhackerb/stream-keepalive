"""Regular-browser control through an authenticated companion, using the desktop profile.

Only sustained, fresh NO_VIDEO or previously progressing BUFFERING evidence permits
bounded session recovery. Explicit local keepalive protects one selected owned
tab and needs no catalog or central-server connection; fresh playback, exact
ownership, network checks, and bounded backoff guard same-source refreshes.
Connected outputs supply all placement geometry; unavailable probes pause placement.
Playing, paused, initial loading, stale, closed and
ownership-lost streams never enter session recovery. Explicit resume and a single
unmute-pause repair use only play, bounded by fresh primary-video progress.
The session reconciler opens only new match IDs, and only retires explicitly ended
media with decoded-frame evidence. Catalog disappearance alone never ends a game.
New-tab layout readiness retries only saved title/marker operations for up to 40
seconds after open, audited against its exact tab/window/token receipt. A pending
layout never authorizes another open, reload, adoption, or an ownership bypass.
Each opened/restored source starts in launch monitoring: checks every 15 seconds
require 60 seconds of continuous fresh primary-video progress before normal care.
Launch observation never authorizes mutations; existing recovery guards still apply.
"""
from cast_mirror import CastMirror
import asyncio
import re
import json
import logging
import os
import math
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlparse, quote
import aiohttp
from aiohttp import web
from display_layout import plan_layout
from display_probe import probe_displays
from manual_layout import validate_manual_layout,manual_placements
from session_planner import build_plan, validate_spec, reserve_sports
from resource_monitor import ResourceMonitor
from user_source import validate_user_source_url, USER_SOURCE_CAPABILITY, USER_SOURCE_VERSION
from catalog_providers import Catalog, CatalogUnavailable, stream_rank, default_ssl_context

from os_click import click_point
log=logging.getLogger('stream-keeper.regular')

ALLOWED_HOSTS=('streamed.pk','streamed.su','embed.st','rockylive.st','strmd.top','dailywrestling.cc','nightcityv.site','limemint.site','onhockey.tv')
# Autoplay ladder: each step runs only if the previous one did not produce fresh video progress.
AUTOPLAY_STEPS=('play','play_control','pointer','os_click')
AUTOPLAY_GRACE=8
AUTOPLAY_STEP_TIMEOUT=10
LAUNCH_CHECK_INTERVAL=15
LAUNCH_RELIABLE_SECONDS=60
# A new source that never plays is replaced quickly: checked every second until it shows video progress.
LAUNCH_WATCH_INTERVAL=1
LAUNCH_DEAD_PAGE_S=3  # an error page (403/404/5xx) has nothing to wait for
LAUNCH_SILENT_S=20  # no player report at all from the page
LAUNCH_NO_VIDEO_S=75  # hard cap; the autoplay ladder normally decides sooner (worst success ~48s)
LAUNCH_RETRY_S=3  # pause between consecutive launch switches
LAUNCH_CYCLE_WAIT_S=45  # every listed source tried without video: wait this long, then walk the list again
LAUNCH_SWITCH_BUDGET=24  # then the stream falls back to steady-state recovery and its budget
# A live stream that stops reporting for this long counts as failed, but only if it was not playing.
SILENCE_FAILURE_SECONDS=30
SILENT_FAILURE_STATES=('NO_VIDEO','BUFFERING')
STALL_EPISODE_SECONDS=6  # PLAYING with no progress this long is a visible stall; the companion only says LOADING after 15s
SHORT_STALL_SWITCH_EPISODES=3  # this many stalls of any length inside the window also switches provider
SHORT_STALL_WINDOW_S=600
CATALOG_STALE_OK=300  # older than that, a plan request waits for the fresh sweep
CATALOG_PLAN_MAX_AGE=45  # plan/browse requests reuse a catalog this fresh instead of re-polling every provider
BUFFER_SWITCH_EPISODES=1  # switch provider after more than this many buffering episodes on one stream
BUFFER_SWITCH_BUDGET=4  # provider switches per stream, separate from the failure-recovery attempts
SOURCE_RECOVERY_BUDGET=8  # walk more candidates before asking for manual intervention
DEAD_SOURCE_WAIT=15  # a page that reports 403/404/5xx has nothing to wait for
RECOVERY_WAIT=60  # seconds a stream must stay failed before recovery acts (the autoplay ladder needs ~48s)
REFRESH_INTERVAL_S=600  # providers restart on their own, so earlier failures are retried this often
# A frame that reported playing within this window may still be playing unseen; recovery waits for it to age out.
STALE_PLAYING_GUARD=120
PLAYBACK_CONFIRM_TIMEOUT=6
UNMUTE_OBSERVE_TIMEOUT=4
PLACEMENT_READY_TIMEOUT=40
PLACEMENT_RETRY_INTERVAL=1
PLACEMENT_COMMAND_TIMEOUT=3
PLAYBACK_POLL_INTERVAL=.1
WRESTLING_TITLE=re.compile(r'\b(wwe|aew|nxt|tna|impact|roh|njpw|stardom|noah|gcw|wrestl\w*|smackdown|raw|dynamite|collision|rampage|lucha|aaa|cmll)\b',re.I)
def wrestling_category(match):
    """Streamed files wrestling under 'fight'; expose it as its own sport."""
    if isinstance(match,dict)and match.get('category')=='fight'and isinstance(match.get('title'),str)and WRESTLING_TITLE.search(match['title']):
        match['category']='wrestling'
    return match
def validate_url(url):
    try:u=urlparse(url)
    except Exception:raise ValueError('Invalid stream URL')
    if u.scheme!='https' or not u.hostname or u.username or u.password or not any(u.hostname==h or u.hostname.endswith('.'+h) for h in ALLOWED_HOSTS):
        raise ValueError('Regular mode supports allowlisted HTTPS stream/player hosts only')
    return url

UPSTREAM_ID=re.compile(r'(?:[?&]id=|/embed/)([a-z0-9-]+(?:%2F|/)\d{4}-\d{2}-\d{2}(?:%2F|/)[a-z0-9-]+?)(?:_\d{3,4}p)?(?:$|[?&#/])',re.I)
def upstream_key(url):
    """Shared upstream feed id behind provider embeds (league/date/teams), or None when the URL carries none."""
    m=UPSTREAM_ID.search(str(url or ''))
    return m.group(1).lower().replace('%2f','/')if m else None
def allowlisted(url):
    try:validate_url(url);return True
    except ValueError:return False

def recovery_record(value):
    if not isinstance(value,dict)or type(value.get('attempts'))is not int or not 0<=value['attempts']<=SOURCE_RECOVERY_BUDGET:return None
    if not isinstance(value.get('tried'),list)or len(value['tried'])>SOURCE_RECOVERY_BUDGET+BUFFER_SWITCH_BUDGET+1:return None
    if 'user_source'in value and type(value['user_source'])is not bool:return None
    record={'attempts':value['attempts'],'tried':value['tried']}
    if value.get('user_source')is True:record['user_source']=True
    if value.get('user_source')is True and value.get('catalog')is True:record['catalog']=True
    if isinstance(value.get('provider'),str)and 0<len(value['provider'])<=80:record['provider']=value['provider']
    # Pending switches require fresh episode evidence after a restart.
    if type(value.get('buffer_switches'))is int and 0<=value['buffer_switches']<=BUFFER_SWITCH_BUDGET:record['buffer_switches']=value['buffer_switches']
    validator=validate_user_source_url if record.get('user_source')else validate_url
    try:
        for url in record['tried']:validator(url)
        if 'url'in value:record['url']=validator(value['url'])
    except (ValueError,TypeError):return None
    for key in ('created_at','last_action'):
        if key in value:
            if type(value[key])not in(int,float)or not math.isfinite(value[key])or value[key]<0:return None
            record[key]=value[key]
    if 'pending_release'in value:
        if type(value['pending_release'])is not bool:return None
        record['pending_release']=value['pending_release']
    if 'message'in value:
        if not isinstance(value['message'],str)or len(value['message'])>500:return None
        record['message']=value['message']
    if record.get('user_source')and 'url'not in record:return None
    record.setdefault('created_at',time.time())
    return record

def migrate_display_names(raw):
    """The landscape second monitor was named 'vertical' before 2026-11-18."""
    return raw.replace('"display": "vertical"','"display": "secondary"').replace('"display":"vertical"','"display":"secondary"').replace('"vertical":','"secondary":')


class PlacementPending(ValueError):
    """An exact newly opened owned tab has not installed its receiver yet."""
    def __init__(self,sid):
        self.stream_id=sid
        super().__init__('Waiting for the newly opened owned stream tab to finish loading')

class CompanionPage:
    """Only exact layout title operations; no transport of arbitrary JavaScript."""
    def __init__(self,keeper,sid):self.keeper,self.sid=keeper,sid
    async def title(self):return await self.keeper._layout_command(self.sid,'title')
    async def evaluate(self,source,value):
        if source not in ('marker => document.title = marker','title => document.title = title'):
            raise ValueError('Unsupported companion page operation')
        return await self.keeper._layout_command(self.sid,'marker',value=value)

class RegularBrowserKeeper:
    def __init__(self,config):
        self._firefox_lock=asyncio.Lock()
        self._firefox_retry_at=0
        self.config=config;self.browser_engine=config.get('browser',{}).get('engine','firefox')
        self.max_streams=config.get('session',{}).get('max_open_streams',config.get('streams',{}).get('max_streams',10))
        if type(self.max_streams)is not int or not 1<=self.max_streams<=40:raise ValueError('Stream capacity must be an integer from 1 to 40')
        self.resources=ResourceMonitor();self._resource_checked=0;self._resource_logged=0
        self._resource_lock=asyncio.Lock();self._opening_lock=asyncio.Lock()
        self.default_site='streamed';self.active_streams={};self.connections={};self.pending={}
        self.layout_status={'success':False,'message':'No companion connected'}
        self.cast=CastMirror(config,self._cast_wanted)
        self.ad_handler=SimpleNamespace(stats={'requests_blocked':0,'overlays_dismissed':0,'network_enabled':False,'network_verified':False,'extension_verified':False,'note':'Regular browser uses its own blockers. Installation and live blocking must be verified in that browser.'})
        self.state_path=Path(config.get('session',{}).get('state_file','regular-session.json'))
        self.catalog=Catalog(self.state_path.with_name('provider-health.json'),disabled=config.get('catalog',{}).get('disabled',[]))
        self.session=None;self.plan=None;self.suppressed=set();self.errors=[];self._task=None;self._lock=asyncio.Lock();self._frames={};self._layout_ids=();self._client=None;self._reload_times={};self._browser_ready={};self._inventory_errors={};self._end_seen={};self._ownership_lost=set();self._slot_rows={};self._visible_ids=();self.manual_layout=None;self.saved_layout=None;self._manual_signature=();self._group_epochs={};self._releasing=set();self._recovery={};self._companion_info={};self._progress={};self._autoplay_tasks=set();self._last_seen={};self._buffer_watch={};self._frame_progress={};self._last_refresh_pass=0
        self._placement_startup={};self._placement_retry_task=None;self._placement_generation=0
        self._unplaced=set()  # streams whose placement failed (slow embed load); retried by _maintain_tv_focus
        self._needs_fill=set()  # newly opened tabs whose player has not yet been told to fill its window
        self.viewing_mode='all';self.local_keepalive={'enabled':False,'profile':'standard'}
        self.display_probe={'state':'unknown','message':'Display detection pending','outputs':[],'displays':{},'availability':{n:'unknown'for n in config.get('layout',{}).get('displays',{})}}
        self._local_care={};self._display_checked=0
        self._load()
    @property
    def is_watching(self):return bool(self.active_streams)
    def _load(self):
        if self.state_path.exists():
            try:
                state=json.loads(migrate_display_names(self.state_path.read_text()));self._recovery={k:r for k,v in (state.get('recovery',{})if isinstance(state.get('recovery'),dict)else {}).items()if isinstance(k,str)and (r:=recovery_record(v))is not None};self._group_epochs=state.get('group_epochs',{});self._releasing=set(state.get('releasing',[]));self.manual_layout=state.get('manual_layout');self.saved_layout=state.get('saved_layout');self.session=state.get('session');self.suppressed=set(state.get('suppressed',[]));self._ownership_lost=set(state.get('ownership_lost',[]));self._slot_rows=state.get('slot_rows',{});self._layout_ids=tuple(state.get('layout_ids',[]));self._visible_ids=tuple(state.get('visible_ids',[]))
                if state.get('viewing_mode')in ('all','laptop-only'):self.viewing_mode=state['viewing_mode']
                care=state.get('local_keepalive',{})
                if isinstance(care,dict)and type(care.get('enabled'))is bool and care.get('profile')in ('standard','travel')and (not care['enabled']or isinstance(care.get('stream_id'),str)):
                    self.local_keepalive={k:care[k]for k in ('enabled','profile','stream_id')if k in care}
                saved_care=state.get('local_care',{})
                if isinstance(saved_care,dict):
                    self._local_care={k:v for k,v in saved_care.items()if k in ('attempts','last_action','next_retry')and type(v)in(int,float)and math.isfinite(v)and v>=0}
                # Migrate legacy TV splits without discarding group ownership or windows.
                for layout in (self.manual_layout,self.saved_layout):
                    if isinstance(layout,dict)and isinstance(layout.get('presets'),dict)and layout['presets'].get('tv',1)>1:
                        layout['presets']['tv']=1
                        layout['assignments']=[a for a in layout.get('assignments',[])if a.get('display')!='tv'or a.get('slot')==0]
                for sid,r in state.get('streams',{}).items():self._add(sid,r)
                for record in self._recovery.values():
                    record.pop('since',None);record.pop('last_health',None)
                self._releasing.intersection_update(self.active_streams)
                if self.manual_layout:
                    try:self.manual_layout=validate_manual_layout(self.manual_layout,self._load_validation_displays())
                    except ValueError:self.manual_layout=None;self.session=None;self.errors=['Saved display layout no longer matches configuration; streams preserved. Reapply a new layout.']
            except (ValueError,TypeError,KeyError):log.warning('Invalid regular browser state; ignoring')
    def _load_validation_displays(self):
        displays={}
        for name,region in (self.config.get('layout',{}).get('displays',{})or {}).items():
            if isinstance(region,dict)and any(k not in region for k in ('x','y','width','height'))and (region.get('output')or region.get('auto_capacity')):
                displays[name]={'x':0,'y':0,'width':2560,'height':1440,**region}
            else:
                displays[name]=region
        return displays
    def _sync_wake_lock(self, force_off=False):
        if sys.platform != 'win32':
            return
        try:
            from win32_windows import set_wake_lock
            set_wake_lock(False if force_off else bool(self.active_streams))
        except Exception:
            pass

    def _save(self):
        self._sync_wake_lock()
        self._placement_startup={sid:r for sid,r in self._placement_startup.items()if self.active_streams.get(sid)is r[0]}
        self._recovery={sid:r for sid,r in self._recovery.items()if sid in self.active_streams or time.time()-r.get('last_action',r.get('created_at',time.time()))<86400}
        for sid,stream in self.active_streams.items():stream.health_monitor.stats['recovery_count']=self._recovery.get(sid,{}).get('attempts',0)
        value={'local_care':{k:v for k,v in self._local_care.items()if k in ('attempts','last_action','next_retry')},'viewing_mode':self.viewing_mode,'local_keepalive':self.local_keepalive,'recovery':self._recovery,'releasing':sorted(self._releasing),'group_epochs':self._group_epochs,'manual_layout':self.manual_layout,'saved_layout':self.saved_layout,'session':self.session,'suppressed':sorted(self.suppressed),'ownership_lost':sorted(self._ownership_lost),'slot_rows':self._slot_rows,'layout_ids':list(self._layout_ids),'visible_ids':list(self._visible_ids),'streams':{sid:{'url':s.url,'label':s.team,'browser':s.browser,'started_at':s.started_at,'session_id':s.session_id,'parked':s.parked,'user_source':getattr(s,'user_source',False)}for sid,s in self.active_streams.items()}}
        self.state_path.parent.mkdir(parents=True,exist_ok=True);temp=self.state_path.with_suffix('.tmp')
        fd=os.open(temp,os.O_WRONLY|os.O_CREAT|os.O_TRUNC|getattr(os,'O_NOFOLLOW',0),0o600)
        with os.fdopen(fd,'w')as f:
            if hasattr(os,'fchmod'):os.fchmod(f.fileno(),0o600)
            f.write(json.dumps(value,allow_nan=False))
        temp.replace(self.state_path)
    def _add(self,sid,r):
        for key in list(self._frames):
            if key[0]==sid:del self._frames[key];self._progress.pop(key,None)
        health={'state':'DISCONNECTED','resolution':'unknown','current_time':'0','buffered_to':'unknown','audio':'unknown','muted':True,'volume':0,'stall_duration':'0','recovery_count':0}
        user_source=r.get('user_source')is True
        if user_source:validate_user_source_url(r['url'])
        host=urlparse(r['url']).hostname or ''
        site='onhockey.tv'if host=='onhockey.tv'or host.endswith('.onhockey.tv')else 'streamed'
        if user_source:site=host
        self.active_streams[sid]=SimpleNamespace(id=sid,user_source=user_source,team=r.get('label',sid),site=site,url=r['url'],browser=r['browser'],started_at=r.get('started_at',time.time()),session_id=r.get('session_id'),parked=r.get('parked',False),health_monitor=SimpleNamespace(stats=health),page=CompanionPage(self,sid))
        self._begin_launch(self.active_streams[sid])

    @staticmethod
    def _begin_launch(stream):
        stream.launch={'previous':None,'last_check':None,'healthy_since':None,'opened_at':time.time(),'ladder':None}
        stream.health_monitor.stats.pop('autoplay',None)  # a reloaded or replaced page has not run its ladder yet
        stream.health_monitor.stats['launch']={'phase':'launch','checks':0,'healthy_seconds':0,'check_interval_seconds':LAUNCH_CHECK_INTERVAL,'required_seconds':LAUNCH_RELIABLE_SECONDS}

    def _reset_launch_progress(self,stream):
        if stream.health_monitor.stats['launch']['phase']=='normal':return
        stream.launch.update(previous=None,healthy_since=None)
        stream.health_monitor.stats['launch']['healthy_seconds']=0

    def _launch_tick(self):
        now=time.monotonic()
        for sid,stream in list(self.active_streams.items()):
            status=stream.health_monitor.stats['launch'];launch=stream.launch
            if status['phase']=='normal':continue
            last=launch['last_check']
            if last is not None and now-last<LAUNCH_CHECK_INTERVAL:continue
            launch['last_check']=now;status['checks']+=1
            primary=self._primary_video(sid)
            blocked=stream.parked or sid in self.suppressed|self._ownership_lost|self._releasing or not self._browser_ready.get(stream.browser)
            if blocked or not primary or primary[1][1].get('state')!='PLAYING' or primary[1][1].get('paused')is True or primary[1][1].get('ended'):
                self._reset_launch_progress(stream);continue
            key,(_,health)=primary;previous=launch['previous']
            # Never bridge missed checks, a replaced frame, or a frozen video.
            # Some players (rockylive) rewind currentTime every few seconds while playing live video, so also accept the
            # per-report progress evidence (time and decoded frames advancing between 3s health reports).
            progressed=self._progress.get(key);fresh_progress=progressed is not None and time.time()-progressed<STALL_EPISODE_SECONDS
            advancing=previous is not None and previous[0]==key and last is not None and now-last<=LAUNCH_CHECK_INTERVAL+5 and(self._video_advanced(previous[1],health)or fresh_progress)
            if not advancing:launch['healthy_since']=now
            launch['previous']=(key,dict(health))
            status['healthy_seconds']=int(now-launch['healthy_since'])
            if status['healthy_seconds']>=LAUNCH_RELIABLE_SECONDS:
                status['phase']='normal';launch['previous']=None
                log.info('Launch verified; normal monitoring stream=%s checks=%s',sid,status['checks'])

    async def _launch_loop(self):
        # Separate from catalog I/O: slow discovery cannot delay launch checks.
        loop=asyncio.get_running_loop();deadline=loop.time()+LAUNCH_CHECK_INTERVAL
        while True:
            while loop.time()<deadline:await asyncio.sleep(deadline-loop.time())
            try:self._launch_tick()
            except Exception:log.exception('Launch check failed; promotion deferred')
            deadline=max(deadline+LAUNCH_CHECK_INTERVAL,loop.time()+LAUNCH_CHECK_INTERVAL)

    def _launch_failure(self,sid,now):
        """Why a launching source that has never shown video progress should be replaced now, else None."""
        stream=self.active_streams.get(sid)
        if not stream or stream.health_monitor.stats['launch']['phase']!='launch':return None
        if self._recovery.get(sid,{}).get('launch_switches',0)>=LAUNCH_SWITCH_BUDGET:return None
        if not self.session or stream.session_id!=self.session['id'] or stream.parked:return None
        if sid in self.suppressed|self._ownership_lost|self._releasing or sid not in self._visible_ids:return None
        if not self._browser_ready.get(stream.browser):return None
        if any(k[0]==sid for k in self._progress)or any(k[0]==sid for k in self._frame_progress):return None
        age=now-stream.launch.get('opened_at',now)
        rows=[v for (i,_),v in self._frames.items()if i==sid and now-v[0]<12]
        # Visible video that is paused was paused by someone; leave it alone.
        if any(v[1].get('paused')is True and v[1].get('width',0)>0 for v in rows):return None
        if age>=LAUNCH_DEAD_PAGE_S and any(v[1].get('page_error')is True for v in rows):return 'error page'
        if not rows and not any(k[0]==sid for k in self._frames)and age>=LAUNCH_SILENT_S:return 'no player report'
        if (stream.health_monitor.stats.get('autoplay')or{}).get('state')=='needs_click':return 'autoplay found no playable video'
        if age>=LAUNCH_NO_VIDEO_S:return 'no video after %ds'%LAUNCH_NO_VIDEO_S
        return None

    async def _launch_watch_loop(self):
        # Every second: a launching source that has failed is replaced without the steady-state waits.
        while True:
            await asyncio.sleep(LAUNCH_WATCH_INTERVAL)
            try:
                if not self.session or not self.plan or self.local_keepalive.get('enabled')or self._lock.locked():continue
                now=time.time()
                live={r['id']for r in self.plan.get('live',[])}
                due=[sid for sid in list(self.active_streams)if sid in live and self._launch_failure(sid,now)and now>=self._recovery.get(sid,{}).get('next_launch_at',0)]
                if not due:continue
                async with self._lock:await self._recover_no_video(self.plan,phase='launch')
            except asyncio.CancelledError:raise
            except Exception:log.exception('Launch watch failed; streams preserved')
    def _layout_backend(self):
        backend=self.config.get('layout',{}).get('backend')
        if backend=='win32' or (sys.platform=='win32' and backend not in ('kwin','x11')):return 'win32'
        return backend
    async def refresh_displays(self):
        previous=self.display_probe.get('displays',{})
        self.display_probe=await probe_displays(self.config.get('layout',{}).get('displays',{}),self._layout_backend())
        self._display_checked=time.time()
        current=self.display_probe.get('displays',{})
        if previous and current and any(
            previous.get(n,{}).get(k)!=current.get(n,{}).get(k)
            for n in set(previous)|set(current) for k in ('x','y','width','height')
        ):
            # Remote/virtual display resize invalidates cached window geometry so windows reflow.
            self._manual_signature=();self._layout_ids=()
        return self.display_probe
    def _displays(self):
        if self.display_probe.get('state')!='available':raise ValueError('Connected display detection unavailable; existing windows preserved')
        displays=self.display_probe.get('displays',{})
        return {n:r for n,r in displays.items()if self.viewing_mode!='laptop-only'or n=='laptop'}
    def _display_target(self,display):
        return 'laptop'if self.viewing_mode=='laptop-only'else display
    def _protected(self,sid):
        return self.local_keepalive.get('enabled')and self.local_keepalive.get('stream_id')==sid
    async def settings_action(self,body):
        if not isinstance(body,dict)or set(body)-{'viewing_mode','keepalive'}:raise ValueError('Invalid local settings')
        mode=body.get('viewing_mode',self.viewing_mode)
        if mode not in ('all','laptop-only'):raise ValueError('viewing_mode must be all or laptop-only')
        care=body.get('keepalive',self.local_keepalive)
        if not isinstance(care,dict)or set(care)-{'enabled','stream_id','profile'}or type(care.get('enabled'))is not bool or care.get('profile','standard')not in ('standard','travel'):raise ValueError('Invalid keepalive settings')
        async with self._lock:
            if 'keepalive'in body and care['enabled']:
                sid=care.get('stream_id');stream=self.active_streams.get(sid)if isinstance(sid,str)else None
                if not stream or stream.parked or sid in self.suppressed|self._ownership_lost|self._releasing:raise ValueError('Select an existing visible owned stream for local keepalive')
            self.viewing_mode=mode;self.local_keepalive={k:care[k]for k in ('enabled','stream_id','profile')if k in care};self.local_keepalive.setdefault('profile','standard')
            self._local_care={};self._layout_ids=();self._manual_signature=();self._save()
            await self.refresh_displays()
            return {'success':True,'message':'Local viewing and keepalive settings saved',**self.extra_status()}
    async def ensure_firefox(self):
        """Explicit streaming demand only. The authenticated inventory is the readiness signal."""
        async with self._firefox_lock:
            if self._browser_ready.get('firefox'):
                return
            if time.monotonic()<self._firefox_retry_at:
                raise ValueError('Firefox companion unavailable; waiting before retry')
            self._firefox_retry_at=time.monotonic()+120
            if 'firefox' not in self.connections:
                if sys.platform=='win32':
                    check=await asyncio.create_subprocess_exec('tasklist','/FI','IMAGENAME eq firefox.exe','/NH',
                                                               stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.DEVNULL)
                    out,_=await check.communicate()
                    running=b'firefox.exe' in out.lower()
                    if not running and 'firefox' not in self.connections:
                        ff_exe=shutil.which('firefox') or r'C:\Program Files\Mozilla Firefox\firefox.exe'
                        if not os.path.exists(ff_exe):raise ValueError('Firefox executable not found')
                        flags=getattr(subprocess,'DETACHED_PROCESS',0)|getattr(subprocess,'CREATE_NEW_PROCESS_GROUP',0)
                        await asyncio.create_subprocess_exec(ff_exe,creationflags=flags)
                else:
                    check=await asyncio.create_subprocess_exec('pgrep','-u',str(os.getuid()),'-x','firefox|firefox-bin|firefox-esr',
                                                               stdout=asyncio.subprocess.DEVNULL)
                    code=await check.wait()
                    if code not in (0,1):
                        raise ValueError('Unable to check Firefox process')
                    if code==1 and 'firefox' not in self.connections:
                        await asyncio.create_subprocess_exec('firefox',start_new_session=True)
            for _ in range(80):
                if self._browser_ready.get('firefox'):
                    self._firefox_retry_at=0
                    return
                await asyncio.sleep(.25)
            raise ValueError('Firefox companion inventory unavailable; transfers frozen')

    async def start_browser(self):
        ssl_ctx=default_ssl_context()
        connector=aiohttp.TCPConnector(ssl=ssl_ctx)if ssl_ctx else None
        self._client=aiohttp.ClientSession(connector=connector,timeout=aiohttp.ClientTimeout(total=12))
        await self.refresh_resources()
        await self.refresh_displays()
        self._task=asyncio.create_task(self._loop())
        self._reliability_task=asyncio.create_task(self._reliability_loop())
        self._launch_task=asyncio.create_task(self._launch_loop())
        self._launch_watch_task=asyncio.create_task(self._launch_watch_loop())
        await self.cast.start()
    def _cast_wanted(self,display):
        streams=self.active_streams
        for p in sorted(self.layout_status.get('placements',[]),key=lambda p:(p.get('y',0),p.get('x',0))):
            s=streams.get(p.get('stream_id'))
            if p.get('display')==display and s and not s.parked:return (s.id,s.url)
        return None
    async def shutdown(self):
        await self.cast.shutdown()
        if self._placement_retry_task:self._placement_retry_task.cancel();await asyncio.gather(self._placement_retry_task,return_exceptions=True)
        if self._task:self._task.cancel();await asyncio.gather(self._task,return_exceptions=True)
        for name in ('_launch_task','_launch_watch_task'):
            launch_task=getattr(self,name,None)
            if launch_task:launch_task.cancel();await asyncio.gather(launch_task,return_exceptions=True)
        catalog_task=getattr(self,'_catalog_task',None)
        if catalog_task and not catalog_task.done():catalog_task.cancel();await asyncio.gather(catalog_task,return_exceptions=True)
        reliability_task=getattr(self,'_reliability_task',None)
        if reliability_task:reliability_task.cancel();await asyncio.gather(reliability_task,return_exceptions=True)
        self._save()
        self._sync_wake_lock(force_off=True)
        self.catalog.reliability.save(force=True)
        for ws in list(self.connections.values()):await ws.close()
        if self._client:await self._client.close()
        # Browser and playing tabs survive daemon shutdown.
    async def bridge(self,request):
        ws=web.WebSocketResponse(max_msg_size=256*1024,heartbeat=25);await ws.prepare(request)
        browser=None
        try:
            async for msg in ws:
                if msg.type!=aiohttp.WSMsgType.TEXT:continue
                try:
                    m=json.loads(msg.data)
                    if not isinstance(m,dict):continue
                    if browser is None:
                        if m.get('event')!='hello' or m.get('browser') not in ('firefox','chromium'):break
                        browser=m['browser'];old=self.connections.get(browser)
                        if old:await old.close()
                        self.connections[browser]=ws;self._browser_ready[browser]=False;self._manual_signature=()
                        for key in list(self._frames):
                            if self.active_streams.get(key[0],SimpleNamespace(browser=None)).browser==browser:del self._frames[key];self._progress.pop(key,None)
                        self._companion_info[browser]={'version':str(m.get('version','unknown'))[:40],'capabilities':m.get('capabilities',[])if isinstance(m.get('capabilities'),list)else []}
                    elif m.get('id') in self.pending:
                        future=self.pending[m['id']]
                        if not future.done():
                            if m.get('error'):future.set_exception(ValueError(m['error']))
                            else:future.set_result(m.get('result'))
                    else:await self._event(browser,m)
                except (ValueError,TypeError,KeyError):log.warning('Invalid companion event')
        finally:
            if self.connections.get(browser) is ws:
                del self.connections[browser];self._browser_ready[browser]=False
                for s in self.active_streams.values():
                    if s.browser==browser:s.health_monitor.stats['state']='DISCONNECTED'
            await ws.close()
        return ws
    async def _event(self,browser,m):
        if m.get('event')=='inventory':
            self._inventory_errors[browser]=m.get('errors') or []
            records=m.get('records')
            if not isinstance(records,dict):return
            for sid,r in records.items():
                if not isinstance(sid,str) or not isinstance(r,dict):continue
                custom=r.get('userSource')is True
                if custom and USER_SOURCE_CAPABILITY not in self._companion_info.get(browser,{}).get('capabilities',[]):continue
                try:(validate_user_source_url if custom else validate_url)(r['url'])
                except (ValueError,KeyError):continue
                self._ownership_lost.discard(sid)
                if sid not in self.active_streams:self._add(sid,dict(r,browser=browser,user_source=custom))
                if custom and self.active_streams[sid].browser==browser:
                    stream=self.active_streams[sid]
                    stream.url=r['url'];stream.user_source=True;stream.site=urlparse(r['url']).hostname
                    saved=self._recovery.get(sid,{})
                    if not saved.get('pending_release')and(not saved.get('user_source')or saved.get('url')==r['url']):
                        saved=self._recovery.setdefault(sid,dict(attempts=0,tried=[],created_at=time.time()))
                        saved.update(url=r['url'],user_source=True)
                        # Any URL a catalog provider lists stays eligible for automatic failover, pasted or picked.
                        if self.catalog.known_url(r['url']):saved['catalog']=True
            for sid,s in list(self.active_streams.items()):
                if s.browser==browser and sid not in records:
                    self.active_streams.pop(sid,None)
                    if sid in self._releasing:self._releasing.discard(sid)
                    else:self._ownership_lost.add(sid)
            for sid in m.get('lost',[]):
                if isinstance(sid,str):self._ownership_lost.add(sid)
            self._browser_ready[browser]=True;self._save()
        elif m.get('event')=='ownership_lost':
            sid=m.get('stream_id');s=self.active_streams.get(sid)
            if isinstance(sid,str):
                if s and s.browser!=browser:return
                self._ownership_lost.add(sid)
                if s and s.browser==browser:self.active_streams.pop(sid,None);self._releasing.discard(sid)
                self._save()
        elif m.get('event')=='closed':
            sid=m.get('stream_id');
            if sid in self._releasing and self.active_streams.get(sid) and self.active_streams[sid].browser==browser:
                self.active_streams.pop(sid,None);self._releasing.discard(sid);self._save();return
            s=self.active_streams.get(sid)
            if s and s.browser==browser:self.active_streams.pop(sid,None);self._releasing.discard(sid);self.suppressed.add(sid);self._save()
        elif m.get('event')=='health':
            sid=m.get('stream_id');s=self.active_streams.get(sid);h=m.get('health')
            if not s or s.browser!=browser or not isinstance(h,dict):return
            if any(type(h.get(k,0))not in(int,float)or not math.isfinite(h.get(k,0))for k in('width','height','current_time','volume','stall_seconds')):return
            now=time.time();key=(sid,m.get('frame_id'));h=dict(h)
            previous=self._frames.get(key);progress=self._progress.get(key)
            # Some live players rewind currentTime every few seconds; decoded frames still advance, so that is not a stall.
            if previous and now-previous[0]<12 and type(h.get('decoded_frames'))in(int,float)and type(previous[1].get('decoded_frames'))in(int,float)and h['decoded_frames']>previous[1]['decoded_frames']:self._frame_progress[key]=now
            sampled=s.launch['previous']
            if previous and sampled and sampled[0]==key and now-previous[0]>=6:self._reset_launch_progress(s)
            if previous and now-previous[0]<12 and h.get('current_time',0)>previous[1].get('current_time',0):
                before,after=previous[1].get('decoded_frames'),h.get('decoded_frames')
                if before is None or after is None or (type(before)in(int,float)and type(after)in(int,float)and after>before):
                    progress=self._progress[key]=now
            # 0.1.0 reports LOADING after a stall, but only after excluding pause.
            # Startup loading alone never proves that a stream was playing.
            if h.get('state')=='LOADING' and progress is not None and 15<=now-progress and (now-progress<=300 or self._protected(sid)) and h.get('stall_seconds',0)>=15 and h.get('paused')is not True and not h.get('ended') and h.get('width',0)>0:
                h['state']='BUFFERING'
            # A stream that loads but never produces video (0x0 for 30s or more) is a failed source, not startup.
            elif h.get('state')=='LOADING' and not h.get('width',0) and h.get('stall_seconds',0)>=30 and h.get('paused')is not True and not h.get('ended'):
                h['state']='NO_VIDEO'
            # PAUSED with no video frame is an embed without a player; a user pause still shows video.
            if h.get('state')=='PAUSED' and not h.get('width',0) and not h.get('ended'):
                h['state']='NO_VIDEO'
            record=self._recovery.get(sid)
            if record:
                if h.get('state')not in ('NO_VIDEO','BUFFERING') or now-record.get('last_health',now)>=12:record.pop('since',None)
                record['last_health']=now
            self._frames[key]=(now,h);self._last_seen[sid]=now
            rows=[v for (i,_),v in self._frames.items() if i==sid and now-v[0]<12]
            best=max(rows,key=lambda v:(v[1].get('state')=='PLAYING',v[1].get('width',0)*v[1].get('height',0)))[1]
            duration=best.get('duration')
            s.health_monitor.stats['duration']=round(duration,1)if type(duration)in(int,float)and math.isfinite(duration)and duration>0 else None
            s.health_monitor.stats.update(state=best.get('state','UNKNOWN'),resolution=f"{best.get('width',0)}x{best.get('height',0)}",current_time=str(round(best.get('current_time',0),2)),stall_duration=str(round(best.get('stall_seconds',0),1)))
            state=best.get('state')
            best_key=next((k for k,v in self._frames.items()if k[0]==sid and v[1] is best),None)
            frames_moving=best_key is not None and now-self._frame_progress.get(best_key,0)<STALL_EPISODE_SECONDS
            if state=='PLAYING'and best.get('stall_seconds',0)>=STALL_EPISODE_SECONDS and not frames_moving and best.get('paused')is not True and not best.get('ended'):state='STALL'
            self._count_buffering(sid,'LOADING' if state=='LOADING' and best.get('stall_seconds',0)>=3 else ('IDLE' if state=='LOADING' else state))
            # Playback aggregation can favor a small PLAYING ad. Audio controls
            # must describe the same fresh primary video that volume targets.
            primary=self._primary_video(sid)
            if not primary or primary[1][1].get('state')!='PLAYING' or primary[1][1].get('paused')is True or primary[1][1].get('ended'):
                self._reset_launch_progress(s)
            if primary:
                audio=primary[1][1]
                s.health_monitor.stats.update(muted=bool(audio.get('muted',True)),volume=audio.get('volume',0))
                # Optional 0.2.6 telemetry comes from the largest fresh video,
                # never from a small PLAYING advertisement in another frame.
                for field in ('decoded_frames','dropped_frames','buffer_ahead_seconds','live_edge_distance_seconds','playback_rate'):
                    value=audio.get(field)
                    s.health_monitor.stats[field]=round(value,3)if type(value)in(int,float)and math.isfinite(value)and value>=0 else None
    async def command(self,browser,op,**args):
        ws=self.connections.get(browser)
        if not ws or ws.closed or not self._browser_ready.get(browser):raise ValueError(f'Install/connect the StreamKeeper companion in regular {browser} first')
        cid=uuid.uuid4().hex;future=asyncio.get_running_loop().create_future();self.pending[cid]=future
        try:
            await ws.send_json(dict(id=cid,op=op,**args));return await asyncio.wait_for(future,15)
        finally:self.pending.pop(cid,None)
    async def command_for(self,sid,op,**args):
        s=self.active_streams.get(sid)
        if not s:raise ValueError('Stream not found')
        return await self.command(s.browser,op,stream_id=sid,**args)
    def _find_stream(self,sid):return self.active_streams.get(sid)
    async def refresh_resources(self):
        async with self._resource_lock:
            now=time.monotonic()
            if self._resource_checked and now-self._resource_checked<5:return self.resources.snapshot
            snapshot=await asyncio.to_thread(self.resources.sample)
            self._resource_checked=now
            if now-self._resource_logged>=60:
                log.info('Resource sample: %s',json.dumps(snapshot,allow_nan=False))
                self._resource_logged=now
            return snapshot
    async def _check_open_resources(self):
        if len(self.active_streams)>=self.max_streams:raise ValueError('Stream capacity reached; existing streams preserved')
        await self._check_memory()
    async def _check_memory(self):
        snapshot=await self.refresh_resources()
        if self.config.get('session',{}).get('memory_guard',True)and snapshot['state']!='ok':
            raise ValueError('New streams deferred: '+snapshot['message']+'; existing streams preserved')
    async def launch_catalog_game(self, approved, receipt):
        sid = approved.get('id')
        if (any(not isinstance(approved.get(k), str) or not approved[k].strip() for k in ('title', 'sport'))
                or type(approved.get('start_ms')) is not int):
            raise ValueError('Incomplete game identity')
        if not isinstance(receipt, str) or not re.fullmatch('[a-f0-9]{32}', receipt):
            raise ValueError('Missing launch receipt')
        if 'ipad-launch-v1' not in self._companion_info.get('firefox',{}).get('capabilities',[]):
            raise ValueError('Upgrade Firefox Companion')
        if not isinstance(sid, str) or not re.fullmatch(r'[a-zA-Z0-9_-]{1,180}', sid):
            raise ValueError('Invalid catalog ID')
        async with self._lock:
            catalog = await self._catalog(max_age=0, stale_ok=0)
            rows = [m for m in catalog['matches'] if m['id'] == sid]
            if len(rows) != 1 or not 0 <= time.time()*1000-catalog['fetched_at'] < 30000:
                raise ValueError('No fresh unique match')
            row = rows[0]
            if (row.get('stable_start') is not True or type(row.get('date')) is not int
                    or row.get('date') != approved['start_ms'] or row.get('title') != approved['title']
                    or row.get('category') != approved['sport']):
                raise ValueError('Game identity changed')
            if (row['live'] is not True or not 0 < row['date'] < 253402300799000 or
                    not row['sources'] or not self._browser_ready.get('firefox') or
                    sid in self.suppressed | self._ownership_lost | self._releasing):
                raise ValueError('Unavailable game')
            existing = self.active_streams.get(sid)
            if existing:
                if existing.browser != 'firefox' or existing.parked:
                    raise ValueError('Conflicting stream')
                return dict(success=True, id=sid, opened=False)
            if sid in self._recovery:
                raise ValueError('Existing recovery state')
            source = self.catalog.rank(row['sources'], row['category'])[0]['url']
            await self._open(sid, source, row['title'], 'firefox', receipt=receipt)
            return dict(success=True, id=sid, opened=True, receipt=receipt)

    async def _open(self,sid,url,label,browser,session_id=None,allow_replacement=False,receipt=None):
        async with self._opening_lock:
            if receipt and (not self._openable(sid) or sid in self._recovery):
                raise ValueError('Stream state changed')
            if sid in self.active_streams:return
            selected=self._recovery.get(sid,{})
            user_source=selected.get('user_source')is True and selected.get('url')==url
            # Catalog providers rotate player hosts the signed allowlist cannot name, so their URLs
            # travel as companion user sources while staying eligible for automatic recovery.
            # An explicit paste stays pinned even when discovery also knows that URL.
            catalog=(user_source and selected.get('catalog')is True)or(not user_source and self.catalog.known_url(url)and not allowlisted(url))
            user_source=user_source or catalog
            if user_source:
                validate_user_source_url(url)
                if USER_SOURCE_CAPABILITY not in self._companion_info.get(browser,{}).get('capabilities',[]):raise ValueError('Install signed companion '+USER_SOURCE_VERSION+' to use '+('catalog sources'if catalog else 'a supplied URL')+'; existing streams preserved')
            else:validate_url(url)
            host=urlparse(url).hostname or ''
            if (host=='onhockey.tv'or host.endswith('.onhockey.tv'))and 'onhockey-v1'not in self._companion_info.get(browser,{}).get('capabilities',[]):
                raise ValueError('OnHockey needs signed companion 0.2.6 or later; existing streams preserved')
            await self._check_open_resources()
            record=await self.command(browser,'open',stream_id=sid,url=url,label=label,session_id=session_id,start_muted=self.config.get('session',{}).get('start_muted',True),allow_replacement=allow_replacement,**({'ipadReceipt':receipt} if receipt else {}),**({'user_source':True}if user_source else {}))
            if receipt and (not isinstance(record,dict) or record.get('ipadReceipt') != receipt):
                raise ValueError('Launch receipt mismatch')
            if user_source and(not isinstance(record,dict)or record.get('url')!=url or record.get('userSource')is not True):
                raise ValueError('Browser did not confirm the selected URL; source remains saved for retry')
            if catalog:
                saved=self._recovery.setdefault(sid,dict(attempts=0,tried=[],created_at=time.time()))
                saved.update(url=url,user_source=True,catalog=True)
            self._add(sid,dict(url=url,label=label,browser=browser,session_id=session_id,user_source=user_source));self._save()
            self.catalog.reliability.opened(sid,url)
            self._start_autoplay(sid)
            if isinstance(record,dict)and all(k in record for k in ('tabId','windowId','token')):
                self._placement_startup[sid]=(self.active_streams[sid],dict(record),asyncio.get_running_loop().time()+PLACEMENT_READY_TIMEOUT)
            self._needs_fill.add(sid)
    async def watch_url(self,url,label=None):
        try:
            if len(self.active_streams)>=self.max_streams:raise ValueError('Stream capacity reached')
            await self._open('manual-'+uuid.uuid4().hex[:12],url,label or 'Stream',self.browser_engine)
            return 'Stream window opened in your regular browser; playback may need a click'
        except ValueError as e:return '❌ '+str(e)
    async def probe_open(self,url,label=None):
        """Open any https page as an isolated test stream: full TV placement, no session, never auto-recovered."""
        validate_user_source_url(url)
        if any(not sid.startswith('probe-')for sid in self.active_streams):raise ValueError('Real streams are active; probes only run on an idle controller')
        sid='probe-'+uuid.uuid4().hex[:10]
        async with self._lock:
            self._recovery[sid]=dict(attempts=0,tried=[],created_at=time.time(),user_source=True,url=url)
            await self._open(sid,url,label or 'Probe',self.browser_engine)
            tv=self._displays().get('tv')
            if tv:
                try:await self._place([dict(stream_id=sid,display='tv',x=tv['x'],y=tv['y'],width=tv['width'],height=tv['height'])])
                except Exception:log.exception('Probe placement deferred')
        return sid

    async def probe_report(self,sid):
        s=self.active_streams.get(sid)
        if not s:return {'present':False}
        now=time.time()
        rows={str(k[1]):dict(age=round(now-v[0],1),state=v[1].get('state'),w=v[1].get('width'),h=v[1].get('height'),t=v[1].get('current_time'),paused=v[1].get('paused'),page_error=v[1].get('page_error'),buffer_ahead=v[1].get('buffer_ahead_seconds'))for k,v in self._frames.items()if k[0]==sid}
        out={'present':True,'url':s.url,'health':dict(s.health_monitor.stats),'frames':rows,'buffering':dict(self._buffer_watch.get(sid,{})),'autoplay':getattr(s,'autoplay',None),'needs_fill':sid in self._needs_fill,'unplaced':sid in self._unplaced}
        try:
            inv=await asyncio.wait_for(self.command(s.browser,'inventory'),4);out['fill']=(inv.get(sid)or{}).get('fill')if isinstance(inv,dict)else None
        except Exception:out['fill']=None
        try:
            from x11_windows import window_for_page,window_matches
            tv=self._displays().get('tv');wid=await asyncio.wait_for(window_for_page(s.page),6)
            out['window_fullscreen']=bool(tv and await asyncio.to_thread(window_matches,wid,dict(x=tv['x'],y=tv['y'],width=tv['width'],height=tv['height']),fullscreen=True))
        except Exception as e:out['window_fullscreen']=None;out['window_error']=type(e).__name__
        return out

    async def probe_close(self,sid):
        if not sid.startswith('probe-'):raise ValueError('Only probe streams can be closed here')
        async with self._lock:
            if sid in self.active_streams:
                self.suppressed.add(sid)
                try:await self.command_for(sid,'close')
                finally:
                    self.active_streams.pop(sid,None);self._releasing.discard(sid);self._recovery.pop(sid,None);self._needs_fill.discard(sid);self._unplaced.discard(sid)
            self._save()
    async def watch(self,team,site=None):return '❌ Choose a listed live game or a Streamed watch URL'
    async def keepalive(self):return 'Companion health is report-only; personal tabs are not automatically adopted'
    async def stop(self,sid=None):
        failed=[]
        async with self._lock:
            if sid is None:self.session=None
            self._layout_ids=();self._visible_ids=();self._slot_rows={}
            self._save()
            targets=[sid] if sid else list(self.active_streams)
            for target in targets:
                if target in self.active_streams:
                    self.suppressed.add(target)
                    try:await self.command_for(target,'close')
                    except Exception as e:
                        log.warning('Stream close unavailable: %s',type(e).__name__);failed.append(target);continue
                    self.active_streams.pop(target,None);self._releasing.discard(target)
            self._save()
        return ('Tracking stopped; could not close '+', '.join(failed))if failed else 'Stopped selected StreamKeeper-owned windows'
    async def force_reload(self,sid=None):
        targets=[sid] if sid else list(self.active_streams);skipped=[]
        for target in targets:
            if time.time()-self._reload_times.get(target,0)<600:
                if sid:return '❌ Reload budget: at most once per stream per 10 minutes'
                skipped.append(target);continue
            await self.command_for(target,'reload');self._reload_times[target]=time.time()
            if target in self.active_streams:self._begin_launch(self.active_streams[target])
            for key in list(self._frames):
                if key[0]==target:del self._frames[key];self._progress.pop(key,None);self._frame_progress.pop(key,None)
            # A reloaded page starts from scratch, so the autoplay ladder runs again for it.
            self._start_autoplay(target)
        if skipped and len(skipped)==len(targets):return '❌ Reload budget: at most once per stream per 10 minutes'
        return 'Explicit reload requested'+('; skipped (reloaded within 10 minutes): '+', '.join(skipped)if skipped else '')
    async def force_unmute(self,sid=None):
        for target in ([sid] if sid else list(self.active_streams)):await self.command_for(target,'unmute')
        return 'Unmute requested'
    def audio_capabilities(self):
        result={}
        for browser in ('firefox','chromium'):
            info=self._companion_info.get(browser,{})
            available=bool(browser in self.connections and self._browser_ready.get(browser)and 'audio-v1'in info.get('capabilities',[]))
            volume=available and 'primary-volume-v1'in info.get('capabilities',[])
            result[browser]={'available':available,'muted':available,'volume':volume,'version':info.get('version'),'reason':None if available else 'Install/connect signed companion 0.2.0 or later for mute control','volume_reason':None if volume else 'Install/connect signed companion 0.2.1 or later for primary-video volume control'}
        return result

    def _playback_target(self,sid,expected=None):
        stream=self.active_streams.get(sid)
        if not stream or (expected is not None and stream is not expected) or stream.parked or sid in self._releasing or sid in self._ownership_lost or sid in self.suppressed:
            raise ValueError('Choose a visible owned stream with no pending transfer')
        connection=self.connections.get(stream.browser)
        if not connection or connection.closed or not self._browser_ready.get(stream.browser):
            raise ValueError('Browser companion disconnected; reconnect it before resuming')
        return stream

    def _primary_video(self,sid):
        # Aggregate status favors PLAYING children; a small ad must never prove
        # that the actual player resumed. The companion reports each frame's
        # largest video, so select the largest fresh video across those frames.
        now=time.time()
        rows=[(key,row)for key,row in self._frames.items()if key[0]==sid and 0<=now-row[0]<6 and row[1].get('width',0)>0 and row[1].get('height',0)>0]
        return max(rows,key=lambda item:(item[1][1]['width']*item[1][1]['height'],item[1][0]))if rows else None

    @staticmethod
    def _video_advanced(before,after):
        if after.get('state')!='PLAYING' or after.get('paused')is True or after.get('ended'):return False
        times=[before.get('current_time'),after.get('current_time')]
        if any(type(v)not in(int,float)or not math.isfinite(v)for v in times)or times[1]<=times[0]:return False
        frames=[before.get('decoded_frames'),after.get('decoded_frames')]
        if any(v is not None and (type(v)not in(int,float)or not math.isfinite(v))for v in frames):return False
        return None in frames or frames[1]>frames[0]

    async def _resume_playback_locked(self,sid,stream):
        # Health events do not take _lock and can supply evidence while this
        # operation serializes against layout, release, and audio mutations.
        self._playback_target(sid,stream)
        initial=self._primary_video(sid)
        previous={initial[0]:initial[1]}if initial else {}
        minimum_area=initial[1][1]['width']*initial[1][1]['height']if initial else 0
        requested_at=time.time();deadline=asyncio.get_running_loop().time()+PLAYBACK_CONFIRM_TIMEOUT
        command=asyncio.create_task(self.command_for(sid,'play'))
        try:
            while True:
                self._playback_target(sid,stream)
                sample=self._primary_video(sid)
                if sample:
                    key,(observed,health)=sample
                    prior=previous.get(key)
                    if observed>requested_at and health['width']*health['height']>=minimum_area:
                        if prior and observed>prior[0] and self._video_advanced(prior[1],health):
                            return {'success':True,'stream_id':sid,'playback_confirmed':True,'message':'Playback resumed; fresh video progress confirmed'}
                        previous[key]=(observed,health)
                remaining=deadline-asyncio.get_running_loop().time()
                if remaining<=0:break
                await asyncio.sleep(min(PLAYBACK_POLL_INTERVAL,remaining))
            return {'success':False,'stream_id':sid,'playback_confirmed':False,'message':'Playback was not confirmed. The browser or player may block remote play; click Play in this stream window, then refresh status.'}
        finally:
            if not command.done():command.cancel()
            await asyncio.gather(command,return_exceptions=True)

    def _autoplay_steps(self):
        configured=self.config.get('session',{}).get('autoplay_steps')
        if isinstance(configured,list)and configured:return tuple(step for step in AUTOPLAY_STEPS if step in configured)or AUTOPLAY_STEPS
        return AUTOPLAY_STEPS

    def _start_autoplay(self,sid):
        # Only the newest ladder for the current page may act; a replaced source or reloaded page starts its own.
        stream=self.active_streams.get(sid);token=object()
        if stream is not None and isinstance(getattr(stream,'launch',None),dict):stream.launch['ladder']=token
        task=asyncio.create_task(self._run_autoplay_ladder(sid,token))
        self._autoplay_tasks.add(task);task.add_done_callback(self._autoplay_tasks.discard)

    def _is_advancing(self,sid):
        primary=self._primary_video(sid)
        return bool(primary and primary[1][1].get('state')=='PLAYING'and primary[1][1].get('paused')is not True and not primary[1][1].get('ended'))

    async def _wait_for_advance(self,sid,started,timeout):
        # Returns 'advanced', 'stalled' (video seen but no progress) or 'no_telemetry' (no frame reported video).
        loop=asyncio.get_running_loop();deadline=loop.time()+timeout;seen={};telemetry=False
        while True:
            for key,(observed,health)in list(self._frames.items()):
                if key[0]!=sid or observed<=started or health.get('width',0)<=0 or health.get('height',0)<=0:continue
                telemetry=True
                prior=seen.get(key)
                if prior is None:seen[key]=health
                elif self._video_advanced(prior,health):return 'advanced'
                else:seen[key]=health
            remaining=deadline-loop.time()
            if remaining<=0:return 'stalled'if telemetry else 'no_telemetry'
            await asyncio.sleep(min(.5,remaining))

    async def _frame_click(self,sid):
        geometry=await self.command_for(sid,'frame_rects')
        if not isinstance(geometry,dict)or'offset_x'not in geometry or'offset_y'not in geometry:raise ValueError('Player geometry unavailable')
        rects=[r for r in geometry.get('rects',[])if r.get('tag')=='IFRAME'and r.get('w',0)>=200 and r.get('h',0)>=150]
        if not rects:raise ValueError('No player frame to click')
        frame=max(rects,key=lambda r:r['w']*r['h'])
        dpr=float(geometry.get('dpr')or 1)
        x=round((geometry['offset_x']+frame['x']+frame['w']/2)*dpr);y=round((geometry['offset_y']+frame['y']+frame['h']/2)*dpr)
        if not any(d['x']<=x<d['x']+d['width']and d['y']<=y<d['y']+d['height']for d in self.display_probe.get('displays',{}).values()):raise ValueError('Click point is off the connected displays')
        await asyncio.to_thread(click_point,x,y)

    async def _autoplay_step(self,sid,step):
        if step=='play_control':
            return await self.command_for(sid,step,catalog_source=self._recovery.get(sid,{}).get('catalog')is True)
        if step in('play','pointer'):return await self.command_for(sid,step)
        if step=='os_click':return await self._frame_click(sid)
        raise ValueError('Unknown autoplay step '+step)

    def _record_autoplay(self,stream,step,outcome):
        log.info('Autoplay step=%s outcome=%s stream=%s site=%s',step,outcome,stream.id,stream.site)
        record=dict(at=round(time.time(),1),stream_id=stream.id,site=stream.site,step=step,outcome=outcome)
        try:
            with self.state_path.with_name('autoplay-outcomes.jsonl').open('a',encoding='utf-8')as handle:handle.write(json.dumps(record)+'\n')
        except OSError as exc:log.warning('Autoplay outcome not recorded: %s',exc)

    async def _run_autoplay_ladder(self,sid,token=None):
        await asyncio.sleep(AUTOPLAY_GRACE)
        stream=self.active_streams.get(sid)
        if not stream:return
        current=lambda:self.active_streams.get(sid)is stream and(token is None or stream.launch.get('ladder')is token)
        if not current():return
        stats=stream.health_monitor.stats
        if self._is_advancing(sid):
            stats['autoplay']={'step':None,'state':'playing'};return
        for step in self._autoplay_steps():
            if not current() or sid in self._releasing or getattr(stream,'parked',False):return
            if self._is_advancing(sid):
                stats['autoplay']={'step':None,'state':'playing'};return
            stats['autoplay']={'step':step,'state':'trying'}
            started=time.time()
            try:await self._autoplay_step(sid,step)
            except Exception as exc:log.warning('Autoplay step %s failed for %s: %s',step,sid,exc,exc_info=True)
            outcome=await self._wait_for_advance(sid,started,AUTOPLAY_STEP_TIMEOUT)
            if not current():return
            self._record_autoplay(stream,step,outcome)
            if outcome=='advanced':
                stats['autoplay']={'step':step,'state':'playing'};return
        stats['autoplay']={'step':None,'state':'needs_click'}

    async def _embedded_unmute(self,sid):
        # Cross-origin embeds report no media, so only an in-frame unmute control is tried; mute controls are never clicked.
        try:await self.command_for(sid,'volume_control');return ['volume_control']
        except(ValueError,TimeoutError)as exc:log.info('Embedded unmute failed for %s: %s',sid,exc);return[]

    async def resume_playback(self,sid):
        if not isinstance(sid,str)or not sid:raise ValueError('stream_id is required')
        async with self._lock:
            try:return await self._resume_playback_locked(sid,self._playback_target(sid))
            except ValueError as exc:return {'success':False,'stream_id':sid,'playback_confirmed':False,'message':str(exc)}

    async def _protect_unmute_locked(self,sid,stream,started_at,confirmed_at,primary):
        deadline=asyncio.get_running_loop().time()+UNMUTE_OBSERVE_TIMEOUT
        while True:
            try:self._playback_target(sid,stream)
            except ValueError as exc:return {'playback_confirmed':False,'playback_warning':str(exc)}
            sample=self._primary_video(sid)
            if sample and sample[0]==primary[0] and sample[1][0]>started_at:
                health=sample[1][1]
                if health.get('state')=='PAUSED' or health.get('paused')is True:
                    try:result=await self._resume_playback_locked(sid,stream)
                    except ValueError as exc:result={'success':False,'message':str(exc)}
                    if result['success']:return {'playback_confirmed':True}
                    return {'playback_confirmed':False,'playback_warning':result['message']}
                if sample[1][0]>confirmed_at and self._video_advanced(primary[1][1],health):
                    return {'playback_confirmed':True}
            remaining=deadline-asyncio.get_running_loop().time()
            if remaining<=0:return {'playback_confirmed':False,'playback_warning':'Audio settings applied; fresh playback status was not confirmed. Refresh status and use Resume or click Play in this stream window if paused.'}
            await asyncio.sleep(min(PLAYBACK_POLL_INTERVAL,remaining))

    async def set_audio(self,sid,muted,volume=None):
        if not isinstance(sid,str)or not sid or sid not in self.active_streams:raise ValueError('Choose an active owned stream')
        if type(muted)is not bool:raise ValueError('muted must be boolean')
        if volume is not None and (type(volume)not in(int,float)or not math.isfinite(volume)or not 0<=volume<=1):raise ValueError('volume must be a finite number from 0 to 1')
        async with self._lock:
            stream=self.active_streams.get(sid)
            if not stream or sid in self._releasing or sid in self._ownership_lost:raise ValueError('Owned stream is unavailable')
            if not self.audio_capabilities()[stream.browser]['available']:raise NotImplementedError('Mute and volume require signed companion 0.2.0 or later; existing Unmute remains available')
            primary=self._primary_video(sid)
            protect=not muted and primary and primary[1][1].get('state')=='PLAYING' and primary[1][1].get('paused')is not True and not primary[1][1].get('ended')
            audio_started=time.time()
            args={'muted':muted}
            if volume is not None:
                if not self.audio_capabilities()[stream.browser]['volume']:raise NotImplementedError('Install/connect signed companion 0.2.1 or later for primary-video volume control; mute/unmute remains available')
                if not primary or type(primary[0][1])is not int or primary[0][1]<0:raise ValueError('Fresh primary video unavailable; wait for the player and refresh status before changing volume')
                args.update(volume=volume,primary_frame_id=primary[0][1])
            try:result=await self.command_for(sid,'audio',**args)
            except (ValueError,TimeoutError)as exc:raise ValueError(str(exc)+'; some audio settings may have changed. Refresh status before retrying')from exc
            if not muted and isinstance(result,dict)and result.get('media_count')==0:
                attempts=await self._embedded_unmute(sid)
                return {'success':True,'stream_id':sid,'muted':muted,'confirmed':False,'message':'Player is embedded, so audio cannot be verified from the page; tried '+(', '.join(attempts)or'nothing')+'. Check the stream window for sound.'}
            if not isinstance(result,dict)or result.get('confirmed')is not True or result.get('muted')is not muted or type(result.get('media_count'))is not int or result['media_count']<1 or type(result.get('video_count'))is not int or not 1<=result['video_count']<=result['media_count'] or (volume is not None and (type(result.get('volume'))not in(int,float)or result.get('volume')!=volume or type(result.get('primary_frame_id'))is not int or result['primary_frame_id']!=args['primary_frame_id'])):
                raise ValueError('Browser did not confirm all audio settings; some may have changed. Refresh status before retrying')
            stream.health_monitor.stats['muted']=muted
            if volume is not None:
                stream.health_monitor.stats['volume']=volume
                # Retain confirmed audio until the primary's next heartbeat.
                # Do not extend video freshness or alter progress evidence.
                cached=self._frames.get(primary[0])
                if cached:
                    self._frames[primary[0]]=(cached[0],{**cached[1],'muted':muted,'volume':volume})
            playback=await self._protect_unmute_locked(sid,stream,audio_started,time.time(),primary)if protect else {}
            message='Browser confirmed audio settings'
            if playback.get('playback_warning'):message+='; '+playback['playback_warning']
            return {'success':True,'stream_id':sid,'muted':muted,'volume':result.get('volume'),'confirmed':True,'message':message,**playback}

    async def seek(self,sid,to=None,delta=None):
        if not self.active_streams.get(sid):raise ValueError('Stream not found')
        if (to is None)==(delta is None):raise ValueError('Provide exactly one of to or delta')
        for value in (to,delta):
            if value is not None and (type(value)not in(int,float)or not math.isfinite(value)):raise ValueError('Seek value must be a number')
        if to is not None and to<0:raise ValueError('Seek position must be positive')
        result=await self.command_for(sid,'seek',**({'to':float(to)}if to is not None else{'delta':float(delta)}))
        if not isinstance(result,dict)or result.get('confirmed')is not True:raise ValueError('Player did not confirm the seek')
        return {'success':True,'current_time':result.get('current_time'),'duration':result.get('duration'),'message':'Moved to '+time.strftime('%H:%M:%S',time.gmtime(result.get('current_time')or 0))}
    async def player_sources(self,sid,include_catalog=True):
        if not isinstance(sid,str)or sid not in self.active_streams:raise ValueError('Choose an active owned game')
        stream=self.active_streams[sid]
        supported=USER_SOURCE_CAPABILITY in self._companion_info.get(stream.browser,{}).get('capabilities',[])
        custom={'available':supported,'requires_companion':None if supported else USER_SOURCE_VERSION,'current_url':stream.url if getattr(stream,'user_source',False)else None}
        if not include_catalog:return dict(stream_id=sid,choices=[],user_source=custom)
        matches=(await asyncio.wait_for(self._catalog(max_age=60),15))['matches']
        row=next((r for r in matches if r.get('id')==sid),None)
        if not row:raise ValueError('This game is no longer in the source catalog')
        labels={p.name:p.label for p in self.catalog.providers};counts={};choices=[];failing_hosts=self.catalog.failing_hosts()
        for item in self.catalog.rank(row['sources'],row['category'])[:30]:
            counts[item['provider']]=counts.get(item['provider'],0)+1
            language=item['label']+(' · '+item['language']if item.get('language')else '')
            choices.append(dict(url=item['url'],source=labels.get(item['provider'],item['provider']),provider=item['provider'],number=counts[item['provider']],language=language[:80],hd=item.get('hd')is True,viewers=item.get('viewers'),current=item['url']==stream.url,
                                reliability=self.catalog.reliability.rating(item['provider'],row['category'],item['url']),host_failing=(urlparse(item['url']).hostname or '').removeprefix('www.')in failing_hosts))
        # Wrestling games may also switch to a watch-wrestling embed resolved by Mithrandir.
        return dict(stream_id=sid,sport=row['category'],choices=choices,wrestling=row.get('category')=='wrestling',user_source=custom)

    async def switch_source(self,sid=None,url=None,user_source=False):
        if type(user_source)is not bool:return '❌ Invalid supplied URL selection'
        try:
            if user_source:validate_user_source_url(url);options=None
            else:
                options=await asyncio.wait_for(self.player_sources(sid),20)
        except (ValueError,TimeoutError,aiohttp.ClientError)as e:return '❌ '+(str(e)or'Source lookup timed out; try again')
        async with self._lock:
            released=False
            try:
                stream=self.active_streams.get(sid)
                if not stream or stream.parked or sid in self._releasing or sid in self._ownership_lost:raise ValueError('Choose a visible, owned game with no pending transfer')
                if user_source and USER_SOURCE_CAPABILITY not in self._companion_info.get(stream.browser,{}).get('capabilities',[]):raise ValueError('Install signed companion '+USER_SOURCE_VERSION+' to use a supplied URL; existing stream preserved')
                if not user_source and (not isinstance(url,str)or (url not in {c['url']for c in options['choices']} and not (url.startswith('https://dailywrestling.cc/embed/')and options.get('wrestling')))):raise ValueError('Choose an available source from this game')
                if url.startswith('https://dailywrestling.cc/embed/'):validate_url(url)
                if url==stream.url:return 'Already using this source'
                await self._check_memory()
                audit=await self.command(stream.browser,'inventory')
                if not isinstance(audit,dict)or sid not in audit or self._inventory_errors.get(stream.browser):raise ValueError('Ownership audit failed; source unchanged')
                if self.active_streams.get(sid)is not stream:raise ValueError('Game changed while loading sources')
                placements=[p for p in self.layout_status.get('placements',[])if p['stream_id']in self.active_streams]
                record=self._recovery.setdefault(sid,dict(attempts=0,tried=[],created_at=time.time()))
                record.update(pending_release=True,url=url,user_source=user_source,last_action=time.time(),message='Manual source switch requested');record.pop('since',None);record.pop('catalog',None)
                # Ben's pick starts clean: a pending buffer switch must not replace it, and old stalls belong to the old feed.
                record.pop('buffer_switch',None);self._buffer_watch[sid]=dict(episodes=0,switches=self._buffer_watch.get(sid,{}).get('switches',0),buffering=False,playing=False)
                self._releasing.add(sid);self._save()
                if await self.command_for(sid,'close')is not True:raise ValueError('Source close unconfirmed; no replacement opened')
                audit=await self.command(stream.browser,'inventory')
                if not isinstance(audit,dict)or sid in audit or self._inventory_errors.get(stream.browser):raise ValueError('Source release unconfirmed; no replacement opened')
                self.active_streams.pop(sid,None);self._releasing.discard(sid);record['pending_release']=False;self._save()
                released=True;self._manual_signature=();self._layout_ids=()
                if sid in self.suppressed or sid in self._ownership_lost:raise ValueError('Game was closed; replacement blocked')
                for key in list(self._frames):
                    if key[0]==sid:del self._frames[key];self._progress.pop(key,None)
                await self._open(sid,url,stream.team,stream.browser,stream.session_id)
                record['message']='Manual source opened'
                self._manual_signature=();self._layout_ids=();self._save()
                if placements:
                    result=await self._place(placements)
                    if not result['success']:return 'Source opened; layout retry pending: '+result['message']
                return 'Source switched; fullscreen and display slot preserved'
            except Exception as e:
                if released:
                    if sid in self.active_streams:
                        record['message']='Source opened; layout retry pending';self._save()
                        return '❌ Source opened; layout retry pending: '+(str(e)or'Controller timed out')
                    record['message']='Manual source retry pending: '+str(e);self._save()
                    return '❌ Source released; selected source saved for session retry: '+str(e)
                return '❌ '+(str(e)or'Controller timed out; ownership confirmation required')
    async def take_screenshot(self,sid=None):return None
    async def get_status(self,sid=None):return json.dumps(self.extra_status())
    async def set_tab_view(self,sid,enabled):
        for target in ([sid] if sid else list(self.active_streams)):await self.command_for(target,'fill',enabled=enabled)
        return {'success':True,'message':'Tab fill setting updated'}
    async def restore_live_layout(self,display):
        """Reapply current intent only: never open, close, transfer, or rank games."""
        async with self._lock:
            await self.refresh_displays()
            if display not in self._displays():raise ValueError('Display is disconnected, unverified, or excluded by viewing mode')
            if not self.session:raise ValueError('No active viewing session')
            placements=[p for p in (self.plan or {}).get('placements',[]) if p.get('display')==display]
            if not placements:raise ValueError('No live placement on this display')
            if any(p['stream_id'] not in self.active_streams or self.active_streams[p['stream_id']].parked or p['stream_id'] in self._releasing or p['stream_id'] in self._ownership_lost for p in placements):raise ValueError('Live display is changing; refresh status before restoring')
            for p in placements:
                if await self.command_for(p['stream_id'],'fill',enabled=True) is not True:raise ValueError('Player fill request was not accepted; layout unchanged')
            previous=(self.plan or {}).get('placements',[])
            result=await self._place(placements)
            if result['success']:
                self.layout_status={**result,'placements':[p for p in previous if p.get('display')!=display]+placements}
                return {**self.layout_status,'message':'Live display restored; current games and draft preserved'}
            self.layout_status={**result,'placements':previous}
            return result

    async def _maintain_tv_focus(self):
        # Only the active full-size TV slot is maintained. Escape disables fill
        # in the companion; respect that explicit exit until Restore is clicked.
        if not self.session or self._layout_backend() in ('kwin','win32'):return
        placements=[p for p in (self.plan or {}).get('placements',[])if p.get('display')=='tv']
        tv=self._displays().get('tv',{})
        if len(placements)!=1:return
        p=placements[0];sid=p['stream_id'];s=self.active_streams.get(sid)
        if not all(p.get(k)==tv.get(k)for k in ('x','y','width','height')) or not s or s.session_id!=self.session['id'] or s.parked or sid in self._releasing or sid in self._ownership_lost or not self._browser_ready.get(s.browser):return
        if sid in self._unplaced and not self._placement_startup.get(sid) and not(self._placement_retry_task and not self._placement_retry_task.done()):
            # A switched stream whose embed loaded slowly missed its 40s placement window; place it now instead of leaving it windowed.
            await self._place(placements);return
        records=await self.command(s.browser,'inventory')
        if not isinstance(records,dict) or self._inventory_errors.get(s.browser) or records.get(sid,{}).get('fill') is not True:return
        if self.active_streams.get(sid) is not s or sid in self._releasing or sid in self._ownership_lost:return
        from x11_windows import window_for_page,window_matches,wait_window_matches,move_window
        wid=await window_for_page(s.page)
        if not await asyncio.to_thread(window_matches,wid,p,fullscreen=True):
            await asyncio.to_thread(move_window,wid,p,fullscreen=True)
            if not await asyncio.to_thread(wait_window_matches,wid,p,fullscreen=True):raise ValueError('TV focus geometry not confirmed')
    async def arrange_streams(self,display,mode,ids=None):
        try:
            await self.refresh_displays()
            placements=plan_layout(self._displays(),self._display_target(display),mode,ids or list(self.active_streams))
            return await self._place(placements)
        except (ValueError,TimeoutError) as e:
            self.layout_status={'success':False,'message':str(e)};return self.layout_status
    async def _layout_command(self,sid,op,**args):
        """Retry only title/marker readiness, retaining the companion's ownership fence.

        Inventory can retain a just-created about:blank tab while mutation proof
        still refuses it. Compare the exact open receipt before treating that
        refusal (or a missing content receiver) as temporary. Never reopen it.
        """
        startup=self._placement_startup.get(sid)
        remaining=startup[2]-asyncio.get_running_loop().time()if startup else 0
        if startup and remaining<=0:
            self._placement_startup.pop(sid,None)
            raise ValueError('New owned stream tab did not become ready for placement within 40 seconds')
        try:
            if remaining>0:
                return await asyncio.wait_for(self.command_for(sid,op,**args),min(PLACEMENT_COMMAND_TIMEOUT,remaining))
            return await self.command_for(sid,op,**args)
        except (ValueError,TimeoutError)as exc:
            transient=isinstance(exc,TimeoutError)or str(exc)in (
                'Owned stream is unavailable','Owned stream is still loading',
                'Could not establish connection. Receiving end does not exist.',
                'The message port closed before a response was received.')
            if not transient or not startup or remaining<=0:raise
            stream,receipt,deadline=startup
            if self.active_streams.get(sid)is not stream or sid in self.suppressed|self._ownership_lost|self._releasing:raise
            remaining=deadline-asyncio.get_running_loop().time()
            if remaining<=0:raise
            try:audit=await asyncio.wait_for(self.command(stream.browser,'inventory'),min(PLACEMENT_COMMAND_TIMEOUT,remaining))
            except TimeoutError as audit_error:raise ValueError('Placement readiness audit timed out; ownership was not confirmed')from audit_error
            current=audit.get(sid)if isinstance(audit,dict)else None
            if self._inventory_errors.get(stream.browser)or not isinstance(current,dict)or any(current.get(k)!=receipt[k]for k in ('tabId','windowId','token')):
                raise ValueError('Placement ownership audit failed; exact opened tab is unavailable')from exc
            if self.active_streams.get(sid)is not stream or sid in self.suppressed|self._ownership_lost|self._releasing:raise
            raise PlacementPending(sid)from exc

    async def _place(self,placements):
        self._placement_generation+=1;generation=self._placement_generation
        if self._placement_retry_task:
            self._placement_retry_task.cancel();await asyncio.gather(self._placement_retry_task,return_exceptions=True)
            self._placement_retry_task=None
        result=await self._place_once(placements)
        self._note_placement(placements,result)
        await self._apply_fill(placements,result)
        if result.get('pending'):
            self._placement_retry_task=asyncio.create_task(self._retry_placement(placements,generation,self.session,self.manual_layout))
        return result

    async def _apply_fill(self,placements,result):
        """A tab opened by a source switch or recovery starts unfilled; give it the fill a manual restore would."""
        if result.get('pending') or not result.get('success'):
            placements=result.get('confirmed_placements',[]) if result.get('failed_streams') else []
        for p in placements:
            sid=p['stream_id']
            if sid in self._needs_fill and sid in self.active_streams and sid not in self._releasing:
                try:
                    if await self.command_for(sid,'fill',enabled=True) is True:self._needs_fill.discard(sid)
                except Exception:log.exception('Player fill deferred; will retry on next placement')

    def _note_placement(self,placements,result):
        ids={p['stream_id']for p in placements}
        if result.get('failed_streams'):
            self._unplaced.difference_update(p['stream_id'] for p in result['confirmed_placements'])
            self._unplaced.update(result['failed_streams'])
            return
        if result.get('pending'):return
        if result.get('success'):self._unplaced-=ids
        else:self._unplaced|=ids

    async def _retry_placement(self,placements,generation,session,manual):
        targets={p['stream_id']:self.active_streams.get(p['stream_id'])for p in placements}
        confirmed={p['stream_id']:p for p in self.layout_status.get('confirmed_placements',[])
                   if p in placements} if self.layout_status.get('failed_streams') else {}
        while True:
            await asyncio.sleep(PLACEMENT_RETRY_INTERVAL)
            async with self._lock:
                if generation!=self._placement_generation:return
                if self.session is not session or self.manual_layout is not manual or any(self.active_streams.get(sid)is not stream or sid in self.suppressed|self._ownership_lost|self._releasing for sid,stream in targets.items()):
                    self.layout_status={'success':False,'pending':False,'message':'Placement canceled because session or stream ownership changed'};return
                try:
                    # Revalidate the original open receipt even when the next
                    # marker command succeeds; a restored/replaced tab is not
                    # the tab accepted for this bounded retry.
                    for sid in targets.keys()-confirmed.keys():
                        startup=self._placement_startup.get(sid)
                        if not startup:continue
                        remaining=startup[2]-asyncio.get_running_loop().time()
                        if remaining<=0:raise ValueError('New owned stream tab did not become ready for placement within 40 seconds')
                        audit=await asyncio.wait_for(self.command(startup[0].browser,'inventory'),min(PLACEMENT_COMMAND_TIMEOUT,remaining))
                        current=audit.get(sid)if isinstance(audit,dict)else None
                        if self._inventory_errors.get(startup[0].browser)or not isinstance(current,dict)or any(current.get(k)!=startup[1][k]for k in ('tabId','windowId','token')):
                            raise ValueError('Placement ownership audit failed; exact opened tab is unavailable')
                    if any(self.active_streams.get(sid)is not stream or sid in self.suppressed|self._ownership_lost|self._releasing for sid,stream in targets.items()):raise ValueError('Placement ownership changed')
                    remaining_plans=[p for p in placements if p['stream_id'] not in confirmed]
                    result=await self._place_once(remaining_plans)
                    if result['success']:
                        result['placements']=placements
                    else:
                        confirmed.update((p['stream_id'],p) for p in result.get('confirmed_placements',[]) if p in remaining_plans)
                        result['confirmed_placements']=list(confirmed.values())
                except Exception as exc:
                    log.exception('New owned tab placement retry failed')
                    result=self.layout_status={'success':False,'message':'Placement retry failed: '+(str(exc)or type(exc).__name__)}
                if confirmed and not result['success']:
                    result['confirmed_placements']=list(confirmed.values())
                    result['placements']=placements
                    self._unplaced.difference_update(confirmed)
                self._note_placement([p for p in placements if p['stream_id'] not in confirmed],result)
                await self._apply_fill(placements,result)
                if result.get('pending'):continue
                if result['success']:
                    if manual is not None:self._manual_signature=tuple((p['stream_id'],p['x'],p['y'],p['width'],p['height'])for p in placements)
                    elif session is not None:self._layout_ids=tuple(p['stream_id']for p in placements)
                elif not result.get('pending'):self.errors.append(result['message'])
                self._save();return

    async def _place_once(self,placements):
        try:
            await self.refresh_displays()
            displays=self._displays()
            for p in placements:
                region=displays.get(p.get('display'))
                if not region or p['x']<region['x']or p['y']<region['y']or p['x']+p['width']>region['x']+region['width']or p['y']+p['height']>region['y']+region['height']:raise ValueError('Placement targets an unavailable display or stale desktop geometry')
            borderless=self.config.get('layout',{}).get('borderless',True) is not False
            if any(p['stream_id'] not in self.active_streams for p in placements):raise ValueError('Unknown stream')
            backend=self._layout_backend()
            if backend=='kwin':
                from kwin_layout import arrange_windows
                result=await arrange_windows(self.active_streams,placements,borderless=borderless)
            elif backend=='win32':
                from win32_windows import arrange_windows
                result=await arrange_windows(self.active_streams,placements,borderless=borderless)
            else:
                from x11_windows import window_for_page,move_window,wait_window_matches
                # Identify every window before moving any; never move a shared personal window.
                windows=[await window_for_page(self.active_streams[p['stream_id']].page)for p in placements]
                if len(set(windows))!=len(windows):raise ValueError('Streams must occupy separate windows')
                tv=displays.get('tv',{})
                for wid,p in zip(windows,placements):
                    # A reserved half-slot stays tiled even if its other game is pending.
                    focus=sum(q.get('display')=='tv'for q in placements)==1 and p.get('display')=='tv' and all(p.get(k)==tv.get(k)for k in ('x','y','width','height'))
                    await asyncio.to_thread(move_window,wid,p,fullscreen=focus,borderless=borderless)
                    if focus and not await asyncio.to_thread(wait_window_matches,wid,p,fullscreen=True):raise ValueError('TV focus geometry not confirmed')
                result={'success':True,'message':'X11 placement requested; full-TV focus geometry confirmed when applicable'}
            for p in placements if result['success'] else result.get('confirmed_placements',[]):
                self._placement_startup.pop(p['stream_id'],None)
            self.layout_status={**result,'placements':placements};return self.layout_status
        except PlacementPending as e:
            confirmed=self.layout_status.get('placements',[])if self.layout_status.get('success')else self.layout_status.get('confirmed_placements',[])
            pending=[p['stream_id']for p in placements if p['stream_id']in self._placement_startup]
            self.layout_status={'success':False,'pending':True,'pending_stream_ids':pending or [e.stream_id],'confirmed_placements':confirmed,'message':str(e),'placements':placements};return self.layout_status
        except (ValueError,TimeoutError) as e:
            self.layout_status={'success':False,'message':str(e)};return self.layout_status
    def extra_status(self):
        return {'cast':self.cast.snapshot(),'resources':self.resources.snapshot,'stream_capacity':self.max_streams,'memory_guard':self.config.get('session',{}).get('memory_guard',True),'displays':self.display_probe.get('displays',{}),'connected_displays':list(self.display_probe.get('displays',{})),'display_probe':self.display_probe,'viewing':{'mode':self.viewing_mode},'keepalive':{**self.local_keepalive,**{k:v for k,v in self._local_care.items()if k in ('state','message','attempts','next_retry')}},'control_mode':'regular','buffering':{sid:dict(w)for sid,w in self._buffer_watch.items()if sid in self.active_streams},'audio_capabilities':self.audio_capabilities(),'browser_connections':{b:bool(b in self.connections and self._browser_ready.get(b))for b in ('firefox','chromium')},'session':{'active':bool(self.session),'group_id':(self.session or{}).get('group_id'),'group_epoch':(self.session or{}).get('group_epoch'),'ownership_lost':sorted(self._ownership_lost),'recovery':self._recovery,'plan':self.plan,'errors':self.errors,'suppressed':sorted(self.suppressed),'manual_layout':self.manual_layout,'saved_layout':self.saved_layout},'catalog':{'providers':self.catalog.provider_summary(),'fetched_at':(self.catalog.last or{}).get('fetched_at')}}
    async def _catalog(self,max_age=0,stale_ok=0):
        # Every provider is polled together; one failing site only drops its sources.
        age=time.time()-self.catalog.last_at if self.catalog.last else None
        if age is not None and age<=max_age:return self.catalog.last
        # Single flight: concurrent callers (Gwaihir browse, session poll, source picker) share one provider sweep.
        task=getattr(self,'_catalog_task',None)
        if task is None or task.done():
            task=self._catalog_task=asyncio.ensure_future(self.catalog.fetch(self._client))
            def sweep_done(t):
                if not t.cancelled()and t.exception():log.warning('Catalog sweep failed: %s',t.exception())
            task.add_done_callback(sweep_done)
        # Stale-while-revalidate: a browse request gets the last catalog now while the sweep finishes behind it.
        if age is not None and age<=stale_ok:return self.catalog.last
        return await asyncio.shield(task)
    async def discover(self,spec,until_ms=None,stale_ok=0):
        await self.refresh_displays()
        displays=self._displays();spec={**spec,'display':self._display_target(spec.get('display','dock'))}
        matches=(await self._catalog(max_age=CATALOG_PLAN_MAX_AGE,stale_ok=stale_ok))['matches']
        now_ms=int(time.time()*1000);lead=spec.get('preload_minutes',10)*60000
        live_ids={m['id']for m in matches if m['live']}
        selected=[m for m in matches if m['category']in spec['sports']]
        viewers={m['id']:m['viewers']for m in selected if m['viewers']is not None}
        playback={m['id']:self.catalog.rank(m['sources'],m['category'])[0]['url']for m in selected if m['sources']}
        ready_ids=live_ids|{m['id']for m in selected if m['id']in playback and now_ms-1800000<=m['date']<=now_ms+lead}
        plan=build_plan(matches,ready_ids,viewers,spec,displays,now_ms,until_ms)
        stable = {m['id'] for m in selected if m.get('stable_start') is True}
        for row in plan['live'] + plan['pending']:
            row['stable_start'] = row['id'] in stable
        for row in plan['pending']:
            row['source_ready'] = bool(playback.get(row['id']))
        for row in plan['live']:
            row['playback_url']=playback.get(row['id']);row['source_ready']=bool(playback.get(row['id']));row['prestart']=row['id']not in live_ids and row['start_ms']>now_ms;row['live']=row['id']in live_ids
        return plan
    async def session_action(self,body):
        action=body.get('action','plan')
        if action=='status':return {'success':True,**self.extra_status()['session']}
        if action=='stop':
            failed=[]
            async with self._lock:
                current=self.session['id'] if self.session else None
                self.session=None;self.manual_layout=None;self._layout_ids=();self._visible_ids=();self._slot_rows={};self._save()
                for sid,s in list(self.active_streams.items()):
                    if s.session_id and (not current or s.session_id==current):
                        self.suppressed.add(sid)
                        try:await self.command_for(sid,'close')
                        except Exception as e:
                            log.warning('Stream close unavailable: %s',type(e).__name__);failed.append(sid);continue
                        self.active_streams.pop(sid,None);self._releasing.discard(sid)
                self._save()
            return {'success':True,'message':'Session tracking stopped; other owned streams preserved','errors':['Could not close '+sid for sid in failed]}
        if action not in ('start','plan'):raise ValueError('action must be plan, start, status, or stop')
        # Browse previews may use a catalog up to 5 min old (refreshed behind them); starting a session waits for fresh sources.
        spec=validate_spec(body);plan=await self.discover(spec,stale_ok=CATALOG_STALE_OK if action=='plan'else 0)
        if action=='plan':return {'success':True,'plan':plan}
        async with self._lock:
            if self.session:raise ValueError('A session is already active; stop it before changing sports')
            self.session={'id':uuid.uuid4().hex,'spec':spec,'until_ms':plan['until_ms']};self.plan=plan;self.manual_layout=None;self.suppressed.clear();self._ownership_lost.clear();self._layout_ids=();self._visible_ids=();self._slot_rows={};self._save()
            await self._reconcile(plan,allow_replacements=True)
        return {'success':True,'message':'Session scheduled; inspect browser connections and playback status','plan':plan,'errors':self.errors}
    async def _retire_ended(self,plan):
        # Retire only a session-owned stream with explicit video end and prior progress.
        for sid,s in list(self.active_streams.items()):
            rows=[v for (i,_),v in self._frames.items()if i==sid and time.time()-v[0]<12 and v[1].get('width',0)>0]
            if not self._protected(sid) and self.session and s.session_id==self.session['id'] and sid not in {r['id']for r in plan['live']} and rows and all(v[1].get('ended') is True for v in rows):
                self._end_seen.setdefault(sid,time.time())
                if time.time()-self._end_seen[sid]<60:continue
                try:await self.command_for(sid,'close')
                except (ValueError,TimeoutError):continue
                self.active_streams.pop(sid,None);self._releasing.discard(sid);self.suppressed.add(sid)
            else:self._end_seen.pop(sid,None)
    async def _reconcile(self,plan,allow_replacements=False):
        if not self.session:return
        try:await self._check_memory()
        except ValueError as exc:self.errors=[str(exc)];return
        await self.refresh_displays()
        self._displays() # Block new opens/parking when live display evidence is unknown.
        if self.local_keepalive.get('enabled'):return # Explicit local selection owns ongoing care until disabled.
        if self.manual_layout:return await self._reconcile_manual(plan,allow_replacements)
        browser=self.session['spec']['browser'];self.errors=[]
        rows={r['id']:r for r in plan['live']}
        for sid,row in rows.items():
            prior=self._slot_rows.get(sid,{})
            if row['viewers']is None and prior.get('viewers')is not None:
                row['viewers']=prior['viewers'];row['viewer_stale']=True
        if any(r.get('viewer_stale')for r in rows.values()):plan['viewer_metric']+='; unavailable source counts retain last known values'
        self._slot_rows.update(rows)
        # A catalog gap must not hide a progressing game. Keep its last known rank.
        for sid,s in list(self.active_streams.items()):
            if sid not in rows and s.session_id==self.session['id'] and not s.parked:
                rows[sid]=self._slot_rows.get(sid,dict(id=sid,title=s.team,favorite=False,viewers=None,start_ms=int(s.started_at*1000),sources=[]))
        ranked=sorted(rows.values(),key=lambda r:(not r['favorite'],-(r['viewers']if r['viewers']is not None else -1),r['start_ms'],r['id']))
        eligible=[r for r in ranked if r['id'] not in self.suppressed and r['id'] not in self._ownership_lost and (r['id']in self.active_streams or r.get('sources'))]
        capacity=min(plan['capacity'],self.max_streams)
        if len(eligible)<=capacity:selected=eligible
        else:
            previous=set(self._visible_ids)
            selected=[r for r in eligible if r['id']in previous][:capacity]
            for candidate in eligible:
                if candidate in selected:continue
                if len(selected)<capacity:selected.append(candidate);continue
                worst=max(selected,key=lambda r:(not r['favorite'],-(r['viewers']if r['viewers']is not None else -1),r['start_ms'],r['id']))
                new,old=candidate['viewers'],worst['viewers']
                better=(candidate['favorite'] and not worst['favorite'])or(candidate['favorite']==worst['favorite']and new is not None and (old is None and new>=5 or old is not None and new>max(old*1.2,old+5)))
                if better:selected.remove(worst);selected.append(candidate)
            selected.sort(key=lambda r:(not r['favorite'],-(r['viewers']if r['viewers']is not None else -1),r['start_ms'],r['id']))

        selected=reserve_sports(selected,eligible,self.session['spec']['sports'],capacity)
        await self._retire_ended(plan)
        selected=[r for r in selected if r['id']not in self.suppressed]
        # No catalog-based close. Running games survive source/API outages.
        selected_ids={r['id']for r in selected}
        for sid,s in list(self.active_streams.items()):
            if s.session_id==self.session['id']:
                park=sid not in selected_ids
                if park!=s.parked:
                    try:await self.command_for(sid,'park',enabled=park);s.parked=park
                    except (ValueError,TimeoutError)as e:self.errors.append(str(e));return
        available=max(0,self.max_streams-len(self.active_streams));lookup_deadline=asyncio.get_running_loop().time()+10
        if self._ownership_lost:self.errors.append('Ownership lost; existing windows left alone. Restart the session to open replacements.')
        for row in selected:
            if row['id'] in self.active_streams:continue
            if available<=0:self.errors.append('All available stream slots are occupied');break
            sources=row['sources']
            if not sources:self.errors.append(row['title']+': source not yet available');continue
            try:
                url=await self._opening_url(row,lookup_deadline)
                if not self._openable(row['id']):continue # Closed or released during lookup.
                await self._open(row['id'],url,row['title'],browser,self.session['id'],allow_replacement=allow_replacements);available-=1
            except (ValueError,KeyError,TimeoutError) as e:self.errors.append(row['title']+': '+str(e))
        # Stable order between joins: viewers cannot cause continuous reshuffling.
        desired=[r['id']for r in selected if r['id'] in self.active_streams]
        prior=[sid for sid in self._layout_ids if sid in desired]
        if set(prior)==set(desired):desired=prior
        self._visible_ids=tuple(desired)
        plan['selected']=selected
        plan['overflow']=[r for r in plan['live']if r['id']not in {s['id']for s in selected}]
        display=self.session['spec']['display']
        if desired and tuple(desired)!=self._layout_ids:
            result=await self.arrange_streams(display,'grid',desired)
            if result['success']:self._layout_ids=tuple(desired)
            elif not result.get('pending'):self.errors.append(result['message'])
        self._save()
    async def set_session_layout(self,body):
        if not isinstance(body,dict)or body.get('mode')not in('manual','auto'):raise ValueError('mode must be manual or auto')
        async with self._lock:
            if body['mode']=='auto':
                self.manual_layout=None;self._layout_ids=();self._visible_ids=();self._manual_signature=();self._save()
                if self.session:
                    self.plan=await self.discover(self.session['spec'],self.session['until_ms']);await self._reconcile(self.plan)
                return {'success':True,'message':'Automatic priority layout selected','errors':self.errors}
            await self.refresh_displays()
            layout=validate_manual_layout(body,self._displays())
            if type(body.get('start',False))is not bool:raise ValueError('start must be boolean')
            spec=validate_spec(body) if body.get('start')or body.get('sports') else None
            group=body.get('group_id')
            if group is not None and(not isinstance(group,str)or len(group)!=32 or any(c not in '0123456789abcdef'for c in group)):raise ValueError('Invalid group ID')
            epoch=body.get('group_epoch',0)
            if group and(type(epoch)is not int or epoch<0 or epoch<=self._group_epochs.get(group,-1)):raise ValueError('Stale or invalid shared-session epoch')
            if not body.get('start'):
                self.saved_layout={**layout,'spec':spec};self._save()
                return {'success':True,'message':'Layout draft saved; no windows changed','layout':self.saved_layout}
            recoveries=body.get('recover_ids',[])
            reopen=body.get('reopen_ids',[])
            if not isinstance(reopen,list)or len(reopen)>14 or any(not isinstance(i,str)for i in reopen)or(reopen and not group):raise ValueError('Reopen requires explicit game IDs in a shared session')
            if not isinstance(recoveries,list)or len(recoveries)>14 or any(not isinstance(i,str)or i not in {a['game_id']for a in layout['assignments']}for i in recoveries)or(recoveries and not group):raise ValueError('Recovery requires explicit assigned game IDs in a shared session')
            if self.session and spec['browser']!=self.session['spec']['browser']:raise ValueError('Stop the active session before changing browsers')
            if recoveries or reopen:
                audit=await self.command(spec['browser'],'inventory')
                if audit is False or self._inventory_errors.get(spec['browser']):raise ValueError('Ownership inventory failed; replacement blocked')
            plan=await self.discover(spec)
            catalog_ids={r['id']for r in plan['live']+plan['pending']}
            if any(i not in catalog_ids for i in reopen):raise ValueError('Reopen game is outside the current catalog')
            known=catalog_ids|set(self.active_streams)
            if any(a['game_id']in self._releasing for a in layout['assignments']):raise ValueError('Previous source release still unconfirmed; wait for close or stop that owned stream')
            if any(a['game_id']not in known for a in layout['assignments']):raise ValueError('One or more games are outside the current live/later-start catalog; refresh the games list')
            releases=body.get('release_ids',[])
            if not isinstance(releases,list)or len(releases)>20 or any(not isinstance(i,str)for i in releases)or (releases and not group):raise ValueError('Invalid shared-session releases')
            if set(releases)&{a['game_id']for a in layout['assignments']}:raise ValueError('Cannot release an assigned game')
            protected=self.local_keepalive.get('stream_id')if self.local_keepalive.get('enabled')else None
            if protected and protected not in releases and protected not in {a['game_id']for a in layout['assignments']}:raise ValueError('Selected local keepalive stream must retain its assignment or receive an explicit release')
            if type(body.get('reset_suppression',False))is not bool or(body.get('reset_suppression')and not group):raise ValueError('Invalid suppression reset')
            await self._check_memory() # Before releases, parking, or committing a new layout.
            if body.get('reset_suppression')and group not in self._group_epochs:self.suppressed.difference_update(r['id']for r in plan['live']+plan['pending'])
            # Commit the new desired layout before a potentially delayed close, so
            # the old local loop cannot reopen departing games after an API timeout.
            if group:self._group_epochs[group]=epoch
            self.saved_layout={**layout,'spec':spec};self.manual_layout=layout;self._manual_signature=()
            self.session={'id':self.session['id']if self.session else uuid.uuid4().hex,'spec':spec,'until_ms':plan['until_ms'],'group_id':group,'group_epoch':epoch}
            for a in layout['assignments']:
                if a['game_id']in self.active_streams:self.active_streams[a['game_id']].session_id=self.session['id']
            self.suppressed.difference_update(reopen)
            self._ownership_lost.difference_update(recoveries)
            if protected in releases:self.local_keepalive={'enabled':False,'profile':self.local_keepalive.get('profile','standard')};self._local_care={}
            self.plan=plan;self._releasing.update(sid for sid in releases if sid in self.active_streams);self._save()
            for sid in releases:
                if sid not in self.active_streams:continue
                result=await self.command_for(sid,'close')
                if result is not True:raise ValueError('Companion did not confirm source window close')
                self.active_streams.pop(sid,None);self._releasing.discard(sid);self._save()
            try:await self._reconcile_manual(plan,replacement_ids=set(recoveries))
            except Exception as e:
                log.exception('Manual layout partially applied; desired layout retained for retry')
                self.errors.append('Layout partially applied; retained for next poll retry: '+type(e).__name__)
            return {'success':True,'message':'Manual layout scheduled; future games keep their assigned slots','plan':plan,'errors':self.errors,'placement_pending':bool(self.layout_status.get('pending')),'layout':layout}

    async def _reconcile_manual(self,plan,allow_replacements=False,replacement_ids=None):
        try:await self._check_memory()
        except ValueError as exc:self.errors=[str(exc)];return
        await self.refresh_displays()
        self._displays()
        validate_manual_layout(self.manual_layout,self._displays()) # Validate before any browser mutations.
        self.errors=[];await self._retire_ended(plan);assignments=self.manual_layout['assignments'];wanted={a['game_id']for a in assignments}
        live={r['id']:r for r in plan['live']};visible={sid for sid in wanted if sid in live or sid in self.active_streams}
        visible-=self.suppressed|self._ownership_lost|self._releasing
        for sid,s in list(self.active_streams.items()):
            if s.session_id:
                park=sid not in visible
                if park!=s.parked:
                    try:await self.command_for(sid,'park',enabled=park);s.parked=park
                    except (ValueError,TimeoutError)as e:self.errors.append('Could not park an unassigned game; placement deferred to avoid overlap: '+str(e));self._save();return
        browser=self.session['spec']['browser'];lookup_deadline=asyncio.get_running_loop().time()+10
        for sid in visible:
            if sid in self.active_streams:continue
            row=live[sid]
            if len(self.active_streams)>=self.max_streams:self.errors.append('Open-window budget reached');continue
            sources=row.get('sources')or[]
            if not sources:self.errors.append(row['title']+': waiting for a source');continue
            try:
                url=await self._opening_url(row,lookup_deadline)
                if not self._openable(sid):continue # Closed or released during lookup.
                await self._open(sid,url,row['title'],browser,self.session['id'],allow_replacement=allow_replacements or sid in (replacement_ids or set()))
            except (ValueError,TimeoutError,KeyError)as e:self.errors.append(row['title']+': '+str(e))
        placements=manual_placements(self.manual_layout,self._displays(),visible&set(self.active_streams))
        signature=tuple((p['stream_id'],p['x'],p['y'],p['width'],p['height'])for p in placements)
        if placements and signature!=self._manual_signature:
            result=await self._place(placements)
            if result['success']:self._manual_signature=signature
            elif not result.get('pending'):self.errors.append(result['message'])
        for row in plan['pending']:row['scheduled_in_session']=row['id']in wanted
        plan.update(mode='manual',selected=[r for r in plan['live']if r['id']in wanted],overflow=[r for r in plan['live']if r['id']not in wanted],placements=placements)
        self._visible_ids=tuple(p['stream_id']for p in placements);self._save()

    def _count_buffering(self,sid,state):
        # One episode is one transition into a stall. BUFFERING always counts; LOADING counts only after the
        # stream has played since its last episode, so short stalls count without counting startup loading.
        # STALL is PLAYING with no progress for STALL_EPISODE_SECONDS: short freezes the viewer sees, which the
        # companion keeps calling PLAYING until 15s. Long stalls keep the original rule (switch on the second);
        # short ones switch once SHORT_STALL_SWITCH_EPISODES land inside SHORT_STALL_WINDOW_S.
        watch=self._buffer_watch.setdefault(sid,dict(episodes=0,switches=0,buffering=False,playing=False))
        if state=='PLAYING':watch['playing']=True
        long_stall=state=='BUFFERING'or state=='LOADING'and(watch.get('playing',False)or watch['buffering'])
        buffering=long_stall or state=='STALL'and(watch.get('playing',False)or watch['buffering'])
        now=time.time()
        if buffering and not watch['buffering']:
            watch['episodes']+=1;watch['playing']=False;watch['episode_long']=False
            watch['recent']=[t for t in watch.get('recent',[])if now-t<SHORT_STALL_WINDOW_S][-SHORT_STALL_SWITCH_EPISODES:]+[now]
            watch['onset']=now
            self._buffer_log(sid,'buffering',watch)
        if buffering and long_stall and not watch.get('episode_long'):
            watch['episode_long']=True;watch['long']=watch.get('long',0)+1
        if buffering:
            record=self._recovery.setdefault(sid,dict(attempts=0,tried=[],created_at=now,message='Waiting for video'))
            recent=[t for t in watch.get('recent',[])if now-t<SHORT_STALL_WINDOW_S]
            if record.get('buffer_switches',0)>=BUFFER_SWITCH_BUDGET:
                record['message']='Buffer switches exhausted; ordinary failure recovery remains available'
            elif not record.get('buffer_switch')and(watch.get('long',0)>BUFFER_SWITCH_EPISODES or len(recent)>=SHORT_STALL_SWITCH_EPISODES):
                record.update(buffer_switch=True,message=f"{watch['episodes']} buffering episodes; switching provider")
        watch['buffering']=buffering

    def _buffer_log(self,sid,event,watch):
        # Provider names and counts only; stream URLs stay out of the watch log.
        stream=self.active_streams.get(sid)
        source=self.catalog.source_context(stream.url)if stream and stream.url else None
        # Remember the last provider seen, so a catalog refresh that drops this URL cannot erase it.
        if source:watch['provider']=source[0]
        row=dict(at=round(time.time()),stream_id=sid,event=event,episodes=watch['episodes'],switches=watch['switches'],provider=watch.get('provider'))
        try:
            with self.state_path.with_name('buffer-watch.jsonl').open('a')as f:f.write(json.dumps(row)+'\n')
        except OSError:pass

    def _recoverable_failure(self,sid,now):
        stream=self.active_streams.get(sid)
        if not self.session or not stream or stream.session_id!=self.session['id'] or stream.parked:return False
        if sid in self.suppressed or sid in self._ownership_lost or sid in self._releasing or sid not in self._visible_ids:return False
        if not self._browser_ready.get(stream.browser):return False
        if any(key[0]==sid and now-v[0]<STALE_PLAYING_GUARD and v[1].get('state')in ('PLAYING','PAUSED')for key,v in self._frames.items()):return False
        # Only fresh rows decide; a frame that went quiet without playing must not block recovery of the others.
        rows=[v for (i,_),v in self._frames.items()if i==sid and now-v[0]<12]
        if any(v[1].get('page_error')is True for v in rows):return True
        if not rows:
            last=self._last_seen.get(sid,stream.started_at)
            return now-last>=SILENCE_FAILURE_SECONDS and stream.health_monitor.stats.get('state')in SILENT_FAILURE_STATES
        if all(v[1].get('state')=='NO_VIDEO'for v in rows):return True
        buffering=[(key,v)for key,v in self._frames.items()if key[0]==sid and now-v[0]<12 and v[1].get('state')=='BUFFERING']
        return bool(buffering)and all(v[1].get('state')in ('NO_VIDEO','BUFFERING')for v in rows)and all(key in self._progress and 15<=now-self._progress[key]<=300 and v[1].get('paused')is not True and not v[1].get('ended')for key,v in buffering)

    def _failure_wait(self,sid,now):
        """How long a failure must persist before acting: dead pages at once, no-video shortly, buffering keeps its 90s meaning."""
        if self._dead_source(sid,now):return DEAD_SOURCE_WAIT
        rows=[v for (i,_),v in self._frames.items()if i==sid and now-v[0]<12]
        if rows and all(v[1].get('state')=='NO_VIDEO'for v in rows):return RECOVERY_WAIT
        return 90

    def _dead_source(self,sid,now):
        return any(key[0]==sid and now-v[0]<12 and v[1].get('page_error')is True for key,v in self._frames.items())

    async def _opening_url(self,row,deadline):
        # Saved recovery URL, then the discovery choice, then the next ranked catalog source.
        url=self._recovery.get(row['id'],{}).get('url')or row.get('playback_url')
        if url:return url
        try:url=await self._recovery_sources(row,None,[])
        except Exception:log.warning('Ranked source lookup failed for %s; using first source',row['id']);url=None
        first=next((s['url']for s in row.get('sources')or[]if isinstance(s,dict)and s.get('url')),None)
        if not(url or first):raise ValueError('no catalog source available')
        return url or first
    def _openable(self,sid):
        return sid not in self.active_streams and sid not in self.suppressed|self._ownership_lost|self._releasing
    async def _recovery_sources(self,row,current,tried,exclude_provider=None):
        # A URL Ben supplied is never replaced automatically; catalog URLs fall through every provider.
        saved=self._recovery.get(row['id'],{})
        if saved.get('user_source')is True and not saved.get('catalog'):return None
        sources=row.get('sources')or[]
        if self.catalog.last:
            fresh=next((m for m in self.catalog.last['matches']if m['id']==row['id']),None)
            if fresh:sources=fresh['sources']
        sources=self.catalog.rank([s for s in sources if isinstance(s,dict)and s.get('url')and s.get('provider')],row.get('category')or row.get('sport',''))
        # A buffering switch wants a different feed, not the same feed through another provider's embed
        # (ppv and 90minutes both embed e.g. "pl/2026-11-29/bha-new"); those are tried only as a last resort.
        feed=upstream_key(current)if exclude_provider is not None else None
        for same_feed_ok in ((False,True)if feed else (True,)):
            for s in sources:
                if not(isinstance(s,dict)and s.get('url')and s['url']!=current and s['url']not in tried and(exclude_provider is None or s.get('provider')!=exclude_provider)):continue
                if not same_feed_ok and upstream_key(s['url'])==feed:continue
                if await self._source_alive(s['url']):return s['url']
                self.catalog.note_failure(s['url']);tried.append(s['url'])  # dead link: skip it without spending a recovery attempt
        return None

    async def _source_alive(self,url):
        """Cheap pre-flight: only a definite 404/410/5xx or an unreachable host counts as dead (403 is usually bot-blocking)."""
        if not self._client:return True
        try:
            async with self._client.get(url,timeout=aiohttp.ClientTimeout(total=5),headers={'User-Agent':'Mozilla/5.0'},allow_redirects=True)as res:
                return not(res.status in(404,410)or res.status>=500)
        except(aiohttp.ClientConnectorError,aiohttp.ServerDisconnectedError):return False
        except Exception:return True

    async def _periodic_refresh(self,live):
        # Providers restart on their own, so a source that failed earlier may work now: forget the tried
        # sources of streams still in recovery, and reload tabs that still show no video.
        for sid,record in list(self._recovery.items()):
            if sid not in self.active_streams or sid not in live or record.get('pending_release') or record.get('attempts',0)>=SOURCE_RECOVERY_BUDGET:continue
            record['tried']=[record['url']]if record.get('url')else[]
        for sid in list(self.active_streams):
            if sid in live and self.active_streams[sid].health_monitor.stats.get('state')=='NO_VIDEO' and self._recoverable_failure(sid,time.time()):
                try:await self.force_reload(sid)
                except Exception as e:log.warning('Periodic reload failed for %s: %s',sid,type(e).__name__)
        self._save()

    async def _recover_monitored_streams(self,plan):
        # Launch care owns unverified sources; normal care receives only promoted streams.
        try:await self._check_memory()
        except ValueError as exc:self.errors=[str(exc)];return
        if time.time()-self._last_refresh_pass>=REFRESH_INTERVAL_S:
            self._last_refresh_pass=time.time()
            await self._periodic_refresh({r['id']:r for r in plan['live']})
        for phase in ('launch','normal'):await self._recover_no_video(plan,phase=phase)

    def _cancel_buffer_switch(self,sid,record,now):
        watch=self._buffer_watch.get(sid,{})
        stream=self.active_streams[sid]
        primary=self._primary_video(sid)
        paused=primary and (primary[1][1].get('paused') or primary[1][1].get('state')=='PAUSED')
        restored=now-watch.get('onset',now)>=30 and primary and self._progress.get(primary[0],0)>now-6
        if (record.get('buffer_switches',0)>=BUFFER_SWITCH_BUDGET or
                record.get('user_source') and not record.get('catalog') or paused or restored or
                stream.parked or sid in self.suppressed|self._ownership_lost|self._releasing or
                self._mixed_stalls(now)):
            record.pop('buffer_switch',None)
            record['message']='Buffer switch cancelled; waiting for fresh playback evidence'
            watch.update(recent=[],long=0)
            record.pop('since',None)
            return True
        return False

    async def _recover_no_video(self,plan,phase=None):
        # Called under the same lock as layout/stop. One action per tick,
        # bounded source search across restarts; startup gets the autoplay grace.
        try:await self._check_memory()
        except ValueError as exc:self.errors=[str(exc)];return
        def eligible(sid):
            stream=self.active_streams.get(sid)
            return phase is None or bool(stream and stream.health_monitor.stats['launch']['phase']==phase)
        live={r['id']:r for r in plan['live']if eligible(r['id'])}
        if phase is None and time.time()-self._last_refresh_pass>=REFRESH_INTERVAL_S:
            self._last_refresh_pass=time.time()
            await self._periodic_refresh(live)
        if self.local_keepalive.get('enabled'):return
        for sid,record in list(self._recovery.items()):
            if not eligible(sid):continue
            if record.get('pending_release')and sid in self._releasing and sid in self.active_streams:
                stream=self.active_streams[sid]
                if not self._browser_ready.get(stream.browser):continue
                try:
                    audit=await self.command(stream.browser,'inventory')
                    if not isinstance(audit,dict)or self._inventory_errors.get(stream.browser):continue
                    # Ordered audit runs after any timed-out close. An owned tab
                    # means close failed; absence proves release. Neither opens a copy.
                    self._releasing.discard(sid);record['pending_release']=False;record.pop('since',None)
                    if sid not in audit:
                        self.active_streams.pop(sid,None)
                        self._manual_signature=();self._layout_ids=()
                        await self._reconcile(plan)
                        record['message']='Previous close audited; saved source restored';self._save();return
                    record['message']='Previous close audited; waiting for fresh video evidence';self._save()
                except Exception:continue
        for sid in list(self.active_streams):
            if not eligible(sid):continue
            now=time.time();record=self._recovery.get(sid)
            buffer_switch=bool(record and record.get('buffer_switch'))
            if buffer_switch and self._cancel_buffer_switch(sid,record,now):continue
            # A launching source that never played is replaced at once: no reload, no steady-state wait, no budget.
            launch_fail=None if buffer_switch else self._launch_failure(sid,now)
            if launch_fail and now<(record or{}).get('next_launch_at',0):continue
            if(not buffer_switch and not launch_fail and not self._recoverable_failure(sid,now))or sid not in live:
                if record and record.get('message') and self.active_streams.get(sid) and self.active_streams[sid].health_monitor.stats.get('state')=='NO_VIDEO':
                    log.info('Recovery skipped for %s: live=%s recoverable=%s',sid,sid in live,self._recoverable_failure(sid,now))
                if record:
                    record.pop('since',None)
                    if self.active_streams[sid].health_monitor.stats.get('state')=='PLAYING':record['message']='Playback restored; remaining budget retained'
                continue
            if record is None:record=self._recovery[sid]={'attempts':0,'tried':[],'created_at':now,'message':'Waiting for video'}
            record.setdefault('since',now)
            if not buffer_switch and not launch_fail and record['attempts']>=SOURCE_RECOVERY_BUDGET:
                # Recovery is spent: release the slot so the allocator can fill it with another game.
                # Never close a tab the user is watching: keep it open and stop auto-recovering it.
                record.update(message='Automatic recovery exhausted; stream left open, choose a source manually',last_action=time.time());self._save();continue
            if not launch_fail and((not buffer_switch and now-record['since']<self._failure_wait(sid,now))or now-record.get('last_action',0)<60):continue
            stream=self.active_streams[sid];stage='audit'
            try:
                # Audit proves the exact owned tab still exists. Exceptions or
                # inventory errors block any destructive command.
                audit=await self.command(stream.browser,'inventory')
                if not isinstance(audit,dict)or sid not in audit or self._inventory_errors.get(stream.browser):raise ValueError('Ownership audit failed')
                if launch_fail:launch_fail=self._launch_failure(sid,time.time())
                if not buffer_switch and not launch_fail and not self._recoverable_failure(sid,time.time()):continue
                # A dead-source page will not recover on reload; go straight to an alternate.
                # A page reloaded in the last 10 minutes also goes to an alternate instead of waiting out the reload budget.
                if not buffer_switch and not launch_fail and record['attempts']==0 and not self._dead_source(sid,time.time())and time.time()-self._reload_times.get(sid,0)>=600:
                    record.update(attempts=1,last_action=time.time(),since=time.time(),message='One automatic refresh requested')
                    self._save();await self.force_reload(sid)
                else:
                    current_provider=((self.catalog.source_context(stream.url)or(None,))[0]or record.get('provider')or self._buffer_watch.get(sid,{}).get('provider'))if buffer_switch else None
                    url=await asyncio.wait_for(self._recovery_sources(live[sid],stream.url,record['tried'],current_provider),20)
                    if launch_fail:launch_fail=self._launch_failure(sid,time.time())
                    if not buffer_switch and not launch_fail and not self._recoverable_failure(sid,time.time()):continue
                    if buffer_switch and (self.active_streams.get(sid)is not stream or self._cancel_buffer_switch(sid,record,time.time())):continue
                    if not url and launch_fail and not(record.get('user_source')is True and not record.get('catalog')):
                        # Every listed source was tried without video (often before kickoff): pause, then walk the list again.
                        cycle=now-record.get('launch_cycle_at',0)>=LAUNCH_CYCLE_WAIT_S and len(record['tried'])>1
                        if cycle:record.update(tried=[stream.url],launch_cycle_at=now)
                        record.update(next_launch_at=time.time()+(LAUNCH_RETRY_S if cycle else LAUNCH_CYCLE_WAIT_S),message='No source has shown video yet; '+('retrying the source list'if cycle else 'retrying shortly'))
                        log.info('Launch: no untried source for %s (%s); cycle=%s',sid,launch_fail,cycle);self._save();continue
                    if not url:
                        if launch_fail:record['next_launch_at']=time.time()+LAUNCH_CYCLE_WAIT_S
                        if record.get('user_source')is True and not record.get('catalog'):
                            log.info('Recovery held for %s: supplied URL is never replaced automatically',sid)
                            record.update(last_action=time.time(),message='Supplied URL kept; automatic switching is off for it. Pick a listed source to re-enable');self._save();continue
                        log.info('No alternate source for %s (buffer_switch=%s tried=%d)',sid,buffer_switch,len(record['tried']))
                        # No alternate after a reload: release the slot so the allocator can fill it with another game.
                        if record['attempts']>=1 or buffer_switch:
                            if buffer_switch:
                                # Disarm: only fresh stalls re-arm a switch, so a recovered stream is not swapped later on old evidence.
                                record.pop('buffer_switch',None);watch=self._buffer_watch.get(sid)
                                if watch:watch.update(recent=[],long=0)
                            record.update(last_action=time.time(),message='No alternate source; stream left open');self._save();continue
                        record.update(last_action=time.time(),message='No alternate source available; waiting');continue
                    # Close and drain inventory before reopening the same canonical
                    # match ID, using the already signed companion's finite commands.
                    chosen_provider=(self.catalog.source_context(url)or(None,))[0]
                    if launch_fail:log.info('Launch: replacing %s source after %s',sid,launch_fail)
                    record.update(attempts=record['attempts']+(0 if buffer_switch or launch_fail else 1),buffer_switches=record.get('buffer_switches',0)+(1 if buffer_switch else 0),launch_switches=record.get('launch_switches',0)+(1 if launch_fail else 0),next_launch_at=time.time()+LAUNCH_RETRY_S,last_action=time.time(),since=time.time(),pending_release=True,url=url,provider=chosen_provider or record.get('provider'),message='Switching provider after buffering' if buffer_switch else ('No video ('+launch_fail+'); trying next source' if launch_fail else 'Trying alternate source'))
                    record['tried']=list(dict.fromkeys([*record['tried'],stream.url,url]))
                    self.catalog.note_failure(stream.url)
                    self._releasing.add(sid);self._save()
                    stage='close';closed=await self.command_for(sid,'close');stage='drain'
                    if closed is not True:raise ValueError('Source close unconfirmed')
                    audit=await self.command(stream.browser,'inventory')
                    if not isinstance(audit,dict)or self._inventory_errors.get(stream.browser)or sid in audit:raise ValueError('Source release unconfirmed')
                    self.active_streams.pop(sid,None);self._releasing.discard(sid);record.update(pending_release=False,url=url,last_action=time.time(),since=time.time());self._save()
                    if sid in self.suppressed or sid in self._ownership_lost:continue
                    for key in list(self._frames):
                        if key[0]==sid:del self._frames[key];self._progress.pop(key,None);self._frame_progress.pop(key,None)
                    await self._open(sid,url,stream.team,stream.browser,stream.session_id)
                    if buffer_switch:
                        # The new provider starts with a clean episode count; the switch is recorded in the watch log.
                        record.pop('buffer_switch',None);watch=self._buffer_watch[sid]=dict(episodes=0,switches=self._buffer_watch.get(sid,{}).get('switches',0)+1,buffering=False,provider=record.get('provider'))
                        self._buffer_log(sid,'switched',watch)
                    else:
                        # A failure switch also starts the new source without the old source's stall history.
                        record.pop('buffer_switch',None);self._buffer_watch[sid]=dict(episodes=0,switches=self._buffer_watch.get(sid,{}).get('switches',0),buffering=False,playing=False)
                    self._manual_signature=();self._layout_ids=()
                    await self._reconcile(plan)
                self._save();return
            except Exception as e:
                if stage=='close'and isinstance(e,ValueError):self._ownership_lost.add(sid) # Native ownership refusal must not reopen a user-closed tab.
                record['message']='Recovery blocked: '+str(e);record['last_action']=time.time();self._save();return
        self._save()

    def _care_video(self,sid):
        primary=self._primary_video(sid)
        if primary:return primary
        rows=[(key,row)for key,row in self._frames.items()if key[0]==sid]
        if rows and all(v[1].get('state')=='NO_VIDEO'for _,v in rows):return max(rows,key=lambda item:item[1][0])
        return None
    def _care_failure(self,sid,now):
        primary=self._care_video(sid)
        stream=self.active_streams.get(sid)
        if not stream or stream.parked or not self._browser_ready.get(stream.browser)or not primary:return False
        rows=[v for (i,_),v in self._frames.items()if i==sid]
        if not rows or not all(0<=now-v[0]<12 and v[1].get('state')in ('NO_VIDEO','BUFFERING')and v[1].get('paused')is not True and not v[1].get('ended')for v in rows):return False
        key,(_,health)=primary;progress=self._progress.get(key)
        return health.get('state')!='BUFFERING'or progress is not None and now-progress>=15
    async def _local_keepalive_tick(self):
        """Care for one exact owned tab, without catalog/server discovery or source changes.

        Fresh progressing primary media resets the burst budget only after five
        continuous minutes. Failures back off through a fifteen minute ceiling;
        exhausted bursts get one probe/reload per thirty minutes until playback
        restores. Offline probes never consume reload attempts or change sources.
        """
        if not self.local_keepalive.get('enabled'):return
        sid=self.local_keepalive.get('stream_id');stream=self.active_streams.get(sid);care=self._local_care;now=time.time()
        try:await self._check_memory()
        except ValueError as exc:care.update(state='memory-pressure',message=str(exc));return
        if not stream or sid in self.suppressed|self._ownership_lost|self._releasing:
            care.update(state='inactive',message='Selected stream closed or ownership unavailable; no reopen permitted');return
        if not self._browser_ready.get(stream.browser):
            care.pop('healthy_since',None);care.pop('failure_since',None);care.update(state='disconnected',message='Waiting for the local browser companion');return
        primary=self._care_video(sid)
        if not primary or now-primary[1][0]>=12:
            care.pop('healthy_since',None);care.pop('failure_since',None);care.update(state='waiting',message='Waiting for fresh primary video evidence');return
        key,(seen,health)=primary
        progress=self._progress.get(key)
        if health.get('state')=='PLAYING'and progress is not None and now-progress<12:
            care.pop('failure_since',None)
            if now-care.get('last_healthy',now)>12:care.pop('healthy_since',None)
            care.setdefault('healthy_since',now);care['last_healthy']=now
            if now-care['healthy_since']>=300:
                care.update(attempts=0,next_retry=0);self._recovery.pop(sid,None)
            care.update(state='healthy',message='Selected stream is progressing; local keepalive active');self._save();return
        care.pop('healthy_since',None)
        if not self._care_failure(sid,now):
            care.pop('failure_since',None);care.update(state='waiting',message='Playback paused, loading, or not proven failed; no automatic action');return
        care.setdefault('failure_since',now)
        threshold=120 if self.local_keepalive.get('profile')=='travel'else 90
        if now-care['failure_since']<threshold or now<care.get('next_retry',0):
            care.update(state='cooldown',message='Sustained failure observation or recovery cooldown');return
        if now-self._reload_times.get(sid,0)<600:return
        care.update(state='checking',message='Checking network before recovery')
        try:
            if not self._client:raise ValueError('Local network client unavailable')
            async with self._client.get(stream.url,timeout=aiohttp.ClientTimeout(total=8))as response:
                if not 200<=response.status<400:raise ValueError('Selected stream site unavailable')
        except (aiohttp.ClientError,asyncio.TimeoutError,ValueError):
            delay=min(900,max(60,care.get('network_delay',30)*2));care.update(network_delay=delay,next_retry=now+delay,state='network-unavailable',message='Network or stream site unavailable; tab and exact source preserved');self._save();return
        # A user close or pause during the network request still wins.
        if self.active_streams.get(sid)is not stream or sid in self.suppressed|self._ownership_lost|self._releasing:return
        if not self._care_failure(sid,time.time()):return
        try:
            audit=await self.command(stream.browser,'inventory')
            if not isinstance(audit,dict)or sid not in audit or self._inventory_errors.get(stream.browser):raise ValueError('Exact ownership audit unavailable')
            if self.active_streams.get(sid)is not stream or sid in self.suppressed|self._ownership_lost|self._releasing:return
            if not self._care_failure(sid,time.time()):return
            attempts=min(3,care.get('attempts',0)+1);delay=1800 if attempts>=3 else (600 if attempts==1 else 900)
            care.update(attempts=attempts,last_action=time.time(),next_retry=time.time()+delay,state='recovering',message='Refreshing the selected source; audio and user pause remain authoritative',network_delay=30)
            self._save();await self.force_reload(sid)
        except (ValueError,TimeoutError):
            care.update(next_retry=time.time()+120,state='blocked',message='Exact owned tab could not be confirmed; no replacement opened');self._save()

    def _mixed_stalls(self,now):
        providers={w.get('provider') for sid,w in self._buffer_watch.items()
                   if sid in self.active_streams and w.get('provider') and 0<=now-w.get('onset',-100)<20}
        return len(providers)>1

    async def _reliability_tick(self):
        """Passive primary-video accounting, isolated from playback control.

        Negative evidence needs fresh independent network checks; unavailable
        checks, local resource pressure and mixed-provider stalls are
        inconclusive. No startup/pause failures are attributed to a provider.
        """
        if os.environ.get('STREAMKEEPER_RELIABILITY_DISABLED')=='1':
            self.catalog.reliability.observed.clear();return
        now=time.time();samples=[]
        self.catalog.reliability.forget(self.active_streams)
        for sid,stream in self.active_streams.items():
            context=self.catalog.source_context(stream.url)
            primary=self._primary_video(sid)
            eligible=(context and primary and not stream.parked and sid not in self.suppressed|self._ownership_lost|self._releasing
                      and self._browser_ready.get(stream.browser))
            if not eligible:
                self.catalog.reliability.observed.pop(sid,None);continue
            key,(at,health)=primary
            samples.append((sid,stream,context,key,at,health))
        buffering=[s for s in samples if s[-1].get('state')=='BUFFERING']
        # Short freezes may already be over by this ten-second tick. Require
        # two distinct games AND independent primary progress after both froze.
        recent=[(sid,context,self._buffer_watch[sid]['onset']) for sid,stream,context,key,at,h in samples
                if context[1] in ('football','american-football') and
                0<=now-self._buffer_watch.get(sid,{}).get('onset',-100)<15 and
                self._buffer_watch[sid].get('provider')==context[0]]
        cohort=None
        if len(recent)>=2 and len({c for _,c,_ in recent})==1 and not self._mixed_stalls(now):
            candidate=recent[0][1]
            onset=max(t for _,_,t in recent)
            if (all(s[2]==candidate for s in buffering) and
                    any(c[0]!=candidate[0] and h.get('state')=='PLAYING' and self._progress.get(key,0)>onset
                        for _,_,c,key,_,h in samples)):
                cohort=candidate
        network_ok=False
        if (buffering or cohort) and self._client and self.resources.snapshot.get('state')=='ok':
            if now-getattr(self,'_reliability_network_at',0)>=30:
                async def reachable(url):
                    try:
                        async with self._client.get(url,timeout=aiohttp.ClientTimeout(total=4),allow_redirects=False)as response:
                            return response.status==200
                    except (aiohttp.ClientError,asyncio.TimeoutError):return False
                results=await asyncio.gather(*(reachable(url)for url in
                    ('https://example.com/','https://www.mozilla.org/robots.txt')))
                self._reliability_network_ok=all(results);self._reliability_network_at=time.time()
            network_ok=getattr(self,'_reliability_network_ok',False)
        if network_ok and cohort and not self._mixed_stalls(time.time()):
            self.catalog.stall_until[cohort]=now+600
        network_ok=network_ok and not self._mixed_stalls(time.time()) and (len(buffering)==1 or cohort is not None)
        for sid,stream,context,key,at,health in samples:
            primary=self._primary_video(sid)
            if (not primary or self.active_streams.get(sid)is not stream or stream.parked or
                    sid in self.suppressed|self._ownership_lost|self._releasing or self.catalog.source_context(stream.url)!=context):
                self.catalog.reliability.observed.pop(sid,None);continue
            key,(at,health)=primary
            self.catalog.reliability.observe(sid,stream.url,*context,key,health,at,network_ok=network_ok and (not cohort or context==cohort))
        self.catalog.reliability.save()

    async def _reliability_loop(self):
        # A separate, monotonic cadence keeps catalog I/O outside the evidence
        # sampling interval. Skip missed intervals rather than replaying samples.
        loop=asyncio.get_running_loop();deadline=loop.time()+10
        while True:
            await asyncio.sleep(max(0,deadline-loop.time()))
            try:await self._reliability_tick()
            except Exception:log.exception('Playback evidence unavailable; streams preserved')
            deadline=max(deadline+10,loop.time()+.1)

    async def _loop(self):
        while True:
            await asyncio.sleep(10)
            await self.refresh_resources()
            if not self.session and self._client and time.time()-getattr(self,'_last_health_poll',0)>=300:
                # Keep gathering provider consistency evidence between sessions, outside the control lock.
                self._last_health_poll=time.time()
                try:await self._catalog()
                except Exception as e:log.warning('Provider health poll failed: %s',e)
            async with self._lock:
                # Drop evidence only for departed streams; active stale frames still block recovery.
                for key in [k for k in self._frames if k[0]not in self.active_streams]:del self._frames[key]
                for key in [k for k in self._progress if k[0]not in self.active_streams]:del self._progress[key]
                for key in [k for k in self._frame_progress if k[0]not in self.active_streams]:del self._frame_progress[key]
                for sid,s in self.active_streams.items():
                    rows=[v for (i,_),v in self._frames.items() if i==sid]
                    if rows and time.time()-max(v[0] for v in rows)>15:s.health_monitor.stats['state']='STALE'
                try:await self._local_keepalive_tick()
                except Exception:
                    log.exception('Local keepalive deferred; selected tab preserved')
                if not self.session or self.local_keepalive.get('enabled'):continue
                if time.time()-getattr(self,'_last_catalog_poll',0)<60:
                    # Between catalog polls still watch for failures every loop so a dead source is replaced in seconds, not minutes.
                    if self.plan:
                        try:await self._recover_monitored_streams(self.plan)
                        except Exception:log.exception('Fast recovery pass failed; preserving playing windows')
                    continue
                self._last_catalog_poll=time.time()
                if time.time()*1000>self.session['until_ms']:
                    self.session=None;self._save();continue # leave playing games alone
                try:
                    plan=await self.discover(self.session['spec'],self.session['until_ms'])
                    self.plan=plan;await self._reconcile(plan);await self._recover_monitored_streams(plan)
                except Exception as e:
                    log.exception('Session poll failed; preserving playing windows')
                    self.errors=['Catalog unavailable; existing streams preserved: '+type(e).__name__]
                self.errors=[e for e in self.errors if not e.startswith('TV focus repair deferred:')]
                try:await self._maintain_tv_focus()
                except Exception as e:
                    log.exception('TV focus repair deferred; preserving games')
                    self.errors.append('TV focus repair deferred: '+str(e))
