"""Off-hours isolated stream sandbox for resiliency benchmarking & FMHY candidate proving.

Runs in a disposable temporary Firefox/Playwright profile (never touching Ben's live
browser, cookies, TV display, or Ben-GPC session). Checks all StreamKeeper devices
before startup and before every probe; if any real stream or shared session is active,
it exits cleanly without launching a browser.

Outputs:
  - sandbox-history.jsonl  (append-only per-probe history)
  - sandbox-report.json    (latest summary + rolling provider/candidate pass rates)
  - playback-reliability.json (bounded verified playback observations for active providers)
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from collections import defaultdict
from pathlib import Path
from urllib.parse import parse_qs, urljoin, urlsplit

import aiohttp

from catalog_providers import Catalog, PROVIDERS, default_ssl_context
from playback_reliability import PlaybackReliability

HERE = Path(__file__).resolve().parent
MITHRANDIR_STATUS_URL = os.environ.get("MITHRANDIR_STREAM_STATUS_URL", "http://127.0.0.1:47380/api/sports/stream-keeper")
LOCAL_HEALTH_URL = os.environ.get("STREAMKEEPER_LOCAL_HEALTH_URL", "http://127.0.0.1:8890/health")
UA = "Mozilla/5.0 (X11; Linux x86_64; rv:131.0) Gecko/20100101 Firefox/131.0"

AD_BLOCK_HOSTS = (
    "doubleclick.net", "googlesyndication.com", "googletagmanager.com", "googleadservices.com",
    "adservice.google.com", "pubmatic.com", "adnxs.com", "criteo.com", "taboola.com",
    "outbrain.com", "rubiconproject.com", "openx.net", "mgid.com", "adsterra.com",
    "popads.net", "propellerads.com", "exoclick.com", "budgetezy.org", "wildfreedome.com",
    "chatango.com", "dtscout.com", "adsco.re", "amazon-adsystem.com", "acscdn.com",
    "histats.com", "yandex.ru", "mc.yandex.ru",
)
EVENT_LINK_RE = re.compile(r'href=["\']([^"\']*(?:/events?/|/match/|/watch/|/game/)[^"\']+)["\']', re.I)
EMBED_URL_RE = re.compile(r'https?://[^\s"\'<>]+(?:embed|player|stream|totview|hls)[^\s"\'<>]*', re.I)
PROMOTE_MIN_RUNS = 3
PROMOTE_MIN_PASS_RATE = 80.0
PROMOTE_MAX_STARTUP_S = 20.0


def is_blocked_ad_url(url: str) -> bool:
    host = (urlsplit(url).hostname or "").lower()
    if not host:
        return False
    return any(host == h or host.endswith("." + h) for h in AD_BLOCK_HOSTS)


def unwrap_embed_url(url: str) -> str:
    """If an aggregator wraps a direct https embed in ?src=https://..., prefer the inner embed."""
    parsed = urlsplit(url)
    qs = parse_qs(parsed.query)
    for key in ("src", "url", "embed"):
        vals = qs.get(key)
        if vals and vals[0].startswith("https://"):
            return vals[0]
    return url


def extract_candidate_probe_urls(base_url: str, html: str, limit: int = 3) -> list[str]:
    """Extract clean candidate event/embed URLs from a discovery site's HTML."""
    out: list[str] = []
    seen: set[str] = set()
    for raw in EMBED_URL_RE.findall(html):
        cleaned = unwrap_embed_url(raw.rstrip(".,);'\""))
        if cleaned.startswith("https://") and not is_blocked_ad_url(cleaned) and cleaned not in seen:
            seen.add(cleaned)
            out.append(cleaned)
            if len(out) >= limit:
                return out
    for href in EVENT_LINK_RE.findall(html):
        full = urljoin(base_url, href)
        if full.startswith("https://") and not is_blocked_ad_url(full) and full not in seen:
            seen.add(full)
            out.append(full)
            if len(out) >= limit:
                return out
    return out


async def check_devices_idle(client: aiohttp.ClientSession,
                             mithrandir_url: str = MITHRANDIR_STATUS_URL,
                             local_health_url: str = LOCAL_HEALTH_URL) -> tuple[bool, str]:
    """Return (True, 'idle') only if no StreamKeeper device or shared session is actively streaming."""
    try:
        async with client.get(mithrandir_url, timeout=aiohttp.ClientTimeout(total=5)) as res:
            if res.status == 200:
                data = await res.json()
                shared = data.get("shared_session") or {}
                if shared.get("active"):
                    return False, "Active shared StreamKeeper session"
                busy_devices = []
                for dev in data.get("devices") or []:
                    name = dev.get("device") or "unknown"
                    streams = [s for s in (dev.get("streams") or []) if not str(s.get("stream_id") or "").startswith("probe-")]
                    if dev.get("is_watching") or streams:
                        busy_devices.append(f"{name} ({len(streams) or 1} stream(s))")
                if busy_devices:
                    return False, "Active streams on: " + ", ".join(busy_devices)
                return True, "idle"
    except Exception:
        pass

    # Fallback: check local StreamKeeper /health if Mithrandir is temporarily unavailable.
    try:
        async with client.get(local_health_url, timeout=aiohttp.ClientTimeout(total=4)) as res:
            if res.status == 200:
                data = await res.json()
                if data.get("is_watching"):
                    return False, "Local StreamKeeper is watching"
                return True, "idle (local health fallback)"
    except Exception:
        pass
    return True, "idle (no active local controller)"


async def probe_url_in_sandbox(url: str, play_timeout: int = 25, sample_seconds: int = 30) -> dict:
    """Open one stream URL in a disposable headless Firefox profile and collect playback telemetry."""
    from playwright.async_api import async_playwright

    started = time.time()
    ads_blocked = 0
    popups_blocked = 0
    tmp_dir = tempfile.mkdtemp(prefix="sk-sandbox-")
    try:
        async with async_playwright() as pw:
            ctx = await pw.firefox.launch_persistent_context(
                tmp_dir,
                headless=True,
                viewport={"width": 1280, "height": 720},
                user_agent=UA,
                ignore_https_errors=False,
                firefox_user_prefs={
                    "media.volume_scale": "0.0",
                    "media.autoplay.default": 0,
                    "media.autoplay.blocking_policy": 0,
                    "dom.disable_open_during_load": True,
                    "dom.popup_maximum": 0,
                    "privacy.trackingprotection.enabled": True,
                },
            )
            try:
                async def route_guard(route):
                    nonlocal ads_blocked
                    if is_blocked_ad_url(route.request.url):
                        ads_blocked += 1
                        await route.abort()
                        return
                    await route.continue_()

                await ctx.route("**/*", route_guard)
                page = ctx.pages[0] if ctx.pages else await ctx.new_page()

                def on_popup(popup):
                    nonlocal popups_blocked
                    popups_blocked += 1
                    asyncio.create_task(popup.close())

                page.on("popup", on_popup)
                try:
                    await page.goto(url, wait_until="domcontentloaded", timeout=18_000)
                except Exception as exc:
                    return {
                        "url": url, "outcome": "dead_page", "error": type(exc).__name__,
                        "seconds": round(time.time() - started, 1),
                        "ads_blocked": ads_blocked, "popups_blocked": popups_blocked,
                    }

                async def inspect_videos():
                    best = None
                    for frame in list(page.frames):
                        try:
                            info = await frame.evaluate("""() => {
                                const vids = Array.from(document.querySelectorAll('video'));
                                let pick = null;
                                for (const v of vids) {
                                    const q = v.getVideoPlaybackQuality ? v.getVideoPlaybackQuality() : null;
                                    const w = v.videoWidth || 0, h = v.videoHeight || 0;
                                    const cand = {
                                        w, h, readyState: v.readyState, paused: v.paused, ended: v.ended,
                                        currentTime: Number.isFinite(v.currentTime) ? v.currentTime : 0,
                                        frames: q ? (q.totalVideoFrames || 0) : null,
                                    };
                                    if (!pick || (cand.w * cand.h > pick.w * pick.h) || (cand.readyState > pick.readyState)) {
                                        pick = cand;
                                    }
                                }
                                return pick;
                            }""")
                            if info and (best is None or (info["w"] * info["h"], info["readyState"]) > (best["w"] * best["h"], best["readyState"])):
                                best = (frame, info)
                        except Exception:
                            continue
                    return best

                clicked = False
                playing_at = None
                prev_time = None
                prev_frames = None
                samples = 0
                playing_s = 0.0
                buffering_s = 0.0
                last_tick = None
                best_res = "0x0"
                first_frames = None
                last_frames = None
                autoplay_step = "autoplay"

                while time.time() - started < play_timeout + sample_seconds + 5:
                    await asyncio.sleep(2)
                    now = time.time()
                    found = await inspect_videos()
                    if found:
                        frame, info = found
                        if info["w"] > 0 and info["h"] > 0:
                            best_res = f"{info['w']}x{info['h']}"
                        if info["paused"] and not clicked and (now - started) >= 4:
                            clicked = True
                            autoplay_step = "click"
                            try:
                                await frame.evaluate("() => { const v = document.querySelector('video'); if (v) { v.muted = true; v.play().catch(()=>{}); } }")
                                box = await page.evaluate("() => ({x: window.innerWidth/2, y: window.innerHeight/2})")
                                await page.mouse.click(box["x"], box["y"])
                            except Exception:
                                pass

                        advanced = False
                        if prev_time is not None and info["currentTime"] > prev_time + 0.1:
                            advanced = True
                        if prev_frames is not None and info["frames"] is not None and info["frames"] > prev_frames:
                            advanced = True
                        if info["readyState"] >= 2 and info["w"] > 0 and not info["paused"] and advanced:
                            if playing_at is None:
                                playing_at = now
                                first_frames = info["frames"]
                            if last_tick is not None:
                                playing_s += min(now - last_tick, 4.0)
                            last_frames = info["frames"]
                            samples += 1
                        elif playing_at is not None:
                            if last_tick is not None:
                                buffering_s += min(now - last_tick, 4.0)
                            samples += 1

                        prev_time = info["currentTime"]
                        prev_frames = info["frames"]
                        last_tick = now
                    elif not clicked and (now - started) >= 6:
                        clicked = True
                        autoplay_step = "center_click"
                        try:
                            await page.mouse.click(640, 360)
                        except Exception:
                            pass

                    if playing_at is not None and (now - playing_at) >= sample_seconds:
                        break
                    if playing_at is None and (now - started) >= play_timeout:
                        break

                if playing_at is None:
                    return {
                        "url": url, "outcome": "no_video", "resolution": best_res,
                        "seconds": round(time.time() - started, 1),
                        "autoplay_step": autoplay_step,
                        "ads_blocked": ads_blocked, "popups_blocked": popups_blocked,
                    }

                total_s = max(playing_s + buffering_s, 0.1)
                frames_delta = (last_frames - first_frames) if (first_frames is not None and last_frames is not None) else None
                return {
                    "url": url, "outcome": "playing",
                    "seconds_to_play": round(playing_at - started, 1),
                    "resolution": best_res,
                    "playing_seconds": round(playing_s, 1),
                    "buffering_seconds": round(buffering_s, 1),
                    "buffering_pct": round(100.0 * buffering_s / total_s, 1),
                    "decoded_frames_delta": frames_delta,
                    "autoplay_step": autoplay_step,
                    "ads_blocked": ads_blocked, "popups_blocked": popups_blocked,
                }
            finally:
                await ctx.close()
    except Exception as exc:
        return {
            "url": url, "outcome": "error", "error": f"{type(exc).__name__}: {str(exc)[:120]}",
            "seconds": round(time.time() - started, 1),
            "ads_blocked": ads_blocked, "popups_blocked": popups_blocked,
        }
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def record_sandbox_reliability(rel: PlaybackReliability, provider: str, sport: str, url: str, probe: dict, at: float) -> None:
    """Feed bounded sandbox observations into PlaybackReliability without dominating real watch hours."""
    if not provider or not sport or not url:
        return
    outcome = probe.get("outcome")
    if outcome not in ("playing", "no_video", "dead_page"):
        return
    feed = rel.feed(url)
    key = f"{provider}|{sport}|{feed}|{int(at // 300)}"
    row = rel.rows.setdefault(key, dict(provider=provider, sport=sport, feed=feed, at=at, playing=0.0, buffering=0.0))
    row["at"] = at
    if outcome == "playing":
        row["playing"] += min(float(probe.get("playing_seconds") or 20.0), 30.0)
        row["buffering"] += min(float(probe.get("buffering_seconds") or 0.0), 30.0)
        row["startup_successes"] = row.get("startup_successes", 0) + 1
        row["startup_seconds"] = row.get("startup_seconds", 0.0) + float(probe.get("seconds_to_play") or 10.0)
        row["longest_run_seconds"] = max(float(row.get("longest_run_seconds", 0.0)), min(float(probe.get("playing_seconds") or 20.0), 30.0))
    else:
        # Mild negative signal so consistently broken hosts rank behind proven ones.
        row["buffering"] += 15.0
    rel.dirty = True


def load_candidate_queue(discovery_path: Path, max_candidates: int = 5) -> list[dict]:
    """Select top unconfigured FMHY candidates worth sandbox playback testing."""
    if not discovery_path.exists():
        return []
    try:
        data = json.loads(discovery_path.read_text())
    except (OSError, ValueError):
        return []
    cands = data.get("candidates") or []
    rank_cov = {"schedule": 3, "sport_only": 2, "generic": 1}
    eligible = [
        c for c in cands
        if isinstance(c, dict)
        and c.get("state") == "needs_review"
        and c.get("http_status") == 200
        and isinstance(c.get("url"), str)
        and c["url"].startswith("https://")
    ]
    eligible.sort(key=lambda c: (-rank_cov.get(str(c.get("coverage")), 0), -int(bool(c.get("new"))), str(c.get("label") or "")))
    return eligible[:max_candidates]


def summarize_history(history_path: Path) -> tuple[dict, list[dict]]:
    """Aggregate rolling provider and candidate metrics from sandbox-history.jsonl."""
    prov_rows: dict[str, list[dict]] = defaultdict(list)
    cand_rows: dict[str, list[dict]] = defaultdict(list)
    if history_path.exists():
        for line in history_path.read_text().splitlines()[-5000:]:
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if r.get("kind") == "provider" and r.get("name"):
                prov_rows[r["name"]].append(r)
            elif r.get("kind") == "candidate" and r.get("site"):
                cand_rows[r["site"]].append(r)

    providers_summary = {}
    for name, rows in prov_rows.items():
        recent = rows[-20:]
        played = [r for r in recent if r.get("outcome") == "playing"]
        startups = sorted(r["seconds_to_play"] for r in played if isinstance(r.get("seconds_to_play"), (int, float)))
        med_start = startups[len(startups) // 2] if startups else None
        bufs = [r["buffering_pct"] for r in played if isinstance(r.get("buffering_pct"), (int, float))]
        avg_buf = round(sum(bufs) / len(bufs), 1) if bufs else None
        last = recent[-1]
        providers_summary[name] = {
            "runs": len(recent),
            "played": len(played),
            "pass_rate": round(100.0 * len(played) / len(recent), 1),
            "median_startup_s": med_start,
            "avg_buffering_pct": avg_buf,
            "last_at": last.get("at"),
            "last_outcome": last.get("outcome"),
            "last_resolution": last.get("resolution"),
            "last_ads_blocked": last.get("ads_blocked", 0),
        }

    candidates_summary = []
    for site, rows in cand_rows.items():
        recent = rows[-15:]
        played = [r for r in recent if r.get("outcome") == "playing"]
        pass_rate = round(100.0 * len(played) / len(recent), 1)
        startups = sorted(r["seconds_to_play"] for r in played if isinstance(r.get("seconds_to_play"), (int, float)))
        med_start = startups[len(startups) // 2] if startups else None
        ready = (
            len(recent) >= PROMOTE_MIN_RUNS
            and pass_rate >= PROMOTE_MIN_PASS_RATE
            and (med_start is None or med_start <= PROMOTE_MAX_STARTUP_S)
        )
        last = recent[-1]
        candidates_summary.append({
            "site": site,
            "label": last.get("label") or site,
            "url": last.get("site_url") or last.get("url"),
            "runs": len(recent),
            "played": len(played),
            "pass_rate": pass_rate,
            "median_startup_s": med_start,
            "ready_to_promote": ready,
            "last_at": last.get("at"),
            "last_outcome": last.get("outcome"),
            "last_resolution": last.get("resolution"),
            "last_buffering_pct": last.get("buffering_pct"),
            "last_ads_blocked": last.get("ads_blocked", 0),
        })
    candidates_summary.sort(key=lambda c: (-int(c["ready_to_promote"]), -c["pass_rate"], -c["runs"], c["site"]))
    return providers_summary, candidates_summary


def sync_reliability_to_gpc(reliability_path: Path, ssh_host: str = "Ben-GPC") -> dict:
    """Losslessly merge bhbserv playback-reliability.json into Ben-GPC's copy over SSH."""
    if not reliability_path.exists():
        return {"ok": False, "peer": ssh_host, "reason": "no local playback-reliability.json"}
    src_b64 = base64.b64encode(reliability_path.read_bytes()).decode("ascii")
    remote_py = (
        "import base64, json\n"
        "from pathlib import Path\n"
        f"src = json.loads(base64.b64decode('{src_b64}').decode('utf-8'))\n"
        "dst_path = Path(r'C:\\Users\\Ben\\stream-keepalive\\playback-reliability.json')\n"
        "dst = json.loads(dst_path.read_text()) if dst_path.exists() else {'version': 1, 'rows': {}}\n"
        "merged = dict(src.get('rows') or {})\n"
        "merged.update(dst.get('rows') or {})\n"
        "tmp = dst_path.with_suffix('.tmp')\n"
        "tmp.write_text(json.dumps({'version': dst.get('version', 1), 'rows': merged}))\n"
        "tmp.replace(dst_path)\n"
        "print(json.dumps({'ok': True, 'rows': len(merged)}))\n"
    )
    try:
        res = subprocess.run(
            ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", ssh_host,
             r"C:\Users\Ben\stream-keepalive\.venv\Scripts\python.exe -"],
            input=remote_py, text=True, capture_output=True, timeout=20,
        )
        if res.returncode == 0 and res.stdout.strip():
            parsed = json.loads(res.stdout.strip().splitlines()[-1])
            return {"ok": True, "peer": ssh_host, "rows": parsed.get("rows")}
        return {"ok": False, "peer": ssh_host, "reason": (res.stderr or res.stdout or "ssh failed").strip()[:160]}
    except Exception as exc:
        return {"ok": False, "peer": ssh_host, "reason": str(exc)[:160]}


def write_json_atomic(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "w") as f:
        if hasattr(os, "fchmod"):
            os.fchmod(f.fileno(), 0o600)
        f.write(json.dumps(payload, indent=2))
    tmp.replace(path)


async def run_sandbox(
    mode: str = "both",
    per_provider: int = 1,
    max_candidates: int = 4,
    play_timeout: int = 25,
    sample_seconds: int = 25,
    budget_minutes: int = 25,
    sync_peers: bool = False,
    base_dir: Path = HERE,
    probe_fn=probe_url_in_sandbox,
    idle_fn=check_devices_idle,
) -> dict:
    started = time.time()
    deadline = started + budget_minutes * 60
    history_path = base_dir / "sandbox-history.jsonl"
    report_path = base_dir / "sandbox-report.json"
    reliability_path = base_dir / "playback-reliability.json"
    discovery_path = base_dir / "discovery-report.json"

    ssl_ctx = default_ssl_context()
    connector = aiohttp.TCPConnector(ssl=ssl_ctx) if ssl_ctx else None

    async with aiohttp.ClientSession(connector=connector, timeout=aiohttp.ClientTimeout(total=12)) as client:
        idle, reason = await idle_fn(client)
        if not idle:
            prov_hist, cand_hist = summarize_history(history_path)
            report = {
                "ran_at": int(started),
                "skipped": True,
                "skip_reason": reason,
                "mode": mode,
                "duration_s": round(time.time() - started, 1),
                "probes_run": 0,
                "providers": prov_hist,
                "candidates": cand_hist,
                "catalog_health": {},
                "reliability_sync": None,
            }
            write_json_atomic(report_path, report)
            return report

        rel = PlaybackReliability(reliability_path)
        probes_run = 0
        aborted_reason = None
        catalog_health = {}

        def append_history(entry: dict):
            with open(history_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry) + "\n")

        if mode in ("providers", "both"):
            cat = Catalog(base_dir / "provider-health.json")
            try:
                fetched = await cat.fetch(client)
                catalog_health = {
                    name: {
                        "label": row.get("label"),
                        "last_ok": row.get("last_ok"),
                        "live": row.get("live"),
                        "events": row.get("events"),
                        "latency_ms": row.get("latency_ms"),
                        "last_error": row.get("last_error"),
                    }
                    for name, row in cat.provider_summary().items()
                }
                live_matches = [m for m in fetched.get("matches", []) if m.get("live")]
            except Exception as exc:
                live_matches = []
                catalog_health = {"_error": str(exc)[:160]}

            picked_by_provider: dict[str, list[tuple[str, str, str]]] = defaultdict(list)
            for match in live_matches:
                sport = match.get("category") or "other"
                title = match.get("title") or match.get("id") or ""
                for src in match.get("sources") or []:
                    pname = src.get("provider")
                    surl = src.get("url")
                    if pname and surl and len(picked_by_provider[pname]) < per_provider:
                        picked_by_provider[pname].append((sport, title, surl))

            for provider in PROVIDERS:
                if time.time() >= deadline:
                    break
                picks = picked_by_provider.get(provider.name) or []
                for sport, title, surl in picks:
                    still_idle, why = await idle_fn(client)
                    if not still_idle:
                        aborted_reason = why
                        break
                    res = await probe_fn(surl, play_timeout=play_timeout, sample_seconds=sample_seconds)
                    now = time.time()
                    entry = {
                        "at": int(now), "kind": "provider", "name": provider.name,
                        "label": provider.label, "sport": sport, "title": title[:80], **res,
                    }
                    append_history(entry)
                    record_sandbox_reliability(rel, provider.name, sport, surl, res, now)
                    probes_run += 1
                if aborted_reason:
                    break

            rel.save(force=True)

        if not aborted_reason and mode in ("candidates", "both") and time.time() < deadline:
            queue = load_candidate_queue(discovery_path, max_candidates=max_candidates)
            for cand in queue:
                if time.time() >= deadline:
                    break
                still_idle, why = await idle_fn(client)
                if not still_idle:
                    aborted_reason = why
                    break
                site_url = cand["url"]
                host = (urlsplit(site_url).hostname or site_url).removeprefix("www.")
                probe_url = None
                try:
                    async with client.get(site_url, headers={"User-Agent": UA}, timeout=aiohttp.ClientTimeout(total=10)) as r:
                        html = (await r.read())[:300_000].decode("utf-8", errors="ignore")
                    links = extract_candidate_probe_urls(site_url, html, limit=2)
                    if links:
                        first = links[0]
                        if "/events/" in first or "/match/" in first or "/watch/" in first:
                            async with client.get(first, headers={"User-Agent": UA}, timeout=aiohttp.ClientTimeout(total=10)) as r2:
                                html2 = (await r2.read())[:200_000].decode("utf-8", errors="ignore")
                            inner = extract_candidate_probe_urls(first, html2, limit=1)
                            probe_url = inner[0] if inner else first
                        else:
                            probe_url = first
                except Exception as exc:
                    append_history({
                        "at": int(time.time()), "kind": "candidate", "site": host,
                        "label": cand.get("label") or host, "site_url": site_url,
                        "outcome": "unreachable", "error": type(exc).__name__,
                    })
                    probes_run += 1
                    continue

                if not probe_url:
                    append_history({
                        "at": int(time.time()), "kind": "candidate", "site": host,
                        "label": cand.get("label") or host, "site_url": site_url,
                        "outcome": "no_live_links",
                    })
                    probes_run += 1
                    continue

                res = await probe_fn(probe_url, play_timeout=play_timeout, sample_seconds=sample_seconds)
                append_history({
                    "at": int(time.time()), "kind": "candidate", "site": host,
                    "label": cand.get("label") or host, "site_url": site_url, **res,
                })
                probes_run += 1

        sync_result = sync_reliability_to_gpc(reliability_path) if (sync_peers and not aborted_reason and probes_run > 0) else None
        prov_hist, cand_hist = summarize_history(history_path)
        report = {
            "ran_at": int(started),
            "skipped": False,
            "skip_reason": aborted_reason,
            "mode": mode,
            "duration_s": round(time.time() - started, 1),
            "probes_run": probes_run,
            "providers": prov_hist,
            "candidates": cand_hist,
            "catalog_health": catalog_health,
            "reliability_sync": sync_result,
        }
        write_json_atomic(report_path, report)
        return report


def main():
    ap = argparse.ArgumentParser(description="Off-hours isolated stream sandbox runner")
    ap.add_argument("--mode", choices=("providers", "candidates", "both"), default="both")
    ap.add_argument("--per-provider", type=int, default=1)
    ap.add_argument("--max-candidates", type=int, default=4)
    ap.add_argument("--play-timeout", type=int, default=25)
    ap.add_argument("--sample-seconds", type=int, default=25)
    ap.add_argument("--budget-minutes", type=int, default=25)
    ap.add_argument("--sync-peers", action="store_true")
    args = ap.parse_args()
    report = asyncio.run(run_sandbox(
        mode=args.mode,
        per_provider=args.per_provider,
        max_candidates=args.max_candidates,
        play_timeout=args.play_timeout,
        sample_seconds=args.sample_seconds,
        budget_minutes=args.budget_minutes,
        sync_peers=args.sync_peers,
    ))
    print(json.dumps({
        "skipped": report["skipped"],
        "skip_reason": report["skip_reason"],
        "probes_run": report["probes_run"],
        "duration_s": report["duration_s"],
        "ready_to_promote": [c["site"] for c in report["candidates"] if c.get("ready_to_promote")],
        "reliability_sync": report["reliability_sync"],
    }))


if __name__ == "__main__":
    main()
