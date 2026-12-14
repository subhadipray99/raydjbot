import os
import re
import json
import logging
import time
import asyncio
import collections
import aiohttp
from aiohttp import web
import config
from music import music_manager
from broadcaster import broadcaster
import position
import tips
import db
from bot_status import BotStatus

logger = logging.getLogger("WebServer")
start_time = time.time()

# In-memory log buffer for live diagnostics
recent_logs = collections.deque(maxlen=1000)

class MemoryLogHandler(logging.Handler):
    def emit(self, record):
        try:
            msg = self.format(record)
            recent_logs.append(msg)
        except Exception:
            pass

memory_handler = MemoryLogHandler()
memory_handler.setLevel(logging.INFO)
memory_handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
logging.getLogger().setLevel(logging.INFO)
logging.getLogger().addHandler(memory_handler)

REGISTERED_BOTS_FILE = "registered_bots.json"


def get_registered_bots() -> list:
    """Retrieve list of registered customer bot URLs for 10-minute master keep-alive pings."""
    if not os.path.exists(REGISTERED_BOTS_FILE):
        return []
    try:
        with open(REGISTERED_BOTS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, list) else []
    except Exception as e:
        logger.warning(f"[Pinger] Could not read {REGISTERED_BOTS_FILE}: {e}")
        return []


def register_bot_url(url: str):
    """Add a new bot URL to registered_bots.json so it is automatically pinged every 10 minutes."""
    cleaned = url.strip().rstrip("/")
    if not cleaned:
        return
    bots = get_registered_bots()
    if cleaned not in bots:
        bots.append(cleaned)
        try:
            with open(REGISTERED_BOTS_FILE, "w", encoding="utf-8") as f:
                json.dump(bots, f, indent=2)
            logger.info(f"[Pinger] Enrolled new bot in 10-minute master keep-alive network: {cleaned}")
        except Exception as e:
            logger.error(f"[Pinger] Failed to save {REGISTERED_BOTS_FILE}: {e}")


async def run_self_pinger_loop():
    """Continuously pings this service's own public Render URL every 3 minutes (180s).
    
    Render's Free Tier spins down web services after 15 minutes without incoming HTTP traffic.
    Pinging our own public /health endpoint over HTTPS triggers Render's router to record an
    incoming HTTP request, continuously resetting the 15-minute inactivity timer to keep the
    Python process and Highrise WebSocket connection alive 24/7.
    """
    await asyncio.sleep(20)  # Wait for web server to start up completely
    
    my_url = (
        os.getenv("RENDER_EXTERNAL_URL", "").strip().rstrip("/")
        or config.RENDER_EXTERNAL_URL
        or (f"https://{os.getenv('RENDER_SERVICE_NAME')}.onrender.com" if os.getenv("RENDER_SERVICE_NAME") else "")
        or (config.CUSTOM_DOMAIN if config.CUSTOM_DOMAIN and "localhost" not in config.CUSTOM_DOMAIN else "")
    )
    
    if not my_url or "localhost" in my_url or "127.0.0.1" in my_url:
        logger.info("[Self-Pinger] Running locally (no public Render URL). Self-watchdog resting.")
        return

    logger.info(f"[Self-Pinger] Started 3-minute keep-alive self-watchdog for {my_url}/health")
    ping_url = f"{my_url}/health" if not my_url.endswith("/health") else my_url
    
    async with aiohttp.ClientSession() as session:
        while True:
            try:
                t0 = time.time()
                async with session.get(ping_url, timeout=aiohttp.ClientTimeout(total=12)) as resp:
                    elapsed_ms = int((time.time() - t0) * 1000)
                    BotStatus.last_self_ping_time = time.time()
                    logger.info(f"[Self-Pinger] Self-ping {ping_url} -> HTTP {resp.status} in {elapsed_ms}ms (Render 15m idle timer reset)")
            except Exception as e:
                logger.warning(f"[Self-Pinger] Self-ping notice ({ping_url}): {e}")
            await asyncio.sleep(180)  # Exactly 3 minutes (180s)


async def run_mesh_keepalive_loop():
    """Decentralized keep-alive mesh network.
    
    Every 3.5 minutes (210s), queries Supabase and pings all active bot instances in the fleet,
    as well as the master portal (zevray.com). Even if a bot temporarily slept during maintenance,
    peer pings will wake it back up immediately.
    """
    await asyncio.sleep(40)  # Stagger startup with self-pinger
    my_url = (
        os.getenv("RENDER_EXTERNAL_URL", "").strip().rstrip("/")
        or config.RENDER_EXTERNAL_URL
        or (config.CUSTOM_DOMAIN if config.CUSTOM_DOMAIN and "localhost" not in config.CUSTOM_DOMAIN else "")
    )
    
    while True:
        try:
            target_urls = set()
            # 1. Local registered bots file
            for b in get_registered_bots():
                cleaned = b.strip().rstrip("/")
                if cleaned:
                    target_urls.add(f"{cleaned}/health" if not cleaned.endswith("/health") else cleaned)
                    
            # 2. Supabase DB registered active bots
            try:
                db_bots = await db.get_all_active_bots_from_db()
                for b_url in db_bots:
                    if b_url:
                        target_urls.add(b_url.strip())
            except Exception as dbe:
                logger.debug(f"[Mesh-Pinger] Supabase bots lookup notice: {dbe}")

            # 2b. Check for expired subscriptions and auto-suspend inactive bots
            try:
                expired_list = await db.get_all_expired_user_bots()
                for exp_item in expired_list:
                    exp_bot = exp_item.get("bot", {})
                    exp_bot_id = exp_bot.get("id")
                    srv_id = exp_bot.get("render_service_id")
                    user_id = exp_bot.get("user_id")
                    if exp_bot_id:
                        logger.info(f"[Watchdog] Subscription expired for bot {exp_bot.get('render_service_name')} (User: {user_id}). Suspending...")
                        await db.mark_bot_inactive(exp_bot_id, "subscription_expired")

                        # Gracefully suspend Render service if user's Render key is on file
                        if srv_id and user_id:
                            user_cfg = await db.get_user_config(user_id) or {}
                            render_key = user_cfg.get("render_key")
                            if render_key:
                                try:
                                    async with aiohttp.ClientSession() as sus_session:
                                        sus_headers = {"Authorization": f"Bearer {render_key}", "Accept": "application/json"}
                                        async with sus_session.post(f"https://api.render.com/v1/services/{srv_id}/suspend", headers=sus_headers, timeout=aiohttp.ClientTimeout(total=8)) as sus_resp:
                                            logger.info(f"[Watchdog] Render suspend call for service {srv_id} returned HTTP {sus_resp.status}")
                                except Exception as s_err:
                                    logger.debug(f"[Watchdog] Render suspend notice: {s_err}")
            except Exception as exp_scan_err:
                logger.debug(f"[Watchdog] Expired bots scan notice: {exp_scan_err}")
                
            # 3. Always include master server zevray.com
            target_urls.add("https://zevray.com/health")
            
            # Remove our own URL if present (self-pinger handles self)
            filtered_targets = [u for u in target_urls if not (my_url and my_url in u)]
            BotStatus.mesh_nodes_count = len(filtered_targets)
            
            if filtered_targets:
                logger.info(f"[Mesh-Pinger] Starting 3.5m keep-alive wave for {len(filtered_targets)} node(s)...")
                sem = asyncio.Semaphore(5)  # Max 5 concurrent pings
                
                async def _ping_one(session, url):
                    async with sem:
                        try:
                            t0 = time.time()
                            async with session.get(url, timeout=aiohttp.ClientTimeout(total=10)) as resp:
                                elapsed_ms = int((time.time() - t0) * 1000)
                                logger.info(f"[Mesh-Pinger] Pinged node {url} -> HTTP {resp.status} ({elapsed_ms}ms)")
                        except Exception as p_err:
                            logger.debug(f"[Mesh-Pinger] Node ping notice {url}: {p_err}")

                async with aiohttp.ClientSession() as session:
                    tasks = [_ping_one(session, u) for u in filtered_targets]
                    await asyncio.gather(*tasks, return_exceptions=True)
                    
                BotStatus.last_mesh_ping_time = time.time()
        except Exception as loop_err:
            logger.error(f"[Mesh-Pinger] Unexpected error in mesh pinger loop: {loop_err}")
            
        await asyncio.sleep(210)  # Ping every 3.5 minutes (210s)


# Backwards compatibility alias
run_master_pinger_loop = run_mesh_keepalive_loop


def get_uptime() -> str:
    elapsed_seconds = int(time.time() - start_time)
    hours, remainder = divmod(elapsed_seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours}h {minutes}m {seconds}s"


def get_base_url(request: web.Request) -> str:
    """Dynamically resolve the external base URL from custom domain or incoming request headers."""
    forwarded_host = request.headers.get("X-Forwarded-Host") or request.headers.get("Host")
    forwarded_proto = request.headers.get("X-Forwarded-Proto", "https")
    if forwarded_host:
        return f"{forwarded_proto}://{forwarded_host}"
    if config.CUSTOM_DOMAIN:
        return config.CUSTOM_DOMAIN
    return config.RENDER_EXTERNAL_URL or f"http://localhost:{config.PORT}"


async def handle_status_api(request: web.Request) -> web.Response:
    """JSON status API endpoint."""
    import casino
    base_url = get_base_url(request)
    summary = BotStatus.get_summary()
    return web.json_response({
        "status": "online",
        "service": "ZevRay Highrise Bot SaaS & Jukebox",
        "domain": base_url,
        "uptime": get_uptime(),
        "highrise_connected": BotStatus.is_connected,
        "bot_id": BotStatus.bot_id,
        "connection_uptime": summary["connection_uptime"],
        "reconnect_count": BotStatus.reconnect_count,
        "room_configured": bool(config.ROOM_ID),
        "room_id": config.ROOM_ID,
        "saved_position": position.get_saved_position_dict(config.ROOM_ID),
        "floors": position.get_all_floors(config.ROOM_ID),
        "top_tipper": tips.get_top_tipper(config.ROOM_ID),
        "radio_stream_url": f"{base_url}/radio.mp3",
        "radio_url": f"{base_url}/radio.mp3",
        "player_url": f"{base_url}/player",
        "deploy_portal_url": f"{base_url}/",
        "registered_bots_count": len(get_registered_bots()),
        "master_pinger": "active (3.5m mesh interval)",
        "keepalive_self_pinger": "active (3m interval)",
        "keepalive_mesh_nodes": BotStatus.mesh_nodes_count,
        "last_self_ping": summary["last_self_ping"],
        "last_mesh_ping": summary["last_mesh_ping"],
        "music_state": music_manager.get_state(),
        "casino": casino.get_casino_stats(),
    })


async def handle_casino_api(request: web.Request) -> web.Response:
    """Return casino statistics, player wallets, and pending payout queue."""
    import casino
    return web.json_response({
        "stats": casino.get_casino_stats(),
        "wallets": casino.get_all_wallets(),
        "pending_payouts": casino.get_pending_payouts(),
    })


async def handle_root(request: web.Request) -> web.Response:
    """Root homepage: serves SaaS portal to browsers and JSON status to API clients."""
    accept_header = request.headers.get("Accept", "")
    if request.query.get("format") == "json" or (accept_header == "application/json" and "text/html" not in accept_header):
        return await handle_status_api(request)
    return await handle_landing_page(request)


async def handle_health(request: web.Request) -> web.Response:
    """Lightweight 200 OK endpoint for cron-job / UptimeRobot / Render health checks."""
    return web.Response(text="OK", status=200)


async def handle_player_state(request: web.Request) -> web.Response:
    """API endpoint providing current synchronized music state."""
    return web.json_response(music_manager.get_state())


PLAYER_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Highrise Live Room Jukebox</title>
  <!-- Favicons -->
  <link rel="apple-touch-icon" sizes="180x180" href="/apple-touch-icon.png">
  <link rel="icon" type="image/png" sizes="32x32" href="/favicon-32x32.png">
  <link rel="icon" type="image/png" sizes="16x16" href="/favicon-16x16.png">
  <link rel="manifest" href="/site.webmanifest">
  <link rel="shortcut icon" href="/favicon.ico">
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link href="https://fonts.googleapis.com/css2?family=Plus+Jakarta+Sans:wght@400;600;700;800&display=swap" rel="stylesheet">
  <style>
    * { box-sizing: border-box; margin: 0; padding: 0; }
    body {
      background: radial-gradient(circle at top, #1f1235 0%, #0d0a1a 100%);
      color: #f3f4f6;
      font-family: 'Plus Jakarta Sans', -apple-system, BlinkMacSystemFont, sans-serif;
      min-height: 100vh;
      display: flex;
      flex-direction: column;
      align-items: center;
      padding: 24px 16px;
    }
    .header {
      width: 100%;
      max-width: 560px;
      display: flex;
      align-items: center;
      justify-content: space-between;
      margin-bottom: 24px;
    }
    .badge {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      background: rgba(239, 68, 68, 0.2);
      border: 1px solid rgba(239, 68, 68, 0.4);
      color: #f87171;
      padding: 4px 12px;
      border-radius: 9999px;
      font-size: 12px;
      font-weight: 700;
      text-transform: uppercase;
      letter-spacing: 0.05em;
    }
    .badge .dot {
      width: 8px;
      height: 8px;
      background: #ef4444;
      border-radius: 50%;
      box-shadow: 0 0 10px #ef4444;
      animation: pulse 1.5s infinite;
    }
    @keyframes pulse { 0%, 100% { opacity: 1; transform: scale(1); } 50% { opacity: 0.4; transform: scale(0.85); } }
    .card {
      background: rgba(255, 255, 255, 0.04);
      border: 1px solid rgba(255, 255, 255, 0.1);
      backdrop-filter: blur(16px);
      border-radius: 24px;
      width: 100%;
      max-width: 560px;
      padding: 28px;
      box-shadow: 0 20px 40px rgba(0,0,0,0.4);
      margin-bottom: 20px;
      display: flex;
      flex-direction: column;
      align-items: center;
      text-align: center;
    }
    .art-container {
      position: relative;
      width: 220px;
      height: 220px;
      border-radius: 20px;
      overflow: hidden;
      box-shadow: 0 12px 30px rgba(147, 51, 234, 0.3);
      margin-bottom: 20px;
      background: #181428;
    }
    .art-container img {
      width: 100%;
      height: 100%;
      object-fit: cover;
    }
    .track-title {
      font-size: 20px;
      font-weight: 800;
      line-height: 1.3;
      margin-bottom: 8px;
      color: #ffffff;
      display: -webkit-box;
      -webkit-line-clamp: 2;
      -webkit-box-orient: vertical;
      overflow: hidden;
    }
    .requester {
      font-size: 14px;
      color: #a78bfa;
      font-weight: 600;
      margin-bottom: 18px;
    }
    .progress-bar-container {
      width: 100%;
      height: 6px;
      background: rgba(255, 255, 255, 0.1);
      border-radius: 999px;
      overflow: hidden;
      margin-bottom: 8px;
    }
    .progress-bar {
      height: 100%;
      width: 0%;
      background: linear-gradient(90deg, #8b5cf6, #ec4899);
      border-radius: 999px;
      transition: width 0.3s ease;
    }
    .time-info {
      width: 100%;
      display: flex;
      justify-content: space-between;
      font-size: 12px;
      color: #9ca3af;
      margin-bottom: 20px;
    }
    .btn-sync {
      background: linear-gradient(135deg, #7c3aed 0%, #ec4899 100%);
      color: white;
      border: none;
      padding: 14px 28px;
      border-radius: 999px;
      font-size: 15px;
      font-weight: 700;
      cursor: pointer;
      display: inline-flex;
      align-items: center;
      gap: 10px;
      box-shadow: 0 8px 25px rgba(236, 72, 153, 0.35);
      transition: transform 0.2s, box-shadow 0.2s;
    }
    .btn-sync:hover {
      transform: translateY(-2px);
      box-shadow: 0 12px 30px rgba(236, 72, 153, 0.5);
    }
    .queue-card {
      background: rgba(255, 255, 255, 0.03);
      border: 1px solid rgba(255, 255, 255, 0.08);
      border-radius: 20px;
      width: 100%;
      max-width: 560px;
      padding: 20px;
    }
    .queue-header {
      font-size: 15px;
      font-weight: 700;
      color: #d1d5db;
      margin-bottom: 14px;
      text-align: left;
    }
    .queue-item {
      display: flex;
      align-items: center;
      gap: 12px;
      padding: 10px;
      border-radius: 12px;
      background: rgba(255, 255, 255, 0.02);
      margin-bottom: 8px;
      text-align: left;
    }
    .queue-thumb {
      width: 48px;
      height: 48px;
      border-radius: 8px;
      object-fit: cover;
      flex-shrink: 0;
    }
    .queue-info {
      flex: 1;
      min-width: 0;
    }
    .queue-title {
      font-size: 13px;
      font-weight: 600;
      color: #f3f4f6;
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
    }
    .queue-sub {
      font-size: 11px;
      color: #9ca3af;
    }
    .instructions {
      font-size: 12px;
      color: #6b7280;
      margin-top: 16px;
      line-height: 1.5;
      text-align: center;
    }
  </style>
</head>
<body>
  <div class="header">
    <h2 style="font-size: 18px; font-weight: 800; letter-spacing: -0.02em;">🎧 Highrise Live Jukebox</h2>
    <div class="badge"><span class="dot"></span> SYNCED</div>
  </div>

  <div class="card">
    <div class="art-container">
      <img id="track-art" src="https://images.unsplash.com/photo-1511671782779-c97d3d27a1d4?w=500" alt="Album Cover">
    </div>
    <div class="track-title" id="track-title">No Music Playing</div>
    <div class="requester" id="track-requester">Type /play &lt;song&gt; in Highrise room!</div>

    <div class="progress-bar-container">
      <div class="progress-bar" id="progress-bar"></div>
    </div>
    <div class="time-info">
      <span id="time-current">0:00</span>
      <span id="time-total">0:00</span>
    </div>

    <div style="display: flex; flex-direction: column; align-items: center; gap: 14px; width: 100%;">
      <button class="btn-sync" id="btn-audio-control" onclick="toggleRadio()">
        <span id="btn-icon">🔊</span> <span id="btn-text">Listen Live (Browser)</span>
      </button>
      <div style="display: flex; align-items: center; gap: 10px; font-size: 13px; color: #9ca3af;">
        <span>🔈</span>
        <input type="range" id="volume-slider" min="0" max="1" step="0.05" value="0.8" oninput="setVolume(this.value)" style="accent-color: #ec4899; cursor: pointer; width: 120px;">
        <span>🔊</span>
      </div>
    </div>
  </div>

  <div class="queue-card">
    <div class="queue-header" id="queue-header">Upcoming Queue (0)</div>
    <div id="queue-list">
      <p style="font-size: 12px; color: #6b7280; text-align: center; padding: 12px 0;">
        The queue is empty. Request songs in room chat using <b>/play &lt;song&gt;</b> or <b>/p &lt;song&gt;</b>!
      </p>
    </div>
  </div>

  <div class="instructions">
    📻 <b>24/7 Autonomous Radio:</b> The radio station runs 24/7 on the cloud and plays directly inside your Highrise room without needing any browser or PC running.<br>
    💡 In-room commands: <b>/play &lt;song&gt;</b> &bull; <b>/skip</b> &bull; <b>/queue</b> &bull; <b>/np</b>
  </div>

  <audio id="live-audio" src="/radio.mp3" preload="none"></audio>

  <script>
    let currentPosition = 0;
    let totalDuration = 180;
    let currentTrackId = null;

    function setVolume(val) {
      const audio = document.getElementById('live-audio');
      audio.volume = parseFloat(val);
    }

    function toggleRadio() {
      const audio = document.getElementById('live-audio');
      if (audio.paused) {
        audio.src = '/radio.mp3?t=' + Date.now();
        audio.play().then(() => {
          document.getElementById('btn-icon').innerText = '⏸️';
          document.getElementById('btn-text').innerText = 'Playing Live (In Sync)';
          document.getElementById('btn-audio-control').style.background = 'linear-gradient(135deg, #10b981 0%, #059669 100%)';
        }).catch(err => {
          console.error("Audio play error:", err);
        });
      } else {
        audio.pause();
        audio.removeAttribute('src');
        audio.load();
        document.getElementById('btn-icon').innerText = '🔊';
        document.getElementById('btn-text').innerText = 'Listen Live (Browser)';
        document.getElementById('btn-audio-control').style.background = 'linear-gradient(135deg, #7c3aed 0%, #ec4899 100%)';
      }
    }

    const liveAudioEl = document.getElementById('live-audio');
    liveAudioEl.addEventListener('error', () => {
      console.warn("Live audio connection lost, retrying...");
    });

    function formatTime(secs) {
      secs = Math.max(0, Math.floor(secs));
      const m = Math.floor(secs / 60);
      const s = secs % 60;
      return `${m}:${s < 10 ? '0' : ''}${s}`;
    }

    async function fetchState() {
      try {
        const res = await fetch('/api/player-state');
        const state = await res.json();
        renderState(state);
      } catch (err) {
        console.error("Failed to fetch state:", err);
      }
    }

    let isLoadingTrack = false;

    function renderState(state) {
      const now = state.now_playing;
      if (!now) {
        document.getElementById('track-title').innerText = "Radio Active - Queue Empty";
        document.getElementById('track-requester').innerText = "Type /play <song> in Highrise chat!";
        document.getElementById('track-art').src = "https://images.unsplash.com/photo-1511671782779-c97d3d27a1d4?w=500";
        document.getElementById('progress-bar').style.width = '0%';
        document.getElementById('time-current').innerText = "0:00";
        document.getElementById('time-total').innerText = "0:00";
        currentTrackId = null;
        isLoadingTrack = false;
        renderQueue(state.queue);
        return;
      }

      currentTrackId = now.id;
      let titleHtml = now.title;
      if (now.artist) {
        titleHtml += `<div style="font-size:14px;color:#9ca3af;font-weight:600;margin-top:4px;">${now.artist}</div>`;
      }
      document.getElementById('track-title').innerHTML = titleHtml;
      if (now.is_autoplay) {
        document.getElementById('track-requester').innerHTML = '<span style="color:#f59e0b;font-weight:600;">📻 Radio AutoDJ</span> &bull; <span style="color:#9ca3af;">Type /play in chat to jump ahead!</span>';
      } else {
        document.getElementById('track-requester').innerText = "👤 Requested by @" + now.requester;
      }
      document.getElementById('track-art').src = now.thumbnail;
      totalDuration = now.duration_sec || 180;
      currentPosition = state.position_sec || 0;
      document.getElementById('time-total').innerText = now.duration_str;
      isLoadingTrack = Boolean(state.is_loading);

      if (isLoadingTrack) {
        document.getElementById('time-current').innerText = "Buffering...";
        document.getElementById('progress-bar').style.width = '0%';
      } else {
        const pct = Math.min(100, (currentPosition / totalDuration) * 100);
        document.getElementById('progress-bar').style.width = pct + '%';
        document.getElementById('time-current').innerText = formatTime(currentPosition);
      }
      renderQueue(state.queue, state.autoplay_enabled);
    }

    function updateProgressTick() {
      if (!currentTrackId || isLoadingTrack) return;
      currentPosition += 1;
      const pct = Math.min(100, (currentPosition / totalDuration) * 100);
      document.getElementById('progress-bar').style.width = pct + '%';
      document.getElementById('time-current').innerText = formatTime(currentPosition);
    }

    function renderQueue(queue, autoplayEnabled) {
      const listEl = document.getElementById('queue-list');
      document.getElementById('queue-header').innerText = `Upcoming Queue (${queue ? queue.length : 0})`;
      if (!queue || queue.length === 0) {
        const emptyText = autoplayEnabled
          ? 'Queue empty &bull; 📻 Station AutoDJ is active! Request a song using <b>/play &lt;song&gt;</b> to play next!'
          : 'The queue is empty. Request songs in room chat using <b>/play &lt;song&gt;</b> or <b>/p &lt;song&gt;</b>!';
        listEl.innerHTML = `<p style="font-size: 12px; color: #9ca3af; text-align: center; padding: 12px 0;">${emptyText}</p>`;
        return;
      }
      let html = '';
      queue.forEach((t, i) => {
        const readyBadge = t.is_cached
          ? '<span style="display:inline-block;background:rgba(16,185,129,0.2);color:#34d399;font-size:10px;font-weight:700;padding:2px 6px;border-radius:6px;margin-left:6px;vertical-align:middle;">⚡ READY</span>'
          : '';
        html += `
          <div class="queue-item">
            <img class="queue-thumb" src="${t.thumbnail}" alt="Thumbnail">
            <div class="queue-info">
              <div class="queue-title">#${i + 1} &bull; ${t.title} ${readyBadge}</div>
              <div class="queue-sub">${t.duration_str} &bull; Requested by @${t.requester}</div>
            </div>
          </div>
        `;
      });
      listEl.innerHTML = html;
    }

    fetchState();
    setInterval(fetchState, 2500);
    setInterval(updateProgressTick, 1000);
  </script>

  <div style="margin-top: 24px; text-align: center;">
    <a href="/portal" target="_blank" style="display: inline-flex; align-items: center; gap: 8px; background: rgba(139, 92, 246, 0.15); border: 1px solid rgba(139, 92, 246, 0.4); color: #c084fc; font-size: 13px; font-weight: 700; padding: 10px 20px; border-radius: 9999px; text-decoration: none; transition: all 0.2s ease;">
      <span>🚀 Want this 24/7 DJ & Floor Bot in your room? Launch yours here &rarr;</span>
    </a>
  </div>
</body>
</html>
"""


async def handle_player_page(request: web.Request) -> web.Response:
    """Serve the synchronized live jukebox player page."""
    return web.Response(
        text=PLAYER_HTML,
        content_type="text/html",
        headers={
            "Cache-Control": "no-cache, no-store, must-revalidate",
            "Pragma": "no-cache",
            "Expires": "0",
        },
    )


_play_query_locks: dict[str, asyncio.Lock] = {}
_play_query_cache: dict[str, tuple[str, str, int]] = {}
_play_query_extra: dict[str, dict] = {}
_play_query_meta: dict[str, tuple[str, int]] = {}
_play_query_orig: dict[str, str] = {}
_play_query_tasks: dict[str, asyncio.Task] = {}
_search_results_cache: dict[str, tuple[float, list[dict]]] = {}
_thumb_b64_cache: dict[str, str] = {}
_thumb_locks: dict[str, asyncio.Lock] = {}
_cache_v2_checked = False

TRACK_ACCENT_PALETTE: list[str] = [
    "#1DB954",
    "#8B5CF6",
    "#EC4899",
    "#F59E0B",
    "#38BDF8",
    "#F43F5E",
    "#10B981",
    "#6366F1",
]


def _pick_track_accent(seed_str: str) -> str:
    """Return a deterministic rich accent hex color for a track card."""
    import hashlib
    digest = hashlib.md5((seed_str or "hotel").encode("utf-8")).digest()
    return TRACK_ACCENT_PALETTE[digest[0] % len(TRACK_ACCENT_PALETTE)]


def _save_cache_index():
    """Persist query->(mp3_path, metadata) index to cache/cache_index.json."""
    try:
        os.makedirs("cache", exist_ok=True)
        index_path = os.path.join("cache", "cache_index.json")
        tmp_path = index_path + ".tmp"
        payload = {}
        for k, val in list(_play_query_cache.items()):
            mp3_path, title, dur = val
            if mp3_path and os.path.exists(mp3_path) and os.path.getsize(mp3_path) > 10000:
                extra = _play_query_extra.get(k) or {}
                payload[k] = {
                    "path": mp3_path,
                    "title": title,
                    "duration": int(dur),
                    "id": extra.get("id", ""),
                    "artist": extra.get("artist", ""),
                    "album": extra.get("album", ""),
                    "query": _play_query_orig.get(k, extra.get("query", k)),
                    "accent": extra.get("accent", _pick_track_accent(title)),
                    "thumbnail": extra.get("thumbnail", ""),
                }
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(payload, f)
        os.replace(tmp_path, index_path)
    except Exception as e:
        logger.debug(f"[WebServer] Could not save cache_index.json: {e}")


def _load_cache_index():
    """Reload previously cached MP3 metadata from cache/cache_index.json on startup."""
    try:
        index_path = os.path.join("cache", "cache_index.json")
        if not os.path.isfile(index_path):
            return
        with open(index_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return
        for k, entry in data.items():
            mp3_path = entry.get("path")
            if mp3_path and os.path.exists(mp3_path) and os.path.getsize(mp3_path) > 10000:
                title = entry.get("title") or k
                dur = int(entry.get("duration") or 200)
                _play_query_cache[k] = (mp3_path, title, dur)
                if entry.get("query"):
                    _play_query_orig[k] = entry["query"]
                _play_query_extra[k] = {
                    "id": entry.get("id", ""),
                    "artist": entry.get("artist", ""),
                    "album": entry.get("album", ""),
                    "query": entry.get("query", k),
                    "accent": entry.get("accent") or _pick_track_accent(title),
                    "thumbnail": entry.get("thumbnail", ""),
                }
    except Exception as e:
        logger.debug(f"[WebServer] Could not load cache_index.json: {e}")

STARTER_CATALOG_WARM_QUERIES: list[str] = [
    "Saiyaara Faheem Abdullah",
    "Gehra Hua Arijit Singh",
    "Kesariya Arijit Singh",
    "Chaleya Arijit Singh Shilpa Rao",
    "Blinding Lights The Weeknd",
    "Starboy The Weeknd",
    "Levitating Dua Lipa",
    "Perfect Ed Sheeran",
]


def _ensure_og_cache_v2():
    """Purge legacy/truncated MP3 files once (v4 guarantees atomic temp-file publish after full transcode)."""
    global _cache_v2_checked
    if _cache_v2_checked:
        return
    _cache_v2_checked = True
    cache_dir = "cache"
    marker = os.path.join(cache_dir, ".og_v4")
    try:
        os.makedirs(cache_dir, exist_ok=True)
        if not os.path.exists(marker):
            for fname in os.listdir(cache_dir):
                if fname.endswith((".mp3", ".m4a", ".webm", ".opus")) or fname == "cache_index.json" or fname.startswith(".tmp_"):
                    try:
                        os.remove(os.path.join(cache_dir, fname))
                    except Exception:
                        pass
            with open(marker, "w", encoding="utf-8") as f:
                f.write("og_v4\n")
            _play_query_cache.clear()
            _play_query_extra.clear()
            logger.info("[WebServer] Cleared audio cache for atomic Xing MP3 verification (v4).")
        else:
            _load_cache_index()
    except Exception as e:
        logger.warning(f"[WebServer] Could not verify cache v4 marker: {e}")


def _probe_mp3_duration_sec(mp3_path: str, fallback_sec: int = 210) -> int:
    """Read actual audio file duration in seconds via ffmpeg metadata inspection."""
    try:
        import subprocess
        import imageio_ffmpeg
        ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
        proc = subprocess.run(
            [ffmpeg_exe, "-hide_banner", "-i", mp3_path],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=5,
        )
        m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", proc.stderr or "")
        if m:
            h, mn, sec = int(m.group(1)), int(m.group(2)), float(m.group(3))
            total = int(round(h * 3600 + mn * 60 + sec))
            if 10 <= total <= 1200:
                return total
    except Exception as e:
        logger.debug(f"[WebServer] Duration probe failed for {mp3_path}: {e}")
    return max(15, int(fallback_sec or 210))


def _make_cache_key(q: str, track_id: str = "") -> str:
    clean_id = (track_id or "").strip()
    if clean_id and re.fullmatch(r"[A-Za-z0-9_-]{6,32}", clean_id):
        return f"id:{clean_id.lower()}"
    return (q or "").strip().lower()


def _lookup_cached_audio(q: str, track_id: str = "") -> tuple[str, tuple[str, str, int] | None]:
    norm_q = (q or "").strip().lower()
    keys = []
    id_key = _make_cache_key(q, track_id)
    if id_key:
        keys.append(id_key)
    if norm_q and norm_q not in keys:
        keys.append(norm_q)
    for k in keys:
        cached = _play_query_cache.get(k)
        mp3_path = cached[0] if cached else None
        if cached and mp3_path and os.path.exists(mp3_path) and os.path.getsize(mp3_path) > 10000:
            return k, cached
    clean_id = (track_id or "").strip()
    if clean_id and re.fullmatch(r"[A-Za-z0-9_-]{6,32}", clean_id):
        in_flight = _play_query_tasks.get(id_key)
        disk_path = os.path.join("cache", f"{clean_id}.mp3")
        if (in_flight is None or in_flight.done()) and os.path.exists(disk_path) and os.path.getsize(disk_path) > 10000:
            dur = _probe_mp3_duration_sec(disk_path, 210)
            res = (disk_path, q or clean_id, dur)
            _play_query_cache[id_key] = res
            return id_key, res
    return id_key or norm_q, None


async def _resolve_query_audio(
    q: str,
    requester: str,
    track_id: str = "",
    locked_title: str = "",
    locked_artist: str = "",
    locked_dur: int = 0,
    locked_album: str = "",
) -> tuple[str, str, int] | None:
    """Resolve, download/cache MP3, and return (mp3_path, title, exact_duration_sec)."""
    import hashlib
    from music import search_track_sync, download_track_audio_sync

    _ensure_og_cache_v2()

    norm_q = (q or "").strip().lower()
    cache_key, existing = _lookup_cached_audio(q, track_id)
    if existing:
        return existing

    if q:
        _play_query_orig.setdefault(cache_key, q)
        if norm_q:
            _play_query_orig.setdefault(norm_q, q)

    lock = _play_query_locks.get(cache_key)
    if lock is None:
        lock = asyncio.Lock()
        _play_query_locks[cache_key] = lock

    async with lock:
        _, existing2 = _lookup_cached_audio(q, track_id)
        if existing2:
            return existing2

        def _fetch_sync():
            tid = (track_id or "").strip()
            t_title = (locked_title or "").strip()
            t_artist = (locked_artist or "").strip()
            t_album = (locked_album or "").strip()
            t_dur = int(locked_dur or 0)

            # Fast deterministic path when Preview Card already locked track ID + metadata
            if tid and re.fullmatch(r"[A-Za-z0-9_-]{6,32}", tid) and t_title:
                _play_query_meta[cache_key] = (t_title, t_dur or 200)
                path = download_track_audio_sync(t_title, tid, q or t_title, t_dur, t_artist)
                if path and os.path.exists(path) and os.path.getsize(path) > 10000:
                    exact_dur = _probe_mp3_duration_sec(path, t_dur or 210)
                    return (path, t_title, exact_dur), {
                        "id": tid,
                        "artist": t_artist,
                        "album": t_album,
                        "query": q or t_title,
                        "accent": _pick_track_accent(tid or t_title),
                    }

            track = search_track_sync(q, requester=requester)
            if track:
                _play_query_meta[cache_key] = (track.title, int(track.duration_sec or 200))
                if norm_q:
                    _play_query_meta[norm_q] = (track.title, int(track.duration_sec or 200))
                path = download_track_audio_sync(
                    track.title, track.id, track.query or q, track.duration_sec, track.artist
                )
                if path and os.path.exists(path) and os.path.getsize(path) > 10000:
                    exact_dur = _probe_mp3_duration_sec(path, int(track.duration_sec or 210))
                    return (path, track.title, exact_dur), {
                        "id": track.id,
                        "artist": track.artist,
                        "album": track.album,
                        "query": track.query or q,
                        "accent": _pick_track_accent(track.id or track.title),
                        "thumbnail": track.thumbnail or "",
                    }

            fallback_id = tid if (tid and re.fullmatch(r"[A-Za-z0-9_-]{6,32}", tid)) else (
                "q_" + hashlib.md5((norm_q or cache_key).encode("utf-8")).hexdigest()[:12]
            )
            path = download_track_audio_sync(t_title or q, fallback_id, q, t_dur, t_artist)
            if path and os.path.exists(path) and os.path.getsize(path) > 10000:
                exact_dur = _probe_mp3_duration_sec(path, t_dur or 210)
                return (path, t_title or q, exact_dur), {
                    "id": fallback_id,
                    "artist": t_artist,
                    "album": t_album,
                    "query": q,
                    "accent": _pick_track_accent(fallback_id),
                }
            return None

        bundle = await asyncio.to_thread(_fetch_sync)
        if bundle:
            res, extra = bundle
            _play_query_cache[cache_key] = res
            _play_query_extra[cache_key] = extra
            if norm_q:
                _play_query_cache[norm_q] = res
                _play_query_extra[norm_q] = extra
            if extra.get("id"):
                id_k = f"id:{extra['id'].lower()}"
                _play_query_cache[id_k] = res
                _play_query_extra[id_k] = extra
            _save_cache_index()
            return res
        return None


async def handle_audio_search(request: web.Request) -> web.Response:
    """Return ranked OG studio track Preview Cards for live Jukebox search."""
    from music import search_track_candidates_sync

    q = (request.query.get("q") or "").strip()
    try:
        limit = max(1, min(8, int(request.query.get("limit") or 5)))
    except ValueError:
        limit = 5

    if len(q) < 2:
        return web.json_response({"ok": True, "query": q, "results": []}, headers={"Access-Control-Allow-Origin": "*"})

    _ensure_og_cache_v2()
    cache_key = f"{limit}:{q.lower()}"
    cached_entry = _search_results_cache.get(cache_key)
    if cached_entry and (time.time() - cached_entry[0]) < 120.0:
        cards = []
        for item in cached_entry[1]:
            c_copy = dict(item)
            _, hit = _lookup_cached_audio(c_copy.get("query", ""), c_copy.get("id", ""))
            if hit:
                c_copy["ready"] = True
                c_copy["duration"] = int(hit[2])
                m, s = divmod(int(hit[2]), 60)
                c_copy["duration_str"] = f"{m}:{s:02d}"
            cards.append(c_copy)
        return web.json_response({"ok": True, "query": q, "results": cards}, headers={"Access-Control-Allow-Origin": "*"})

    try:
        tracks = await asyncio.wait_for(
            asyncio.to_thread(search_track_candidates_sync, q, limit, "Search"),
            timeout=4.5,
        )
    except Exception as e:
        logger.warning(f"[WebServer] /audio/search failed for '{q}': {e}")
        return web.json_response(
            {"ok": False, "query": q, "results": [], "error": str(e)},
            status=500,
            headers={"Access-Control-Allow-Origin": "*"},
        )

    tracks = (tracks or [])[:limit]

    async def _get_card_thumb(t):
        try:
            res = await _fetch_thumb_b64(thumb_url=t.thumbnail or "", q=t.query or t.title, track_id=t.id, size=20)
            return res[1] if res else ""
        except Exception:
            return ""

    thumb_b64s = [""] * len(tracks)
    if tracks:
        try:
            thumb_b64s = await asyncio.wait_for(
                asyncio.gather(*[_get_card_thumb(t) for t in tracks], return_exceptions=True),
                timeout=2.8,
            )
        except Exception:
            thumb_b64s = [""] * len(tracks)

    cards = []
    for idx, t in enumerate(tracks):
        _, hit = _lookup_cached_audio(t.query or t.title, t.id)
        dur = int(hit[2]) if hit else int(t.duration_sec or 200)
        m, s = divmod(dur, 60)
        tb64 = thumb_b64s[idx] if (idx < len(thumb_b64s) and isinstance(thumb_b64s[idx], str)) else ""
        cards.append({
            "id": t.id,
            "title": t.title,
            "artist": t.artist or "Original Artist",
            "album": t.album or "",
            "duration": dur,
            "duration_str": f"{m}:{s:02d}",
            "query": t.query or f"{t.title} {t.artist}".strip(),
            "accent": _pick_track_accent(t.id or t.title),
            "thumbnail": t.thumbnail or "",
            "thumb_size": 20 if tb64 else 0,
            "thumb_b64": tb64,
            "ready": hit is not None,
        })

    _search_results_cache[cache_key] = (time.time(), cards)
    return web.json_response(
        {"ok": True, "query": q, "results": cards},
        headers={"Access-Control-Allow-Origin": "*"},
    )


async def _fetch_thumb_b64(thumb_url: str = "", q: str = "", track_id: str = "", size: int = 32) -> tuple[str, str] | None:
    """Download album thumbnail and convert via ffmpeg to cropped square RGB24 base64."""
    import base64
    import hashlib
    import subprocess
    import imageio_ffmpeg
    from music import search_track_candidates_sync

    size = max(16, min(48, int(size or 32)))
    key = _make_cache_key(q, track_id)
    if not key and thumb_url:
        key = "url:" + hashlib.md5(thumb_url.encode("utf-8")).hexdigest()[:12]
    if not key:
        return None

    mem_key = f"{size}:{key}"
    if mem_key in _thumb_b64_cache:
        return key, _thumb_b64_cache[mem_key]

    thumbs_dir = os.path.join("cache", "thumbs")
    os.makedirs(thumbs_dir, exist_ok=True)
    disk_file = os.path.join(thumbs_dir, f"{hashlib.md5(mem_key.encode('utf-8')).hexdigest()[:16]}.txt")
    if os.path.isfile(disk_file):
        try:
            cached_b64 = open(disk_file, "r", encoding="utf-8").read().strip()
            if len(cached_b64) == ((size * size * 3 + 2) // 3) * 4:
                _thumb_b64_cache[mem_key] = cached_b64
                return key, cached_b64
        except Exception:
            pass

    lock = _thumb_locks.get(mem_key)
    if lock is None:
        lock = asyncio.Lock()
        _thumb_locks[mem_key] = lock

    async with lock:
        if mem_key in _thumb_b64_cache:
            return key, _thumb_b64_cache[mem_key]

        def _convert_sync() -> str | None:
            resolved_url = (thumb_url or "").strip()
            if not resolved_url:
                extra = _play_query_extra.get(key) or (_play_query_extra.get((q or "").strip().lower()) if q else None) or {}
                resolved_url = (extra.get("thumbnail") or "").strip()
            if not resolved_url and (q or track_id):
                cands = search_track_candidates_sync(q or track_id, limit=1, requester="Thumb")
                if cands and cands[0].thumbnail:
                    resolved_url = cands[0].thumbnail
            if not resolved_url and track_id and re.fullmatch(r"[A-Za-z0-9_-]{11}", track_id):
                resolved_url = f"https://img.youtube.com/vi/{track_id}/hqdefault.jpg"
            if not resolved_url:
                return None

            ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
            proc = subprocess.run(
                [
                    ffmpeg_exe, "-hide_banner", "-loglevel", "error",
                    "-i", resolved_url,
                    "-vf", f"crop='min(iw,ih)':'min(iw,ih)',scale={size}:{size}:flags=bilinear,vflip",
                    "-f", "rawvideo", "-pix_fmt", "rgb24", "-"
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=6,
            )
            expected_bytes = size * size * 3
            if proc.returncode != 0 or len(proc.stdout) != expected_bytes:
                return None
            return base64.b64encode(proc.stdout).decode("ascii")

        try:
            b64 = await asyncio.wait_for(asyncio.to_thread(_convert_sync), timeout=8.0)
        except Exception as e:
            logger.debug(f"[WebServer] Thumbnail convert failed for '{key}': {e}")
            return None

        if not b64:
            return None

        _thumb_b64_cache[mem_key] = b64
        try:
            with open(disk_file, "w", encoding="utf-8") as f:
                f.write(b64)
        except Exception:
            pass
        return key, b64


async def handle_audio_thumb(request: web.Request) -> web.Response:
    """Return a 32x32 cropped RGB24 base64 album cover photo for Unity Texture2D cards."""
    thumb_url = (request.query.get("url") or "").strip()
    q = (request.query.get("q") or "").strip()
    track_id = (request.query.get("id") or "").strip()
    try:
        size = max(16, min(48, int(request.query.get("size") or 32)))
    except ValueError:
        size = 32

    if not thumb_url and not q and not track_id:
        return web.json_response({"ok": False, "error": "Missing thumbnail locator"}, status=400)

    _ensure_og_cache_v2()
    res = await _fetch_thumb_b64(thumb_url=thumb_url, q=q, track_id=track_id, size=size)
    if not res:
        return web.json_response(
            {"ok": False, "error": "Thumbnail unavailable"},
            status=404,
            headers={"Access-Control-Allow-Origin": "*"},
        )

    key, b64 = res
    return web.json_response(
        {"ok": True, "key": key, "id": track_id, "size": size, "b64": b64},
        headers={"Access-Control-Allow-Origin": "*", "Cache-Control": "public, max-age=86400"},
    )


async def handle_audio_prepare(request: web.Request) -> web.Response:
    """Trigger background track resolution/download without blocking long HTTP requests, returning ready state + duration."""
    q = (request.query.get("q") or "").strip()
    track_id = (request.query.get("id") or "").strip()
    locked_title = (request.query.get("title") or "").strip()
    locked_artist = (request.query.get("artist") or "").strip()
    locked_album = (request.query.get("album") or "").strip()
    try:
        locked_dur = int(float(request.query.get("dur") or 0))
    except ValueError:
        locked_dur = 0
    requester = (request.query.get("req") or "Guest").strip() or "Guest"
    if not q and not track_id:
        return web.json_response({"ok": False, "error": "Missing ?q= query parameter"}, status=400)

    _ensure_og_cache_v2()
    cache_key, cached = _lookup_cached_audio(q, track_id)
    if cached:
        _, title, duration_sec = cached
        extra = _play_query_extra.get(cache_key) or {}
        return web.json_response(
            {
                "ok": True,
                "ready": True,
                "id": extra.get("id", track_id),
                "query": q or extra.get("query", ""),
                "title": title,
                "artist": extra.get("artist", locked_artist),
                "album": extra.get("album", locked_album),
                "accent": extra.get("accent", _pick_track_accent(track_id or title)),
                "duration": int(duration_sec),
            },
            headers={"Access-Control-Allow-Origin": "*"},
        )

    task = _play_query_tasks.get(cache_key)
    if task is None or task.done():
        task = asyncio.create_task(
            _resolve_query_audio(q, requester, track_id, locked_title, locked_artist, locked_dur, locked_album)
        )
        _play_query_tasks[cache_key] = task

    try:
        res = await asyncio.wait_for(asyncio.shield(task), timeout=0.5)
    except asyncio.TimeoutError:
        meta = _play_query_meta.get(cache_key) or _play_query_meta.get(q.lower())
        payload = {"ok": True, "ready": False, "query": q, "id": track_id, "status": "downloading"}
        if meta:
            payload["title"] = meta[0]
            payload["duration"] = int(meta[1])
        elif locked_title:
            payload["title"] = locked_title
            if locked_dur > 0:
                payload["duration"] = locked_dur
        return web.json_response(
            payload,
            headers={"Access-Control-Allow-Origin": "*"},
        )
    except Exception as e:
        return web.json_response(
            {"ok": False, "ready": False, "error": str(e)},
            status=500,
            headers={"Access-Control-Allow-Origin": "*"},
        )

    if not res:
        return web.json_response(
            {"ok": False, "ready": False, "error": f"Could not resolve song: {q}"},
            status=404,
            headers={"Access-Control-Allow-Origin": "*"},
        )

    _, title, duration_sec = res
    extra = _play_query_extra.get(cache_key) or {}
    return web.json_response(
        {
            "ok": True,
            "ready": True,
            "id": extra.get("id", track_id),
            "query": q,
            "title": title,
            "artist": extra.get("artist", locked_artist),
            "album": extra.get("album", locked_album),
            "accent": extra.get("accent", _pick_track_accent(track_id or title)),
            "duration": int(duration_sec),
        },
        headers={"Access-Control-Allow-Origin": "*"},
    )


async def handle_audio_ready_catalog(request: web.Request) -> web.Response:
    """Return currently cached & ready starter/catalog tracks so Unity rooms can begin with 0s download wait."""
    _ensure_og_cache_v2()
    ready_tracks = []
    seen_paths: set[str] = set()
    for norm_key, cached in list(_play_query_cache.items()):
        mp3_path, title, duration_sec = cached
        if mp3_path and mp3_path not in seen_paths and os.path.exists(mp3_path) and os.path.getsize(mp3_path) > 10000:
            seen_paths.add(mp3_path)
            extra = _play_query_extra.get(norm_key) or {}
            orig_q = _play_query_orig.get(norm_key, extra.get("query", norm_key))
            tid = extra.get("id", "")
            t_key = _make_cache_key(orig_q, tid)
            tb64 = _thumb_b64_cache.get(f"20:{t_key}", "") or _thumb_b64_cache.get(f"20:{norm_key}", "")
            if not tb64:
                try:
                    t_res = await _fetch_thumb_b64(thumb_url=extra.get("thumbnail", ""), q=orig_q, track_id=tid, size=20)
                    if t_res:
                        tb64 = t_res[1]
                except Exception:
                    pass
            ready_tracks.append({
                "id": tid,
                "query": orig_q,
                "title": title,
                "artist": extra.get("artist", ""),
                "album": extra.get("album", ""),
                "accent": extra.get("accent", _pick_track_accent(title)),
                "duration": int(duration_sec),
                "thumb_size": 20 if tb64 else 0,
                "thumb_b64": tb64,
            })
    return web.json_response(
        {"ok": True, "count": len(ready_tracks), "tracks": ready_tracks},
        headers={"Access-Control-Allow-Origin": "*"},
    )


async def _prewarm_starter_catalog_loop():
    """Pre-warm top starter catalog tracks and cover thumbnails in background right after Render boots."""
    await asyncio.sleep(2.0)
    for q in STARTER_CATALOG_WARM_QUERIES:
        try:
            await _resolve_query_audio(q, "AutoDJ")
            await _fetch_thumb_b64(q=q, size=20)
        except Exception as e:
            logger.debug(f"[WebServer] Starter prewarm failed for '{q}': {e}")
        await asyncio.sleep(1.5)


async def handle_audio_info(request: web.Request) -> web.Response:
    """Pre-warm cache if needed and return exact MP3 duration + title for client/server sync."""
    q = (request.query.get("q") or "").strip()
    track_id = (request.query.get("id") or "").strip()
    requester = (request.query.get("req") or "Guest").strip() or "Guest"
    if not q and not track_id:
        return web.json_response({"ok": False, "error": "Missing ?q= query parameter"}, status=400)

    res = await _resolve_query_audio(q, requester, track_id=track_id)
    if not res:
        return web.json_response({"ok": False, "error": f"Could not resolve song: {q}"}, status=404)

    _, title, duration_sec = res
    return web.json_response(
        {
            "ok": True,
            "query": q,
            "title": title,
            "duration": int(duration_sec),
        },
        headers={"Access-Control-Allow-Origin": "*"},
    )


async def handle_audio_play_query(request: web.Request) -> web.StreamResponse:
    """Resolve a song query via canonical OG track search/download and serve the cached MP3 for Highrise PlayMusicURL."""
    q = (request.query.get("q") or "").strip()
    track_id = (request.query.get("id") or "").strip()
    locked_title = (request.query.get("title") or "").strip()
    locked_artist = (request.query.get("artist") or "").strip()
    requester = (request.query.get("req") or "Guest").strip() or "Guest"
    if not q and not track_id:
        return web.Response(status=400, text="Missing ?q= query parameter")

    res = await _resolve_query_audio(
        q, requester, track_id=track_id, locked_title=locked_title, locked_artist=locked_artist
    )
    if not res:
        return web.Response(status=404, text=f"Could not resolve song: {q}")

    mp3_path, _, duration_sec = res
    return web.FileResponse(
        mp3_path,
        headers={
            "Content-Type": "audio/mpeg",
            "X-Track-Duration": str(int(duration_sec)),
            "Access-Control-Allow-Origin": "*",
            "Cache-Control": "public, max-age=3600",
        },
    )


async def handle_audio_current(request: web.Request) -> web.StreamResponse:
    """Stream directly for Highrise in-room radio player without 302 redirect."""
    return await handle_radio_stream(request)


async def handle_radio_stream(request: web.Request) -> web.StreamResponse:
    """Stream continuous live audio for Highrise Custom Radio."""
    response = web.StreamResponse(
        status=200,
        reason="OK",
        headers={
            "Content-Type": "audio/mpeg",
            "Access-Control-Allow-Origin": "*",
            "Cache-Control": "no-cache, no-store, no-transform, must-revalidate",
            "Connection": "keep-alive",
            "Pragma": "no-cache",
            "Expires": "0",
            "icy-name": "Highrise Custom Room Radio",
            "icy-genre": "User Requested Music",
            "icy-br": "128",
            "icy-pub": "1",
            "ice-audio-info": "ice-samplerate=44100;ice-bitrate=128;ice-channels=2",
        },
    )
    await response.prepare(request)
    if request.method == "HEAD":
        return response

    q = broadcaster.subscribe()
    try:
        while True:
            chunk = await q.get()
            await response.write(chunk)
            await response.drain()
    except (ConnectionResetError, asyncio.CancelledError):
        pass
    except Exception as e:
        logger.debug(f"Client disconnected from radio stream: {e}")
    finally:
        broadcaster.unsubscribe(q)

    return response


async def handle_debug_logs(request: web.Request) -> web.Response:
    """Return recent in-memory server logs for live troubleshooting."""
    text = "\n".join(recent_logs)
    return web.Response(text=text or "No logs recorded yet.", content_type="text/plain")


async def handle_debug_download(request: web.Request) -> web.Response:
    """Trigger a test audio download and return results/diagnostics."""
    vid = request.query.get("id", "JGwWNGJdvx8")
    title = request.query.get("title", "Test Track")
    query = request.query.get("q", request.query.get("query", ""))
    target_dur = int(request.query.get("dur", 0))
    from music import download_track_audio_sync
    try:
        loop = asyncio.get_running_loop()
        res = await loop.run_in_executor(None, download_track_audio_sync, title, vid, query, target_dur)
        return web.json_response({
            "success": bool(res),
            "file_path": res,
            "exists": os.path.exists(res) if res else False,
            "size": os.path.getsize(res) if res and os.path.exists(res) else 0
        })
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)


async def handle_bot_wardrobe_api(request: web.Request) -> web.Response:
    """Return active outfit, inventory, categorized items, and available presets."""
    import outfit
    from highrise.models import Error

    room_id = request.query.get("room_id", config.ROOM_ID)
    active = outfit.get_active_outfit(room_id)
    active_dicts = [outfit.item_to_dict(it) for it in active] if active else []

    inventory_items = []
    bot_inst = broadcaster.bot
    if bot_inst and hasattr(bot_inst, "highrise") and bot_inst.highrise:
        try:
            inv_resp = await bot_inst.highrise.get_inventory()
            if hasattr(inv_resp, "items") and not isinstance(inv_resp, Error):
                inventory_items = inv_resp.items
        except Exception as e:
            logger.debug(f"Web API inventory fetch notice: {e}")

    inv_dicts = [outfit.item_to_dict(it) for it in inventory_items]
    categories = outfit.get_bot_inventory_categories(inventory_items)

    return web.json_response({
        "status": "success",
        "room_id": room_id,
        "active_outfit": active_dicts,
        "inventory": inv_dicts,
        "categories": categories,
        "presets": outfit.get_preset_metadata()
    })


async def handle_bot_outfit_post(request: web.Request) -> web.Response:
    """Equip an outfit preset or specific inventory item via Web API."""
    import outfit
    from highrise.models import Item, Error

    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "Invalid JSON body"}, status=400)

    bot_inst = broadcaster.bot
    if not bot_inst or not hasattr(bot_inst, "highrise") or not bot_inst.highrise:
        return web.json_response({"error": "Highrise bot is not currently connected to the room."}, status=503)

    room_id = body.get("room_id", config.ROOM_ID)
    preset_name = body.get("preset", "").strip().lower()
    item_id = body.get("item_id", "").strip()

    # 1. Equip Preset
    if preset_name:
        new_outfit = outfit.get_full_preset(preset_name)
        if not new_outfit:
            return web.json_response({"error": f"Unknown preset '{preset_name}'"}, status=404)

        res = await bot_inst.highrise.set_outfit(new_outfit)
        if isinstance(res, Error):
            return web.json_response({"error": f"Highrise rejected outfit: {res.message}"}, status=400)

        await outfit.save_active_outfit_async(room_id, new_outfit)
        return web.json_response({
            "status": "success",
            "message": f"Successfully equipped preset '{preset_name}'!",
            "active_outfit": [outfit.item_to_dict(it) for it in new_outfit]
        })

    # 2. Equip Single Item
    if item_id:
        try:
            inv_resp = await bot_inst.highrise.get_inventory()
            bot_items = inv_resp.items if (hasattr(inv_resp, "items") and not isinstance(inv_resp, Error)) else []
            owned_ids = {it.id for it in bot_items}
            for b in outfit.BASE_FACE:
                owned_ids.add(b.id)

            if item_id not in owned_ids:
                try:
                    buy_res = await bot_inst.highrise.buy_item(item_id)
                    if buy_res == "success":
                        owned_ids.add(item_id)
                except Exception:
                    pass

            if item_id not in owned_ids:
                return web.json_response({
                    "error": f"Bot does not own item '{item_id}' in its inventory. Please gift it to the bot first."
                }, status=400)

            cur_resp = await bot_inst.highrise.get_my_outfit()
            cur_outfit = cur_resp.outfit if (hasattr(cur_resp, "outfit") and not isinstance(cur_resp, Error)) else []
            cat = outfit.get_item_category(item_id)
            new_outfit = [it for it in cur_outfit if outfit.get_item_category(it.id) != cat]
            new_outfit.append(Item(type="clothing", amount=1, id=item_id))

            res = await bot_inst.highrise.set_outfit(new_outfit)
            if isinstance(res, Error):
                return web.json_response({"error": f"Highrise error: {res.message}"}, status=400)

            await outfit.save_active_outfit_async(room_id, new_outfit)
            return web.json_response({
                "status": "success",
                "message": f"Successfully equipped item '{item_id}'!",
                "active_outfit": [outfit.item_to_dict(it) for it in new_outfit]
            })
        except Exception as err:
            return web.json_response({"error": str(err)}, status=500)

    return web.json_response({"error": "Provide 'preset' or 'item_id'"}, status=400)


LANDING_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>ZevRay &bull; Autonomous 24/7 Highrise Butler & DJ</title>
  
  <!-- Favicons -->
  <link rel="apple-touch-icon" sizes="180x180" href="/apple-touch-icon.png">
  <link rel="icon" type="image/png" sizes="32x32" href="/favicon-32x32.png">
  <link rel="icon" type="image/png" sizes="16x16" href="/favicon-16x16.png">
  <link rel="manifest" href="/site.webmanifest">
  <link rel="shortcut icon" href="/favicon.ico">
  
  <!-- Cloudstudio Typography: Bricolage Grotesque + Geist Mono -->
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
  <link href="https://fonts.googleapis.com/css2?family=Bricolage+Grotesque:opsz,wght@12..96,400;500;600;700;800&family=Geist+Mono:wght@400;500;600;700&display=swap" rel="stylesheet">
  
  <!-- Cloud Auth & DB Client -->
  <script src="https://cdn.jsdelivr.net/npm/@supabase/supabase-js@2"></script>
  <!-- Razorpay Standard Checkout SDK -->
  <script src="https://checkout.razorpay.com/v1/checkout.js"></script>

  <style>
    :root {
      --bg: #FFF48D;
      --paper: #faf8f0;
      --paper-card: #ffffff;
      --ink: #0e0e0c;
      --ink-soft: #2e2e28;
      --ink-mute: #78786a;
      --sky: #8ED8FF;
      --lavender: #A3B1FF;
      --accent: #FFF48D;
      --ok: #27ae60;
      --border: rgba(14, 14, 12, 0.12);
      --border-dark: rgba(14, 14, 12, 0.22);
    }

    * { box-sizing: border-box; margin: 0; padding: 0; }
    
    html {
      scroll-behavior: smooth;
      -webkit-font-smoothing: antialiased;
    }

    body {
      background-color: var(--paper);
      color: var(--ink);
      font-family: 'Bricolage Grotesque', -apple-system, BlinkMacSystemFont, sans-serif;
      line-height: 1.45;
      min-height: 100vh;
      display: flex;
      flex-direction: column;
      overflow-x: hidden;
    }

    /* ---------------- CLOUDSTUDIO FIXED NAV ---------------- */
    #cs-nav {
      position: fixed;
      top: 0;
      left: 0;
      right: 0;
      z-index: 180;
      display: flex;
      align-items: center;
      justify-content: space-between;
      padding: 16px clamp(18px, 4vw, 44px);
      background: rgba(250, 248, 240, 0.88);
      backdrop-filter: blur(14px);
      -webkit-backdrop-filter: blur(14px);
      border-bottom: 1px solid var(--border);
      transition: all 0.3s ease;
    }
    .nav-brand {
      text-decoration: none;
      font-weight: 800;
      font-size: 24px;
      letter-spacing: -0.03em;
      color: var(--ink);
      display: flex;
      align-items: center;
      gap: 2px;
    }
    .nav-brand span {
      color: var(--ink);
      font-weight: 900;
    }
    .nav-links {
      display: flex;
      align-items: center;
      gap: clamp(14px, 2.5vw, 32px);
    }
    .nav-link {
      text-decoration: none;
      font-weight: 600;
      font-size: 15px;
      color: var(--ink);
      transition: opacity 0.15s ease;
    }
    .nav-link:hover { opacity: 0.65; }
    
    .btn-pill-ink {
      display: inline-flex;
      align-items: center;
      gap: 8px;
      text-decoration: none;
      font-weight: 700;
      font-size: 15px;
      background: var(--ink);
      color: var(--accent);
      padding: 11px 22px;
      border-radius: 100px;
      border: 1px solid var(--ink);
      cursor: pointer;
      font-family: inherit;
      transition: transform 0.3s cubic-bezier(.34, 1.56, .64, 1), background 0.2s ease;
    }
    .btn-pill-ink:hover {
      transform: scale(1.04);
      background: #1c1c18;
    }
    .btn-pill-outline {
      display: inline-flex;
      align-items: center;
      gap: 8px;
      text-decoration: none;
      font-weight: 700;
      font-size: 15px;
      background: transparent;
      color: var(--ink);
      padding: 11px 22px;
      border-radius: 100px;
      border: 1.5px solid var(--ink);
      cursor: pointer;
      font-family: inherit;
      transition: transform 0.2s ease, background 0.2s ease;
    }
    .btn-pill-outline:hover {
      background: rgba(14, 14, 12, 0.05);
      transform: translateY(-1px);
    }

    /* ---------------- HERO SECTION ---------------- */
    .hero-wrap {
      position: relative;
      min-height: 90vh;
      display: flex;
      flex-direction: column;
      justify-content: center;
      padding: 130px clamp(18px, 4vw, 44px) 80px;
      border-bottom: 1px solid var(--border);
      overflow: hidden;
      max-width: 1320px;
      margin: 0 auto;
      width: 100%;
    }
    
    /* Rotating Stamp Badge (Cloudstudio Signature) */
    .hero-badge-stamp {
      position: absolute;
      right: clamp(20px, 6vw, 90px);
      top: 140px;
      width: clamp(100px, 13vw, 150px);
      height: clamp(100px, 13vw, 150px);
      z-index: 5;
    }
    .spin-ring {
      position: absolute;
      inset: 0;
      animation: cs-spin 16s linear infinite;
    }
    @keyframes cs-spin {
      from { transform: rotate(0deg); }
      to { transform: rotate(360deg); }
    }
    .stamp-dot {
      position: absolute;
      inset: 0;
      display: flex;
      align-items: center;
      justify-content: center;
    }
    .stamp-dot span {
      width: 36%;
      height: 36%;
      border-radius: 50%;
      background: var(--ink);
    }
    .stamp-avatar-wrap {
      position: absolute;
      inset: 0;
      display: flex;
      align-items: center;
      justify-content: center;
    }
    .stamp-avatar-img {
      width: 58%;
      height: 58%;
      border-radius: 50%;
      object-fit: cover;
      border: 2px solid var(--ink);
      box-shadow: 0 4px 12px rgba(14, 14, 12, 0.22);
      background: #ffffff;
      transition: transform 0.3s ease;
    }
    .stamp-avatar-img:hover {
      transform: scale(1.08);
    }

    .nav-ig-pill {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      padding: 6px 12px;
      border-radius: 100px;
      background: #ffffff;
      border: 1.5px solid var(--ink);
      font-size: 12px;
      font-weight: 700;
      color: var(--ink);
      text-decoration: none;
      box-shadow: 2px 2px 0 var(--ink);
      transition: all 0.15s ease;
    }
    .nav-ig-pill:hover {
      background: var(--bg);
      transform: translate(-1px, -1px);
      box-shadow: 3px 3px 0 var(--ink);
    }

    .hero-kicker {
      font-family: 'Geist Mono', monospace;
      font-size: 13px;
      letter-spacing: 0.12em;
      text-transform: uppercase;
      margin-bottom: 24px;
      display: flex;
      align-items: center;
      gap: 10px;
      font-weight: 600;
    }
    .hero-kicker-dot {
      width: 9px;
      height: 9px;
      border-radius: 50%;
      background: var(--ink);
    }

    .hero-h1 {
      font-size: clamp(2.8rem, 7vw, 6.4rem);
      line-height: 0.94;
      font-weight: 800;
      letter-spacing: -0.04em;
      margin-bottom: 28px;
      max-width: 960px;
    }
    .hero-h1-accent {
      background: var(--accent);
      padding: 0 8px;
      border-radius: 8px;
      display: inline-block;
      border: 1px solid var(--ink);
      box-shadow: 3px 3px 0 var(--ink);
    }
    .hero-lead {
      font-size: clamp(18px, 2.2vw, 24px);
      line-height: 1.4;
      color: var(--ink-soft);
      max-width: 720px;
      margin-bottom: 40px;
      font-weight: 500;
    }
    .hero-actions {
      display: flex;
      align-items: center;
      gap: 16px;
      flex-wrap: wrap;
      margin-bottom: 48px;
    }

    /* Micro-ticker */
    .hero-ticker {
      display: flex;
      gap: 24px;
      flex-wrap: wrap;
      font-family: 'Geist Mono', monospace;
      font-size: 12px;
      letter-spacing: 0.05em;
      color: var(--ink-mute);
      text-transform: uppercase;
      padding-top: 24px;
      border-top: 1px dashed var(--border);
    }
    .ticker-item {
      display: flex;
      align-items: center;
      gap: 6px;
    }
    .ticker-item span { color: var(--ok); font-weight: 700; }

    /* ---------------- INTERACTIVE JUKEBOX MOCKUP (STUDIO CARD) ---------------- */
    .live-showcase-wrap {
      max-width: 1320px;
      margin: 0 auto;
      padding: clamp(40px, 6vw, 80px) clamp(18px, 4vw, 44px);
    }
    .studio-card {
      background: var(--paper-card);
      border: 1.5px solid var(--ink);
      border-radius: 24px;
      padding: clamp(24px, 4vw, 44px);
      box-shadow: 6px 6px 0 var(--ink);
    }
    .studio-card-top {
      display: flex;
      justify-content: space-between;
      align-items: center;
      margin-bottom: 24px;
      padding-bottom: 18px;
      border-bottom: 1px solid var(--border);
    }
    .tag-editorial {
      font-family: 'Geist Mono', monospace;
      font-size: 12px;
      letter-spacing: 0.1em;
      text-transform: uppercase;
      background: var(--bg);
      border: 1px solid var(--ink);
      padding: 4px 10px;
      border-radius: 100px;
      font-weight: 700;
    }
    .live-stream-bar {
      display: grid;
      grid-template-columns: auto 1fr auto;
      gap: 20px;
      align-items: center;
      background: #f7f6ed;
      border: 1px solid var(--border);
      border-radius: 16px;
      padding: 18px 24px;
      margin-bottom: 20px;
    }
    .wave-bars {
      display: flex;
      align-items: flex-end;
      gap: 4px;
      height: 32px;
    }
    .wave-col {
      width: 5px;
      background: var(--ink);
      border-radius: 3px;
      animation: cs-wave 1.1s ease-in-out infinite alternate;
    }
    .wave-col:nth-child(1) { height: 14px; animation-delay: 0.1s; }
    .wave-col:nth-child(2) { height: 28px; animation-delay: 0.3s; }
    .wave-col:nth-child(3) { height: 8px; animation-delay: 0.2s; }
    .wave-col:nth-child(4) { height: 26px; animation-delay: 0.4s; }
    .wave-col:nth-child(5) { height: 18px; animation-delay: 0.15s; }
    @keyframes cs-wave {
      0% { transform: scaleY(0.3); }
      100% { transform: scaleY(1); }
    }
    .command-pills {
      display: flex;
      gap: 8px;
      flex-wrap: wrap;
    }
    .cmd-pill {
      font-family: 'Geist Mono', monospace;
      font-size: 12px;
      font-weight: 600;
      background: #ffffff;
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 4px 10px;
      color: var(--ink);
    }

    /* ---------------- SECTION 01: WHAT WE DO (EDITORIAL GRID) ---------------- */
    .section-wrap {
      max-width: 1320px;
      margin: 0 auto;
      padding: clamp(60px, 8vw, 120px) clamp(18px, 4vw, 44px);
    }
    .sec-kicker {
      font-family: 'Geist Mono', monospace;
      font-size: 13px;
      letter-spacing: 0.14em;
      text-transform: uppercase;
      margin-bottom: 16px;
      display: flex;
      align-items: center;
      gap: 10px;
      font-weight: 600;
    }
    .sec-h2 {
      font-size: clamp(2.4rem, 5.5vw, 4.8rem);
      line-height: 0.96;
      font-weight: 800;
      letter-spacing: -0.035em;
      margin-bottom: 56px;
      max-width: 880px;
    }
    .grid-2col {
      display: grid;
      grid-template-columns: repeat(2, 1fr);
      gap: 24px;
    }
    @media (max-width: 820px) {
      .grid-2col { grid-template-columns: 1fr; }
      .nav-links { display: none; }
      .live-stream-bar { grid-template-columns: 1fr; }
    }
    .editorial-card {
      background: var(--paper-card);
      border: 1.5px solid var(--ink);
      border-radius: 20px;
      padding: clamp(28px, 4vw, 40px);
      box-shadow: 4px 4px 0 var(--ink);
      display: flex;
      flex-direction: column;
      justify-content: space-between;
      transition: transform 0.2s ease, box-shadow 0.2s ease;
    }
    .editorial-card:hover {
      transform: translateY(-2px);
      box-shadow: 6px 6px 0 var(--ink);
    }
    .card-num {
      font-family: 'Geist Mono', monospace;
      font-size: 16px;
      font-weight: 700;
      color: var(--ink-mute);
      margin-bottom: 24px;
      display: flex;
      justify-content: space-between;
      align-items: center;
    }
    .card-title {
      font-size: clamp(24px, 3vw, 32px);
      font-weight: 800;
      letter-spacing: -0.025em;
      line-height: 1.1;
      margin-bottom: 14px;
    }
    .card-body {
      font-size: 15px;
      line-height: 1.6;
      color: var(--ink-soft);
      font-weight: 500;
    }

    /* ---------------- SECTION 02: THE 3-STEP SHIP PROCESS ---------------- */
    .steps-grid {
      display: grid;
      grid-template-columns: repeat(3, 1fr);
      gap: 20px;
      margin-top: 40px;
    }
    @media (max-width: 880px) {
      .steps-grid { grid-template-columns: 1fr; }
    }
    .step-box {
      background: #ffffff;
      border: 1.5px solid var(--ink);
      border-radius: 18px;
      padding: 30px 24px;
      box-shadow: 3px 3px 0 var(--ink);
    }
    .step-badge {
      display: inline-block;
      font-family: 'Geist Mono', monospace;
      font-size: 12px;
      font-weight: 700;
      background: var(--sky);
      border: 1px solid var(--ink);
      padding: 3px 10px;
      border-radius: 6px;
      margin-bottom: 18px;
    }
    .step-title {
      font-size: 20px;
      font-weight: 800;
      margin-bottom: 10px;
      letter-spacing: -0.015em;
    }
    .step-desc {
      font-size: 14px;
      color: var(--ink-soft);
      line-height: 1.55;
    }

    /* ---------------- FAQ ACCORDION ---------------- */
    .faq-list {
      display: flex;
      flex-direction: column;
      gap: 14px;
      max-width: 880px;
      margin: 0 auto;
    }
    .faq-item {
      background: #ffffff;
      border: 1.5px solid var(--ink);
      border-radius: 16px;
      padding: 24px 28px;
      box-shadow: 3px 3px 0 var(--ink);
    }
    .faq-q {
      font-size: 18px;
      font-weight: 800;
      letter-spacing: -0.01em;
      margin-bottom: 8px;
    }
    .faq-a {
      font-size: 14px;
      color: var(--ink-soft);
      line-height: 1.6;
    }

    /* ---------------- BOTTOM BIG CALLOUT BANNER ---------------- */
    .banner-cta {
      background: var(--bg);
      border-top: 1.5px solid var(--ink);
      border-bottom: 1.5px solid var(--ink);
      padding: clamp(60px, 8vw, 100px) clamp(18px, 4vw, 44px);
      text-align: center;
    }
    .banner-h2 {
      font-size: clamp(2.6rem, 6vw, 5.2rem);
      line-height: 0.95;
      font-weight: 800;
      letter-spacing: -0.035em;
      margin-bottom: 24px;
    }
    .banner-sub {
      font-size: 18px;
      color: var(--ink-soft);
      max-width: 600px;
      margin: 0 auto 36px;
      font-weight: 500;
    }

    /* ---------------- PRICING & HOSTING PLANS STYLES ---------------- */
    .currency-pill-box {
      display: inline-flex;
      background: #ffffff;
      border: 1.5px solid var(--ink);
      border-radius: 100px;
      padding: 3px;
      gap: 4px;
      box-shadow: 2px 2px 0 var(--ink);
    }
    .currency-pill-btn {
      border: none;
      background: transparent;
      padding: 6px 14px;
      font-size: 12px;
      font-weight: 800;
      font-family: inherit;
      color: var(--ink-mute);
      border-radius: 100px;
      cursor: pointer;
      transition: all 0.15s ease;
    }
    .currency-pill-btn.active {
      background: var(--ink);
      color: var(--accent);
    }
    .pricing-grid {
      display: grid;
      grid-template-columns: repeat(3, 1fr);
      gap: 20px;
      margin-top: 10px;
    }
    @media (max-width: 860px) {
      .pricing-grid {
        grid-template-columns: 1fr;
      }
    }
    .plan-card {
      background: #ffffff;
      border: 1.5px solid var(--border-dark);
      border-radius: 20px;
      padding: 26px 22px;
      display: flex;
      flex-direction: column;
      justify-content: space-between;
      position: relative;
      transition: all 0.2s cubic-bezier(.34, 1.56, .64, 1);
    }
    .plan-card:hover {
      border-color: var(--ink);
      transform: translateY(-3px);
      box-shadow: 5px 5px 0 var(--ink);
    }
    .plan-card.popular {
      border: 2px solid var(--ink);
      box-shadow: 6px 6px 0 var(--ink);
      background: #faf8f0;
    }
    .plan-badge {
      position: absolute;
      top: -12px;
      right: 18px;
      background: var(--bg);
      color: var(--ink);
      border: 1.5px solid var(--ink);
      font-family: 'Geist Mono', monospace;
      font-size: 10px;
      font-weight: 800;
      padding: 2px 9px;
      border-radius: 100px;
      box-shadow: 1.5px 1.5px 0 var(--ink);
    }
    .plan-badge-soon {
      background: #f1f5f9;
      color: #64748b;
      border: 1.5px solid #cbd5e1;
      box-shadow: none;
    }
    .plan-name {
      font-size: 14px;
      font-weight: 800;
      text-transform: uppercase;
      letter-spacing: 0.05em;
      color: var(--ink-soft);
      margin-bottom: 8px;
    }
    .plan-price-wrap {
      display: flex;
      align-items: baseline;
      gap: 5px;
      margin-bottom: 16px;
    }
    .plan-price {
      font-size: 36px;
      font-weight: 800;
      letter-spacing: -0.03em;
      color: var(--ink);
      line-height: 1;
    }
    .plan-duration {
      font-size: 13px;
      color: var(--ink-mute);
      font-family: 'Geist Mono', monospace;
    }
    .plan-features {
      list-style: none;
      padding: 0;
      margin: 0 0 24px 0;
      font-size: 13px;
      color: var(--ink-soft);
      line-height: 1.55;
    }
    .plan-features li {
      display: flex;
      align-items: center;
      gap: 8px;
      margin-bottom: 8px;
    }
    .btn-plan {
      width: 100%;
      border: 2px solid var(--ink);
      background: #ffffff;
      color: var(--ink);
      font-weight: 800;
      font-size: 14px;
      font-family: inherit;
      padding: 13px 16px;
      border-radius: 14px;
      cursor: pointer;
      box-shadow: 3px 3px 0 var(--ink);
      transition: all 0.15s ease;
      text-align: center;
      text-decoration: none;
      display: block;
      box-sizing: border-box;
    }
    .btn-plan:hover {
      background: var(--bg);
      transform: translate(-1px, -1px);
      box-shadow: 4px 4px 0 var(--ink);
    }
    .btn-plan.popular {
      background: var(--ink);
      color: var(--accent);
    }
    .btn-plan.popular:hover {
      background: #252520;
    }
    .btn-plan:disabled {
      opacity: 0.55;
      cursor: not-allowed;
      background: #f1f5f9;
      color: #94a3b8;
      box-shadow: none;
      border-color: #cbd5e1;
      transform: none;
    }

    /* Highrise Gold Banner */
    .hr-gold-banner {
      margin-top: 36px;
      background: #ffffff;
      border: 2px solid var(--ink);
      border-radius: 20px;
      padding: 24px 28px;
      box-shadow: 6px 6px 0 var(--ink);
      display: flex;
      align-items: center;
      gap: 24px;
      flex-wrap: wrap;
    }
    .hr-gold-banner-badge {
      width: 56px;
      height: 56px;
      border-radius: 16px;
      background: var(--accent);
      border: 2px solid var(--ink);
      display: flex;
      align-items: center;
      justify-content: center;
      box-shadow: 3px 3px 0 var(--ink);
      flex-shrink: 0;
    }

    /* Creator Spotlight Card */
    .creator-spotlight-card {
      background: #ffffff;
      border: 2px solid var(--ink);
      border-radius: 24px;
      padding: clamp(24px, 4vw, 44px);
      box-shadow: 8px 8px 0 var(--ink);
      display: flex;
      gap: clamp(24px, 4vw, 48px);
      align-items: center;
      flex-wrap: wrap;
    }
    .creator-spotlight-left {
      display: flex;
      flex-direction: column;
      align-items: center;
      gap: 12px;
      flex-shrink: 0;
    }
    .creator-spotlight-avatar {
      width: 120px;
      height: 120px;
      border-radius: 50%;
      object-fit: cover;
      border: 3px solid var(--ink);
      box-shadow: 5px 5px 0 var(--ink);
      background: var(--bg);
    }
    .creator-spotlight-badge {
      font-family: 'Geist Mono', monospace;
      font-size: 11px;
      font-weight: 800;
      background: var(--bg);
      border: 1.5px solid var(--ink);
      padding: 3px 10px;
      border-radius: 100px;
      box-shadow: 2px 2px 0 var(--ink);
      text-transform: uppercase;
    }
    .creator-spotlight-right {
      flex: 1;
      min-width: 280px;
    }
    .creator-contact-grid {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
      gap: 14px;
      margin-top: 20px;
    }
    .contact-card-mini {
      background: #faf8f0;
      border: 1.5px solid var(--border-dark);
      border-radius: 14px;
      padding: 14px 16px;
      display: flex;
      align-items: center;
      gap: 12px;
      text-decoration: none;
      color: inherit;
      transition: all 0.2s ease;
    }
    .contact-card-mini.link-card:hover {
      border-color: var(--ink);
      background: #ffffff;
      transform: translateY(-2px);
      box-shadow: 3px 3px 0 var(--ink);
    }
    .contact-card-icon {
      font-size: 24px;
      display: flex;
      align-items: center;
      justify-content: center;
      flex-shrink: 0;
    }
    .contact-card-text {
      line-height: 1.3;
    }
    .contact-card-label {
      font-size: 11px;
      font-weight: 700;
      color: var(--ink-mute);
      text-transform: uppercase;
      font-family: 'Geist Mono', monospace;
    }
    .contact-card-val {
      font-size: 14px;
      font-weight: 800;
      color: var(--ink);
      margin-top: 2px;
    }
    .contact-card-hint {
      font-size: 11px;
      color: var(--ink-mute);
      margin-top: 2px;
    }

    /* ---------------- FOOTER ---------------- */
    .cs-footer {
      padding: 48px clamp(18px, 4vw, 44px);
      background: var(--paper);
    }
    .cs-footer-inner {
      max-width: 1320px;
      margin: 0 auto;
      display: flex;
      justify-content: space-between;
      align-items: center;
      flex-wrap: wrap;
      gap: 20px;
      font-family: 'Geist Mono', monospace;
      font-size: 13px;
      color: var(--ink-mute);
    }
    .footer-nav {
      display: flex;
      gap: 24px;
    }
    .footer-nav a {
      color: var(--ink);
      text-decoration: none;
      font-weight: 600;
    }
    .footer-nav a:hover { text-decoration: underline; }

    /* ---------------- AUTH MODAL (NATIVE <DIALOG>) ---------------- */
    dialog:modal {
      border: none;
      padding: 0;
      background: transparent;
      max-width: 440px;
      width: calc(100% - 32px);
      margin: auto;
      overscroll-behavior: contain;
    }
    dialog::backdrop {
      background: rgba(14, 14, 12, 0.45);
      backdrop-filter: blur(8px);
      -webkit-backdrop-filter: blur(8px);
      overflow: hidden;
      overscroll-behavior: contain;
    }
    .auth-box {
      background: #ffffff;
      border: 2px solid var(--ink);
      border-radius: 24px;
      padding: 32px;
      box-shadow: 8px 8px 0 var(--ink);
    }
    .auth-tabs-row {
      display: flex;
      background: #f7f6ed;
      border: 1px solid var(--border);
      border-radius: 100px;
      padding: 4px;
      margin-bottom: 22px;
    }
    .auth-tab {
      flex: 1;
      border: none;
      background: none;
      font-family: inherit;
      font-weight: 700;
      font-size: 13px;
      padding: 8px;
      border-radius: 100px;
      cursor: pointer;
    }
    .auth-tab.active {
      background: var(--ink);
      color: var(--accent);
    }
    .app-input {
      width: 100%;
      background: #ffffff;
      border: 1.5px solid var(--border-dark);
      border-radius: 12px;
      padding: 12px 14px;
      font-family: inherit;
      font-size: 14px;
      color: var(--ink);
      outline: none;
      margin-top: 6px;
    }
    .app-input:focus {
      border-color: var(--ink);
      box-shadow: 2px 2px 0 var(--ink);
    }

    .btn-google-auth {
      width: 100%;
      background: #ffffff;
      border: 1.5px solid var(--ink);
      border-radius: 100px;
      padding: 12px 18px;
      font-family: inherit;
      font-size: 14px;
      font-weight: 700;
      color: var(--ink);
      display: flex;
      align-items: center;
      justify-content: center;
      gap: 12px;
      cursor: pointer;
      box-shadow: 2px 2px 0 var(--ink);
      transition: all 0.15s ease;
      margin-bottom: 16px;
    }
    .btn-google-auth:hover {
      background: #faf8f0;
      box-shadow: 4px 4px 0 var(--ink);
      transform: translate(-1px, -1px);
    }
    .btn-google-auth:active {
      box-shadow: 0 0 0 var(--ink);
      transform: translate(1px, 1px);
    }
    .auth-divider {
      display: flex;
      align-items: center;
      text-align: center;
      margin: 16px 0;
      color: var(--ink-mute);
      font-size: 11px;
      font-family: 'Geist Mono', monospace;
      text-transform: uppercase;
      letter-spacing: 0.1em;
      font-weight: 700;
    }
    .auth-divider::before,
    .auth-divider::after {
      content: '';
      flex: 1;
      border-bottom: 1px solid var(--border-dark);
    }
    .auth-divider span {
      padding: 0 12px;
    }
  </style>
</head>
<body>

  <!-- Floating Nav (Cloudstudio style) -->
  <nav id="cs-nav">
    <a href="/" class="nav-brand">
      zevray<span>*</span>
    </a>

    <div class="nav-links">
      <a href="#work" class="nav-link">What We Do</a>
      <a href="#how" class="nav-link">How It Works</a>
      <a href="#pricing" class="nav-link">Plans & Gold</a>
      <a href="/player" target="_blank" class="nav-link">Live Jukebox</a>
      <a href="#contact" class="nav-link">Contact</a>
    </div>

    <div style="display: flex; align-items: center; gap: 10px;">
      <a href="https://www.instagram.com/shuvodipray99/" target="_blank" class="nav-ig-pill" title="Follow @shuvodipray99 on Instagram">
        <svg width="13" height="13" viewBox="0 0 24 24" fill="currentColor"><path d="M12 2.163c3.204 0 3.584.012 4.85.07 3.252.148 4.771 1.691 4.919 4.919.058 1.265.069 1.645.069 4.849 0 3.205-.012 3.584-.069 4.849-.149 3.225-1.664 4.771-4.919 4.919-1.266.058-1.644.07-4.85.07-3.204 0-3.584-.012-4.849-.07-3.26-.149-4.771-1.699-4.919-4.92-.058-1.265-.07-1.644-.07-4.849 0-3.204.013-3.583.07-4.849.149-3.227 1.664-4.771 4.919-4.919 1.266-.057 1.645-.069 4.849-.069zm0-2.163c-3.259 0-3.667.014-4.947.072-4.358.2-6.78 2.618-6.98 6.98-.059 1.281-.073 1.689-.073 4.948 0 3.259.014 3.668.072 4.948.2 4.358 2.618 6.78 6.98 6.98 1.281.058 1.689.072 4.948.072 3.259 0 3.668-.014 4.948-.072 4.354-.2 6.782-2.618 6.979-6.98.059-1.28.073-1.689.073-4.948 0-3.259-.014-3.667-.072-4.947-.196-4.354-2.617-6.78-6.979-6.98-1.281-.059-1.69-.073-4.949-.073zm0 5.838c-3.403 0-6.162 2.759-6.162 6.162s2.759 6.163 6.162 6.163 6.162-2.759 6.162-6.163c0-3.403-2.759-6.162-6.162-6.162zm0 10.162c-2.209 0-4-1.79-4-4 0-2.209 1.791-4 4-4s4 1.791 4 4c0 2.21-1.791 4-4 4zm6.406-11.845c-.796 0-1.441.645-1.441 1.44s.645 1.44 1.441 1.44c.795 0 1.439-.645 1.439-1.44s-.644-1.44-1.439-1.44z"/></svg>
        <span>@shuvodipray99</span>
      </a>
      <button class="nav-link" onclick="openAuthModal()" style="background:none; border:none; cursor:pointer;" id="nav-auth-btn">Sign In</button>
      <a href="/deploy" class="btn-pill-ink">
        <span>Deploy Bot &rarr;</span>
      </a>
    </div>
  </nav>

  <!-- Hero Section -->
  <header class="hero-wrap">
    <!-- Rotating Circular Stamp Seal with Highrise HR Logo -->
    <div class="hero-badge-stamp">
      <div class="spin-ring">
        <svg viewBox="0 0 100 100" style="width:100%; height:100%">
          <defs>
            <path id="circle-path" d="M50,50 m-40,0 a40,40 0 1,1 80,0 a40,40 0 1,1 -80,0"></path>
          </defs>
          <text style="font-family:'Geist Mono',monospace; font-size:8.4px; letter-spacing:2.1px; fill:var(--ink); text-transform:uppercase; font-weight:800;">
            <textPath href="#circle-path" startOffset="0">AUTONOMOUS BUTLER &bull; 24/7 ONLINE &bull; HIGHRISE &bull; </textPath>
          </text>
        </svg>
      </div>
      <div class="stamp-avatar-wrap">
        <img src="/hr-logo.jpg" alt="Highrise" class="stamp-avatar-img" onerror="this.src='https://chainplay.gg/wp-content/uploads/2025/10/highrise_20221225172806.jpeg'">
      </div>
    </div>

    <div class="hero-kicker">
      <span class="hero-kicker-dot"></span>
      <span>( The Highrise Room Engine )</span>
    </div>

    <h1 class="hero-h1">
      Your room's next host <br>
      <span class="hero-h1-accent">isn't a person.</span>
    </h1>

    <p class="hero-lead">
      Autonomous 24/7 in-room radio, multi-floor teleportation, tip leaderboards, and permanent outfit memory. Designed for creators who want their Highrise room bustling around the clock.
    </p>

    <div class="hero-actions">
      <a href="/deploy" class="btn-pill-ink" style="font-size: 17px; padding: 14px 28px;">
        <span>Deploy Your Bot in 60s &rarr;</span>
      </a>
      <a href="/player" target="_blank" class="btn-pill-outline" style="font-size: 17px; padding: 14px 28px;">
        <span>Open Live Jukebox</span>
      </a>
    </div>

    <div class="hero-ticker">
      <div class="ticker-item"><span>&bull;</span> 100% Free Cloud Hosting</div>
      <div class="ticker-item"><span>&bull;</span> 24/7 Keep-Alive Auto-Pinger</div>
      <div class="ticker-item"><span>&bull;</span> Permanent Cloud State Sync</div>
      <div class="ticker-item"><span>&bull;</span> Zero Coding Required</div>
    </div>
  </header>

  <!-- Interactive Live Jukebox Showcase -->
  <div class="live-showcase-wrap">
    <div class="studio-card">
      <div class="studio-card-top">
        <span class="tag-editorial">Live In-Room Broadcast Simulation</span>
        <div style="font-family:'Geist Mono',monospace; font-size:12px; font-weight:700;">
          STATUS: <span style="color:var(--ok);">STREAMING 24/7</span>
        </div>
      </div>

      <div class="live-stream-bar">
        <div class="wave-bars">
          <div class="wave-col"></div>
          <div class="wave-col"></div>
          <div class="wave-col"></div>
          <div class="wave-col"></div>
          <div class="wave-col"></div>
        </div>
        <div>
          <div style="font-weight: 800; font-size: 16px;">Synchronous In-Room Radio Station</div>
          <div style="font-size: 13px; color: var(--ink-mute);">Highrise Custom Radio Link (.mp3) &bull; Synchronized for all guests</div>
        </div>
        <a href="/player" target="_blank" class="btn-pill-ink" style="font-size:13px; padding:8px 16px;">
          <span>Listen in Browser &rarr;</span>
        </a>
      </div>

      <div style="display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 10px;">
        <span style="font-size: 12px; font-family:'Geist Mono',monospace; font-weight: 600; color: var(--ink-mute);">
          BUILT-IN CHAT COMMANDS:
        </span>
        <div class="command-pills">
          <span class="cmd-pill">/play &lt;song&gt;</span>
          <span class="cmd-pill">/skip</span>
          <span class="cmd-pill">/f1 ... /f4</span>
          <span class="cmd-pill">!fit</span>
          <span class="cmd-pill">!setpos</span>
          <span class="cmd-pill">!setwelcome</span>
        </div>
      </div>
    </div>
  </div>

  <!-- Section 01: What We Do (Editorial Grid) -->
  <section class="section-wrap" id="work">
    <div class="sec-kicker">
      <span class="hero-kicker-dot"></span>
      <span>What We Do &bull; The 4 Pillars</span>
    </div>
    <h2 class="sec-h2">We don't build toys.<br>We ship autonomous room infrastructure.</h2>

    <div class="grid-2col">
      <!-- 01 -->
      <div class="editorial-card">
        <div>
          <div class="card-num">
            <span>01</span>
            <span>( Radio Stream )</span>
          </div>
          <h3 class="card-title">24/7 In-Room Music Takeover</h3>
          <p class="card-body">
            Stream directly through your Highrise room speakers via <code>/radio.mp3</code>. Guests can request any song with <code>/play</code>, jump queue, or enjoy curated autonomous playlists when the queue clears.
          </p>
        </div>
      </div>

      <!-- 02 -->
      <div class="editorial-card">
        <div>
          <div class="card-num">
            <span>02</span>
            <span>( Multi-Floor )</span>
          </div>
          <h3 class="card-title">Dynamic Multi-Floor Elevator</h3>
          <p class="card-body">
            Whether you run a 2-floor lounge or a 5-story club, walk to each level and type <code>!setfloor f1</code>, <code>!setfloor f2</code>. Guests teleport instantly across levels simply by typing <code>/f1</code> to <code>/f4</code>.
          </p>
        </div>
      </div>

      <!-- 03 -->
      <div class="editorial-card">
        <div>
          <div class="card-num">
            <span>03</span>
            <span>( Tip Engine )</span>
          </div>
          <h3 class="card-title">Live Tip Leaderboard & Top Tipper</h3>
          <p class="card-body">
            Automatically track gold tips in real time. The bot broadcasts celebratory in-room whispers, celebrates supporters, and crowns your room's Top Tipper on the live leaderboard.
          </p>
        </div>
      </div>

      <!-- 04 -->
      <div class="editorial-card">
        <div>
          <div class="card-num">
            <span>04</span>
            <span>( State Anchor )</span>
          </div>
          <h3 class="card-title">Permanent Outfits & Memory</h3>
          <p class="card-body">
            Cloud-backed encrypted state. Your bot never forgets its wardrobe (<code>!fit</code>), DJ booth anchor (<code>!setpos</code>), or welcome message when the cloud container updates or redeploys.
          </p>
        </div>
      </div>
    </div>
  </section>

  <!-- Section 02: How It Works (The 3-Step Ship Process) -->
  <section class="section-wrap" id="how" style="background:#f4f2e6; border-top:1px solid var(--border); border-bottom:1px solid var(--border);">
    <div class="sec-kicker">
      <span class="hero-kicker-dot"></span>
      <span>Execution &bull; 60 Seconds</span>
    </div>
    <h2 class="sec-h2">How it ships to your room.</h2>

    <div class="steps-grid">
      <div class="step-box">
        <span class="step-badge">STEP 01</span>
        <h3 class="step-title">Get Highrise Token</h3>
        <p class="step-desc">
          Sign into <b>create.highrise.game</b> &rarr; Bots & API Keys &rarr; Create Bot. Copy your bot's 64-character token in 30 seconds.
        </p>
      </div>

      <div class="step-box">
        <span class="step-badge">STEP 02</span>
        <h3 class="step-title">1-Click Cloud Launch</h3>
        <p class="step-desc">
          Open our dedicated <b>/deploy</b> page. Paste your token, room link, and Render key. Hit deploy &mdash; Render builds your bot container automatically.
        </p>
      </div>

      <div class="step-box">
        <span class="step-badge">STEP 03</span>
        <h3 class="step-title">Enable In-Room Audio</h3>
        <p class="step-desc">
          Copy your generated <code>.mp3</code> stream URL and paste it into Highrise <b>Room Settings &rarr; Custom Radio Station</b>. Music plays for everyone!
        </p>
      </div>
    </div>

    <div style="text-align: center; margin-top: 48px;">
      <a href="/deploy" class="btn-pill-ink" style="font-size: 16px; padding: 13px 26px;">
        <span>Go to Bot Setup Form (/deploy) &rarr;</span>
      </a>
    </div>
  </section>

  <!-- Section 03: Hosting Plans & Highrise Gold Plans -->
  <section class="section-wrap" id="pricing">
    <div class="sec-kicker">
      <span class="hero-kicker-dot"></span>
      <span>Hosting Plans &bull; Real-time Activation</span>
    </div>
    <div style="display:flex; justify-content:space-between; align-items:flex-end; flex-wrap:wrap; gap:16px; margin-bottom:28px;">
      <div>
        <h2 class="sec-h2" style="margin-bottom:8px;">Choose your room's hosting plan.</h2>
        <p style="color:var(--ink-soft); font-size:16px; max-width:620px;">
          Pay with standard methods (UPI, Cards, PayPal) or directly with <b>Highrise Gold</b>. 100% manual renewal &mdash; no surprise recurring charges.
        </p>
      </div>
      <!-- Currency Switcher -->
      <div class="currency-pill-box">
        <button type="button" id="lp-curr-inr" class="currency-pill-btn active" onclick="setLandingCurrency('INR')">🇮🇳 INR (₹)</button>
        <button type="button" id="lp-curr-usd" class="currency-pill-btn" onclick="setLandingCurrency('USD')">🌐 USD ($)</button>
        <button type="button" id="lp-curr-hrg" class="currency-pill-btn" onclick="setLandingCurrency('HRG')">🪙 HR Gold</button>
      </div>
    </div>

    <div class="pricing-grid">
      <!-- Weekly -->
      <div class="plan-card">
        <div>
          <div class="plan-name">Weekly Access</div>
          <div class="plan-price-wrap">
            <span class="plan-price" id="lp-price-weekly">₹78</span>
            <span class="plan-duration">/ 7 days</span>
          </div>
          <ul class="plan-features">
            <li><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="#27ae60" stroke-width="3"><polyline points="20 6 9 17 4 12"/></svg> 24/7 Cloud Bot on Render</li>
            <li><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="#27ae60" stroke-width="3"><polyline points="20 6 9 17 4 12"/></svg> In-Room MP3 Radio Stream</li>
            <li><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="#27ae60" stroke-width="3"><polyline points="20 6 9 17 4 12"/></svg> 68+ Highrise Emote Loops</li>
            <li><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="#27ae60" stroke-width="3"><polyline points="20 6 9 17 4 12"/></svg> Dynamic Multi-Floor Teleports</li>
            <li><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="#27ae60" stroke-width="3"><polyline points="20 6 9 17 4 12"/></svg> In-Room Blackjack Casino</li>
          </ul>
        </div>
        <a href="/deploy" id="lp-btn-weekly" class="btn-plan">
          Get 7 Days Access &rarr;
        </a>
      </div>

      <!-- Monthly (Popular) -->
      <div class="plan-card popular">
        <div class="plan-badge">MOST POPULAR</div>
        <div>
          <div class="plan-name">Monthly Access</div>
          <div class="plan-price-wrap">
            <span class="plan-price" id="lp-price-monthly">₹479</span>
            <span class="plan-duration">/ 30 days</span>
          </div>
          <ul class="plan-features">
            <li><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="#27ae60" stroke-width="3"><polyline points="20 6 9 17 4 12"/></svg> <b>Everything in Weekly</b></li>
            <li><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="#27ae60" stroke-width="3"><polyline points="20 6 9 17 4 12"/></svg> 30-Day Uninterrupted Cloud Uptime</li>
            <li><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="#27ae60" stroke-width="3"><polyline points="20 6 9 17 4 12"/></svg> Master Keep-Alive Priority Pings</li>
            <li><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="#27ae60" stroke-width="3"><polyline points="20 6 9 17 4 12"/></svg> Permanent Outfits & Position Memory</li>
            <li><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="#27ae60" stroke-width="3"><polyline points="20 6 9 17 4 12"/></svg> VIP Support from @shuvodip</li>
          </ul>
        </div>
        <a href="/deploy" id="lp-btn-monthly" class="btn-plan popular">
          Get 30 Days Access &rarr;
        </a>
      </div>

      <!-- Annual Pass -->
      <div class="plan-card">
        <div class="plan-badge plan-badge-soon">COMING SOON</div>
        <div>
          <div class="plan-name" style="color:#64748b;">Annual Pass</div>
          <div class="plan-price-wrap">
            <span class="plan-price" style="font-size:22px; color:#64748b;">Coming Soon</span>
            <span class="plan-duration">/ 365 days</span>
          </div>
          <ul class="plan-features" style="color:#64748b;">
            <li><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="#94a3b8" stroke-width="2"><circle cx="12" cy="12" r="10"/><line x1="12" y1="8" x2="12" y2="12"/><line x1="12" y1="16" x2="12.01" y2="16"/></svg> Maximum Value Yearly Pass</li>
            <li><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="#94a3b8" stroke-width="2"><circle cx="12" cy="12" r="10"/><line x1="12" y1="8" x2="12" y2="12"/><line x1="12" y1="16" x2="12.01" y2="16"/></svg> Dedicated Transcoding Node</li>
            <li><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="#94a3b8" stroke-width="2"><circle cx="12" cy="12" r="10"/><line x1="12" y1="8" x2="12" y2="12"/><line x1="12" y1="16" x2="12.01" y2="16"/></svg> Priority Custom Feature Requests</li>
          </ul>
        </div>
        <button type="button" class="btn-plan" disabled>Coming Soon</button>
      </div>
    </div>

    <!-- Highrise Gold Highlight Banner -->
    <div class="hr-gold-banner">
      <div class="hr-gold-banner-badge">
        <span style="font-size:32px;">🪙</span>
      </div>
      <div style="flex:1;">
        <div style="font-weight:800; font-size:18px; margin-bottom:4px; display:flex; align-items:center; gap:8px;">
          Prefer to pay in Highrise Gold?
          <span style="background:var(--accent); font-size:11px; font-weight:800; padding:2px 8px; border-radius:100px; border:1px solid var(--ink);">IN-GAME CURRENCY</span>
        </div>
        <div style="font-size:14px; color:var(--ink-soft); line-height:1.5;">
          You can buy any hosting plan with Highrise Gold: <b>Weekly = 400 Gold</b> &bull; <b>Monthly = 1,000 Gold</b>.<br>
          Say contact <b>@shuvodip</b> on HR (or whisper in-game) or DM on Instagram <a href="https://www.instagram.com/shuvodipray99/" target="_blank" style="color:var(--ink); font-weight:800; text-decoration:underline;">@shuvodipray99</a> to activate your plan right away!
        </div>
      </div>
      <div style="display:flex; gap:10px; align-items:center; flex-wrap:wrap;">
        <a href="https://www.instagram.com/shuvodipray99/" target="_blank" class="btn-pill-ink" style="font-size:14px; padding:10px 18px;">
          <span>DM on Instagram &rarr;</span>
        </a>
      </div>
    </div>
  </section>

  <!-- Section 04: Creator Spotlight & Contact -->
  <section class="section-wrap" id="contact" style="background:#fdfcf7; border-top:1px solid var(--border); border-bottom:1px solid var(--border);">
    <div class="sec-kicker">
      <span class="hero-kicker-dot"></span>
      <span>Creator &bull; Support &bull; Direct Contact</span>
    </div>
    <h2 class="sec-h2">Talk to the architect behind ZevRay.</h2>

    <div class="creator-spotlight-card">
      <div class="creator-spotlight-left">
        <img src="https://cdn.highrisegame.com/user/63f3bbdf56dab79de656aea7/1a1a294c813_avatar.png" alt="@shuvodip" class="creator-spotlight-avatar">
        <div class="creator-spotlight-badge">FOUNDER & DEVELOPER</div>
      </div>
      <div class="creator-spotlight-right">
        <div style="display:flex; align-items:center; gap:10px; flex-wrap:wrap; margin-bottom:8px;">
          <h3 style="font-size:26px; font-weight:800; letter-spacing:-0.02em; margin:0;">@shuvodip</h3>
          <span style="background:#dcfce7; color:#15803d; font-family:'Geist Mono',monospace; font-size:11px; font-weight:700; padding:2px 8px; border-radius:100px; border:1px solid #16a34a;">VERIFIED CREATOR</span>
        </div>
        <p style="font-size:15px; color:var(--ink-soft); line-height:1.6; margin-bottom:18px;">
          Hey! I built ZevRay to give Highrise creators a reliable, beautiful, and fully autonomous 24/7 room presence. From synchronous MP3 in-room sound and multi-floor teleports to real-time blackjack casino games and wardrobe sync, I maintain and update the platform continuously.
        </p>

        <div class="creator-contact-grid">
          <div class="contact-card-mini">
            <div class="contact-card-icon">🪙</div>
            <div class="contact-card-text">
              <div class="contact-card-label">Highrise Gold Orders</div>
              <div class="contact-card-val">Contact <b>@shuvodip</b> in HR</div>
              <div class="contact-card-hint">Weekly: 400G &bull; Monthly: 1000G</div>
            </div>
          </div>

          <a href="https://www.instagram.com/shuvodipray99/" target="_blank" class="contact-card-mini link-card">
            <div class="contact-card-icon" style="color:#e1306c;">
              <svg width="22" height="22" viewBox="0 0 24 24" fill="currentColor"><path d="M12 2.163c3.204 0 3.584.012 4.85.07 3.252.148 4.771 1.691 4.919 4.919.058 1.265.069 1.645.069 4.849 0 3.205-.012 3.584-.069 4.849-.149 3.225-1.664 4.771-4.919 4.919-1.266.058-1.644.07-4.85.07-3.204 0-3.584-.012-4.849-.07-3.26-.149-4.771-1.699-4.919-4.92-.058-1.265-.07-1.644-.07-4.849 0-3.204.013-3.583.07-4.849.149-3.227 1.664-4.771 4.919-4.919 1.266-.057 1.645-.069 4.849-.069zm0-2.163c-3.259 0-3.667.014-4.947.072-4.358.2-6.78 2.618-6.98 6.98-.059 1.281-.073 1.689-.073 4.948 0 3.259.014 3.668.072 4.948.2 4.358 2.618 6.78 6.98 6.98 1.281.058 1.689.072 4.948.072 3.259 0 3.668-.014 4.948-.072 4.354-.2 6.782-2.618 6.979-6.98.059-1.28.073-1.689.073-4.948 0-3.259-.014-3.667-.072-4.947-.196-4.354-2.617-6.78-6.979-6.98-1.281-.059-1.69-.073-4.949-.073zm0 5.838c-3.403 0-6.162 2.759-6.162 6.162s2.759 6.163 6.162 6.163 6.162-2.759 6.162-6.163c0-3.403-2.759-6.162-6.162-6.162zm0 10.162c-2.209 0-4-1.79-4-4 0-2.209 1.791-4 4-4s4 1.791 4 4c0 2.21-1.791 4-4 4zm6.406-11.845c-.796 0-1.441.645-1.441 1.44s.645 1.44 1.441 1.44c.795 0 1.439-.645 1.439-1.44s-.644-1.44-1.439-1.44z"/></svg>
            </div>
            <div class="contact-card-text">
              <div class="contact-card-label">Instagram Direct Message</div>
              <div class="contact-card-val">@shuvodipray99 &rarr;</div>
              <div class="contact-card-hint">DM for Gold activations & support</div>
            </div>
          </a>

          <div class="contact-card-mini">
            <div class="contact-card-icon">⚡</div>
            <div class="contact-card-text">
              <div class="contact-card-label">Highrise Room Testing</div>
              <div class="contact-card-val">Live In-Game Room</div>
              <div class="contact-card-hint">Test Radio, /bj & /emotes live</div>
            </div>
          </div>
        </div>
      </div>
    </div>
  </section>

  <!-- Section 05: FAQ -->
  <section class="section-wrap" id="faq">
    <div class="sec-kicker">
      <span class="hero-kicker-dot"></span>
      <span>Common Questions</span>
    </div>
    <h2 class="sec-h2">Frequently asked questions.</h2>

    <div class="faq-list">
      <div class="faq-item">
        <div class="faq-q">Does my computer or phone need to stay on?</div>
        <div class="faq-a">
          No! Your bot runs inside an autonomous cloud container on Render. You can close your laptop, turn off your phone, or go offline &mdash; the bot stays active 24/7 in your room.
        </div>
      </div>

      <div class="faq-item">
        <div class="faq-q">How does in-room sound work?</div>
        <div class="faq-a">
          Our cloud server broadcasts a direct synchronous MP3 stream (`/radio.mp3`). Highrise has a built-in Custom Radio feature in Room Settings &mdash; paste the link there, and all guests in your room hear the same music simultaneously!
        </div>
      </div>

      <div class="faq-item">
        <div class="faq-q">Can other players mess with my bot's coordinates or outfit?</div>
        <div class="faq-a">
          Never. You specify your Highrise username as the Master Administrator during deployment. Admin commands like <code>!setpos</code>, <code>!setfloor</code>, <code>!fit</code>, and <code>!setwelcome</code> strictly respond only to you.
        </div>
      </div>

      <div class="faq-item">
        <div class="faq-q">Where is the bot setup form?</div>
        <div class="faq-a">
          The bot setup form is located on our dedicated deployment page at <b><a href="/deploy" style="color:var(--ink); font-weight:700;">/deploy</a></b>. It features detailed step-by-step tutorials for every field, password reveal/hide eye toggles, and browser credential memory.
        </div>
      </div>
    </div>
  </section>

  <!-- Bottom CTA Banner (Cloudstudio signature) -->
  <section class="banner-cta">
    <h2 class="banner-h2">Ready to ship your 24/7 Highrise butler?</h2>
    <p class="banner-sub">
      Launch your autonomous DJ, multi-floor elevator, and live tip tracker on your free Render cloud account in 60 seconds.
    </p>
    <a href="/deploy" class="btn-pill-ink" style="font-size: 18px; padding: 16px 36px;">
      <span>Launch Your Bot on /deploy &rarr;</span>
    </a>
  </section>

  <!-- Footer -->
  <footer class="cs-footer">
    <div class="cs-footer-inner">
      <div>
        <b>zevray*</b> &bull; Built by <a href="https://www.instagram.com/shuvodipray99/" target="_blank" style="color:var(--ink); font-weight:800; text-decoration:none;">@shuvodip</a> on Highrise &bull; &copy; 2026 All rights reserved.
      </div>
      <div class="footer-nav">
        <a href="#work">What We Do</a>
        <a href="#pricing">Plans & Gold</a>
        <a href="#contact">Contact</a>
        <a href="https://www.instagram.com/shuvodipray99/" target="_blank" style="color:#e1306c; font-weight:700;">Instagram (@shuvodipray99)</a>
        <a href="/deploy">Deployer</a>
        <a href="/player" target="_blank">Jukebox</a>
      </div>
    </div>
  </footer>

  <!-- Auth Dialog (Native <dialog>) -->
  <dialog id="auth-dialog" closedby="any" aria-labelledby="auth-title">
    <div class="auth-box">
      <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:18px;">
        <span style="font-weight:800; font-size:18px;" id="auth-title">zevray* account</span>
        <button onclick="document.getElementById('auth-dialog').close()" style="background:none; border:none; font-size:18px; cursor:pointer;">&times;</button>
      </div>

      <!-- Google OAuth Button -->
      <button type="button" class="btn-google-auth" onclick="signInWithGoogle()">
        <svg width="18" height="18" viewBox="0 0 24 24">
          <path fill="#4285F4" d="M22.56 12.25c0-.78-.07-1.53-.2-2.25H12v4.26h5.92c-.26 1.37-1.04 2.53-2.21 3.31v2.77h3.57c2.08-1.92 3.28-4.74 3.28-8.09z"/>
          <path fill="#34A853" d="M12 23c2.97 0 5.46-.98 7.28-2.66l-3.57-2.77c-.98.66-2.23 1.06-3.71 1.06-2.86 0-5.29-1.93-6.16-4.53H2.18v2.84C3.99 20.53 7.7 23 12 23z"/>
          <path fill="#FBBC05" d="M5.84 14.09c-.22-.66-.35-1.36-.35-2.09s.13-1.43.35-2.09V7.06H2.18C1.43 8.55 1 10.22 1 12s.43 3.45 1.18 4.94l2.85-2.22.81-.63z"/>
          <path fill="#EA4335" d="M12 5.38c1.62 0 3.06.56 4.21 1.64l3.15-3.15C17.45 2.09 14.97 1 12 1 7.7 1 3.99 3.47 2.18 7.06l3.66 2.84c.87-2.6 3.3-4.52 6.16-4.52z"/>
        </svg>
        <span>Continue with Google</span>
      </button>

      <div class="auth-divider">
        <span>or with email</span>
      </div>

      <div class="auth-tabs-row">
        <button type="button" class="auth-tab active" id="tab-login" onclick="setAuthTab('login')">Sign In</button>
        <button type="button" class="auth-tab" id="tab-signup" onclick="setAuthTab('signup')">Create Account</button>
      </div>

      <form id="auth-form" onsubmit="handleAuth(event)">
        <div style="margin-bottom:14px;">
          <label style="font-size:13px; font-weight:700;">Email Address</label>
          <input type="email" id="auth-email" class="app-input" placeholder="you@example.com" required>
        </div>

        <div style="margin-bottom:14px;">
          <label style="font-size:13px; font-weight:700;">Password</label>
          <input type="password" id="auth-password" class="app-input" placeholder="••••••••" required minlength="6">
        </div>

        <div id="signup-extra" style="display:none; margin-bottom:14px;">
          <label style="font-size:13px; font-weight:700;">Highrise Username (Optional)</label>
          <input type="text" id="auth-hr" class="app-input" placeholder="e.g. Sarah">
        </div>

        <div id="auth-err" style="display:none; color:red; font-size:12px; margin-bottom:12px;"></div>

        <button type="submit" class="btn-pill-ink" style="width:100%; justify-content:center; padding:12px;" id="btn-auth-sub">
          <span id="auth-btn-txt">Sign In</span>
        </button>
      </form>
    </div>
  </dialog>

  <script>
    const SUPABASE_URL = "__SUPABASE_URL__";
    const SUPABASE_ANON_KEY = "__SUPABASE_ANON_KEY__";
    const sb = window.supabase ? window.supabase.createClient(SUPABASE_URL, SUPABASE_ANON_KEY) : null;

    let authMode = 'login';
    const authDialog = document.getElementById('auth-dialog');

    function openAuthModal() {
      if (typeof authDialog.showModal === 'function') authDialog.showModal();
    }

    function setAuthTab(mode) {
      authMode = mode;
      document.getElementById('tab-login').classList.toggle('active', mode === 'login');
      document.getElementById('tab-signup').classList.toggle('active', mode === 'signup');
      document.getElementById('signup-extra').style.display = mode === 'signup' ? 'block' : 'none';
      document.getElementById('auth-btn-txt').innerText = mode === 'signup' ? 'Create Account' : 'Sign In';
      document.getElementById('auth-err').style.display = 'none';
    }

    async function handleAuth(e) {
      e.preventDefault();
      if (!sb) return;
      const email = document.getElementById('auth-email').value.trim();
      const password = document.getElementById('auth-password').value;
      const hr = document.getElementById('auth-hr').value.trim();
      const errBox = document.getElementById('auth-err');

      try {
        if (authMode === 'signup') {
          const { error } = await sb.auth.signUp({ email, password, options: { data: { highrise_username: hr } } });
          if (error) throw error;
          alert('Check your email for confirmation link!');
          authDialog.close();
        } else {
          const { error } = await sb.auth.signInWithPassword({ email, password });
          if (error) throw error;
          authDialog.close();
          window.location.href = '/deploy';
        }
      } catch (err) {
        errBox.innerText = err.message;
        errBox.style.display = 'block';
      }
    }

    async function signInWithGoogle() {
      if (!sb) {
        alert("Authentication client not initialized.");
        return;
      }
      try {
        const { data, error } = await sb.auth.signInWithOAuth({
          provider: 'google',
          options: {
            redirectTo: window.location.origin + '/deploy'
          }
        });
        if (error) throw error;
      } catch (err) {
        const errBox = document.getElementById('auth-err');
        if (errBox) {
          errBox.innerText = err.message;
          errBox.style.display = 'block';
        } else {
          alert(err.message);
        }
      }
    }

    function renderUserNav(user) {
      const navBtn = document.getElementById('nav-auth-btn');
      if (!navBtn) return;
      const meta = user.user_metadata || {};
      const name = meta.full_name || meta.name || user.email.split('@')[0];
      const avatar = meta.avatar_url || meta.picture || '';

      let avatarHtml = '';
      if (avatar) {
        avatarHtml = `<img src="${avatar}" alt="" style="width:22px; height:22px; border-radius:50%; border:1px solid var(--ink); object-fit:cover;">`;
      }
      navBtn.innerHTML = `<span style="display:inline-flex; align-items:center; gap:8px;">${avatarHtml} Dashboard (${name})</span>`;
      navBtn.onclick = () => { window.location.href = '/deploy'; };
    }

    async function checkUser() {
      if (!sb) return;
      const { data: { session } } = await sb.auth.getSession();
      if (session && session.user) {
        renderUserNav(session.user);
      }

      sb.auth.onAuthStateChange((event, session) => {
        if (session && session.user) {
          renderUserNav(session.user);
        }
      });
    }
    let landingCurrency = 'INR';
    function setLandingCurrency(curr) {
      landingCurrency = curr;
      const inrBtn = document.getElementById('lp-curr-inr');
      const usdBtn = document.getElementById('lp-curr-usd');
      const hrgBtn = document.getElementById('lp-curr-hrg');
      if (inrBtn) inrBtn.classList.toggle('active', curr === 'INR');
      if (usdBtn) usdBtn.classList.toggle('active', curr === 'USD');
      if (hrgBtn) hrgBtn.classList.toggle('active', curr === 'HRG');

      const weeklyPriceEl = document.getElementById('lp-price-weekly');
      const monthlyPriceEl = document.getElementById('lp-price-monthly');
      const weeklyBtn = document.getElementById('lp-btn-weekly');
      const monthlyBtn = document.getElementById('lp-btn-monthly');

      if (curr === 'INR') {
        if (weeklyPriceEl) weeklyPriceEl.innerHTML = '₹78';
        if (monthlyPriceEl) monthlyPriceEl.innerHTML = '₹479';
        if (weeklyBtn) { weeklyBtn.innerHTML = 'Get 7 Days Access &rarr;'; weeklyBtn.href = '/deploy'; weeklyBtn.target = '_self'; }
        if (monthlyBtn) { monthlyBtn.innerHTML = 'Get 30 Days Access &rarr;'; monthlyBtn.href = '/deploy'; monthlyBtn.target = '_self'; }
      } else if (curr === 'USD') {
        if (weeklyPriceEl) weeklyPriceEl.innerHTML = '$1.30';
        if (monthlyPriceEl) monthlyPriceEl.innerHTML = '$5.70';
        if (weeklyBtn) { weeklyBtn.innerHTML = 'Get 7 Days Access &rarr;'; weeklyBtn.href = '/deploy'; weeklyBtn.target = '_self'; }
        if (monthlyBtn) { monthlyBtn.innerHTML = 'Get 30 Days Access &rarr;'; monthlyBtn.href = '/deploy'; monthlyBtn.target = '_self'; }
      } else if (curr === 'HRG') {
        if (weeklyPriceEl) weeklyPriceEl.innerHTML = '400 <span style="font-size:18px; font-weight:700;">Gold</span>';
        if (monthlyPriceEl) monthlyPriceEl.innerHTML = '1,000 <span style="font-size:18px; font-weight:700;">Gold</span>';
        if (weeklyBtn) { weeklyBtn.innerHTML = '🪙 Buy for 400 Gold (Contact @shuvodip) &rarr;'; weeklyBtn.href = 'https://www.instagram.com/shuvodipray99/'; weeklyBtn.target = '_blank'; }
        if (monthlyBtn) { monthlyBtn.innerHTML = '🪙 Buy for 1,000 Gold (Contact @shuvodip) &rarr;'; monthlyBtn.href = 'https://www.instagram.com/shuvodipray99/'; monthlyBtn.target = '_blank'; }
      }
    }

    checkUser();
  </script>
</body>
</html>
"""


DEPLOY_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Deploy Bot &bull; ZevRay Highrise Cloud Engine</title>
  
  <!-- Favicons -->
  <link rel="apple-touch-icon" sizes="180x180" href="/apple-touch-icon.png">
  <link rel="icon" type="image/png" sizes="32x32" href="/favicon-32x32.png">
  <link rel="icon" type="image/png" sizes="16x16" href="/favicon-16x16.png">
  <link rel="manifest" href="/site.webmanifest">
  <link rel="shortcut icon" href="/favicon.ico">
  
  <!-- Cloudstudio Typography -->
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
  <link href="https://fonts.googleapis.com/css2?family=Bricolage+Grotesque:opsz,wght@12..96,400;500;600;700;800&family=Geist+Mono:wght@400;500;600;700&display=swap" rel="stylesheet">
  
  <!-- Cloud Auth & DB Client -->
  <script src="https://cdn.jsdelivr.net/npm/@supabase/supabase-js@2"></script>
  <!-- Razorpay Standard Checkout SDK -->
  <script src="https://checkout.razorpay.com/v1/checkout.js"></script>

  <style>
    :root {
      --bg: #FFF48D;
      --paper: #faf8f0;
      --paper-card: #ffffff;
      --ink: #0e0e0c;
      --ink-soft: #2e2e28;
      --ink-mute: #78786a;
      --sky: #8ED8FF;
      --lavender: #A3B1FF;
      --accent: #FFF48D;
      --ok: #27ae60;
      --border: rgba(14, 14, 12, 0.12);
      --border-dark: rgba(14, 14, 12, 0.22);
    }

    * { box-sizing: border-box; margin: 0; padding: 0; }
    
    body {
      background-color: var(--paper);
      color: var(--ink);
      font-family: 'Bricolage Grotesque', -apple-system, BlinkMacSystemFont, sans-serif;
      line-height: 1.45;
      min-height: 100vh;
      display: flex;
      flex-direction: column;
      padding-bottom: 60px;
    }

    /* Top Nav */
    .deploy-nav {
      max-width: 1160px;
      margin: 0 auto;
      width: 100%;
      padding: 24px 20px;
      display: flex;
      justify-content: space-between;
      align-items: center;
    }
    .brand-link {
      text-decoration: none;
      font-weight: 800;
      font-size: 22px;
      color: var(--ink);
    }
    .back-link {
      font-family: 'Geist Mono', monospace;
      font-size: 13px;
      font-weight: 600;
      color: var(--ink);
      text-decoration: none;
      display: flex;
      align-items: center;
      gap: 6px;
    }
    .back-link:hover { text-decoration: underline; }

    /* Responsive 2-Column Dashboard Grid */
    .deploy-grid-layout {
      display: grid;
      grid-template-columns: 1fr 340px;
      gap: 28px;
      align-items: start;
      width: 100%;
    }
    @media (max-width: 960px) {
      .deploy-grid-layout {
        grid-template-columns: 1fr;
      }
      .deploy-sidebar {
        order: 2;
      }
    }

    .deploy-main-col {
      display: flex;
      flex-direction: column;
      gap: 24px;
      min-width: 0;
    }

    /* Core Deploy Card */
    .deploy-container {
      width: 100%;
      background: #ffffff;
      border: 2px solid var(--ink);
      border-radius: 24px;
      padding: clamp(24px, 4vw, 40px);
      box-shadow: 6px 6px 0 var(--ink);
    }

    .kicker {
      font-family: 'Geist Mono', monospace;
      font-size: 12px;
      letter-spacing: 0.12em;
      text-transform: uppercase;
      font-weight: 700;
      color: var(--ink-mute);
      margin-bottom: 8px;
    }
    .deploy-h1 {
      font-size: clamp(28px, 4.2vw, 36px);
      font-weight: 800;
      letter-spacing: -0.025em;
      line-height: 1.1;
      margin-bottom: 12px;
    }
    .deploy-sub {
      font-size: 15px;
      color: var(--ink-soft);
      line-height: 1.5;
      margin-bottom: 30px;
    }

    /* Form Steps & Tutorials */
    .form-step {
      margin-bottom: 28px;
      padding-bottom: 24px;
      border-bottom: 1px dashed var(--border);
    }
    .form-step:last-of-type {
      border-bottom: none;
      padding-bottom: 12px;
    }
    .step-header {
      display: flex;
      justify-content: space-between;
      align-items: baseline;
      margin-bottom: 8px;
    }
    .step-title {
      font-size: 15px;
      font-weight: 800;
      color: var(--ink);
    }
    .badge-req {
      font-family: 'Geist Mono', monospace;
      font-size: 10px;
      font-weight: 700;
      background: var(--bg);
      border: 1px solid var(--ink);
      padding: 2px 6px;
      border-radius: 4px;
      text-transform: uppercase;
    }
    .badge-opt {
      font-family: 'Geist Mono', monospace;
      font-size: 10px;
      font-weight: 700;
      background: #eee;
      border: 1px solid var(--border-dark);
      padding: 2px 6px;
      border-radius: 4px;
      text-transform: uppercase;
      color: var(--ink-mute);
    }

    .input-box {
      position: relative;
      display: flex;
      align-items: center;
    }
    .app-input {
      width: 100%;
      background: #ffffff;
      border: 1.5px solid var(--border-dark);
      border-radius: 12px;
      padding: 12px 14px;
      font-family: inherit;
      font-size: 14px;
      color: var(--ink);
      outline: none;
      transition: all 0.15s ease;
    }
    .app-input:focus {
      border-color: var(--ink);
      box-shadow: 2px 2px 0 var(--ink);
    }
    .btn-reveal {
      position: absolute;
      right: 12px;
      background: none;
      border: none;
      cursor: pointer;
      color: var(--ink-mute);
      display: flex;
      align-items: center;
      justify-content: center;
      padding: 4px;
    }
    .btn-reveal:hover { color: var(--ink); }

    /* Interactive Tutorial Callout */
    .tutorial-card {
      background: #f7f6ed;
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 12px 16px;
      margin-top: 10px;
      font-size: 13px;
      line-height: 1.5;
    }
    .tutorial-heading {
      font-weight: 700;
      margin-bottom: 4px;
      color: var(--ink);
    }
    .tutorial-desc {
      color: var(--ink-soft);
    }
    .tutorial-desc a {
      color: var(--ink);
      font-weight: 700;
      text-decoration: underline;
    }
    .code-sample {
      font-family: 'Geist Mono', monospace;
      font-size: 11px;
      background: rgba(0,0,0,0.04);
      padding: 2px 6px;
      border-radius: 4px;
      display: inline-block;
      margin-top: 4px;
      color: var(--ink);
    }

    /* Toggles & Preferences */
    .pref-row {
      display: flex;
      align-items: center;
      justify-content: space-between;
      margin-top: 20px;
      margin-bottom: 28px;
    }
    .switch {
      position: relative;
      display: inline-block;
      width: 44px;
      height: 24px;
      flex-shrink: 0;
    }
    .switch input { opacity: 0; width: 0; height: 0; }
    .slider {
      position: absolute;
      cursor: pointer;
      top: 0; left: 0; right: 0; bottom: 0;
      background-color: #e5e5dc;
      border: 1.5px solid var(--ink);
      transition: .2s;
      border-radius: 34px;
    }
    .slider:before {
      position: absolute;
      content: "";
      height: 16px;
      width: 16px;
      left: 3px;
      bottom: 2.5px;
      background-color: var(--ink);
      transition: .2s;
      border-radius: 50%;
    }
    input:checked + .slider {
      background-color: var(--bg);
    }
    input:checked + .slider:before {
      transform: translateX(18px);
    }

    /* Submit Button */
    .btn-submit {
      width: 100%;
      background: var(--ink);
      color: var(--accent);
      border: 2px solid var(--ink);
      border-radius: 100px;
      padding: 16px 28px;
      font-family: inherit;
      font-size: 16px;
      font-weight: 800;
      cursor: pointer;
      display: flex;
      align-items: center;
      justify-content: center;
      gap: 10px;
      box-shadow: 4px 4px 0 var(--ink);
      transition: all 0.2s cubic-bezier(.34, 1.56, .64, 1);
    }
    .btn-submit:hover {
      transform: scale(1.02);
      box-shadow: 6px 6px 0 var(--ink);
    }
    .btn-submit:disabled {
      opacity: 0.5;
      cursor: not-allowed;
      transform: none;
    }

    .deploy-actions-row {
      display: flex;
      gap: 12px;
      margin-top: 16px;
    }
    .deploy-actions-row .btn-submit {
      flex: 2;
    }
    .btn-print-backup {
      flex: 1;
      background: #ffffff;
      color: var(--ink);
      border: 2px solid var(--ink);
      border-radius: 100px;
      padding: 16px 20px;
      font-family: inherit;
      font-size: 14px;
      font-weight: 800;
      cursor: pointer;
      display: inline-flex;
      align-items: center;
      justify-content: center;
      gap: 8px;
      box-shadow: 4px 4px 0 var(--ink);
      transition: all 0.15s ease;
      white-space: nowrap;
    }
    .btn-print-backup:hover {
      background: #faf8f0;
      box-shadow: 5px 5px 0 var(--ink);
      transform: translate(-1px, -1px);
    }
    .btn-print-backup:active {
      box-shadow: 1px 1px 0 var(--ink);
      transform: translate(1px, 1px);
    }
    @media (max-width: 640px) {
      .deploy-actions-row {
        flex-direction: column;
      }
    }

    /* Results Card */
    .result-box {
      display: none;
      margin-top: 28px;
      background: var(--bg);
      border: 2px solid var(--ink);
      border-radius: 20px;
      padding: 28px;
      box-shadow: 6px 6px 0 var(--ink);
    }

    .stream-card {
      background: #ffffff;
      border: 1.5px solid var(--ink);
      border-radius: 14px;
      padding: 18px;
      margin: 18px 0;
    }

    /* Dashboard Fleet */
    .fleet-box {
      display: none;
      background: #f7f6ed;
      border: 1.5px solid var(--ink);
      border-radius: 18px;
      padding: 20px;
    }
    .btn-google-auth-nav {
      background: #ffffff;
      border: 1.5px solid var(--ink);
      border-radius: 100px;
      padding: 7px 16px;
      font-family: inherit;
      font-size: 13px;
      font-weight: 700;
      color: var(--ink);
      display: inline-flex;
      align-items: center;
      gap: 8px;
      cursor: pointer;
      box-shadow: 2px 2px 0 var(--ink);
      transition: all 0.15s ease;
      text-decoration: none;
    }
    .btn-google-auth-nav:hover {
      background: #f7f6ed;
      box-shadow: 3px 3px 0 var(--ink);
      transform: translate(-1px, -1px);
    }
    .auth-banner {
      background: #ffffff;
      border: 1.5px solid var(--ink);
      border-radius: 18px;
      padding: 16px 20px;
      box-shadow: 4px 4px 0 var(--ink);
      font-size: 14px;
    }

    /* ---------------- PRICING & SUBSCRIPTION STYLES ---------------- */
    .pricing-section {
      background: #ffffff;
      border: 2px solid var(--ink);
      border-radius: 20px;
      padding: 24px;
      margin-bottom: 24px;
      box-shadow: 6px 6px 0 var(--ink);
    }
    .pricing-header-row {
      display: flex;
      justify-content: space-between;
      align-items: center;
      flex-wrap: wrap;
      gap: 12px;
      margin-bottom: 20px;
    }
    .currency-pill-box {
      display: inline-flex;
      background: var(--paper);
      border: 1.5px solid var(--ink);
      border-radius: 100px;
      padding: 3px;
      gap: 4px;
      box-shadow: 2px 2px 0 var(--ink);
    }
    .currency-pill-btn {
      border: none;
      background: transparent;
      padding: 6px 14px;
      font-size: 12px;
      font-weight: 800;
      font-family: inherit;
      color: var(--ink-mute);
      border-radius: 100px;
      cursor: pointer;
      transition: all 0.15s ease;
    }
    .currency-pill-btn.active {
      background: var(--ink);
      color: var(--accent);
    }
    .pricing-grid {
      display: grid;
      grid-template-columns: repeat(3, 1fr);
      gap: 16px;
    }
    @media (max-width: 820px) {
      .pricing-grid {
        grid-template-columns: 1fr;
      }
    }
    .plan-card {
      background: #faf8f0;
      border: 1.5px solid var(--border-dark);
      border-radius: 16px;
      padding: 20px 18px;
      display: flex;
      flex-direction: column;
      justify-content: space-between;
      position: relative;
      transition: all 0.2s cubic-bezier(.34, 1.56, .64, 1);
    }
    .plan-card:hover {
      border-color: var(--ink);
      transform: translateY(-2px);
    }
    .plan-card.popular {
      background: #ffffff;
      border: 2px solid var(--ink);
      box-shadow: 5px 5px 0 var(--ink);
    }
    .plan-badge {
      position: absolute;
      top: -11px;
      right: 14px;
      background: var(--bg);
      color: var(--ink);
      border: 1.5px solid var(--ink);
      font-family: 'Geist Mono', monospace;
      font-size: 10px;
      font-weight: 800;
      padding: 2px 8px;
      border-radius: 100px;
      box-shadow: 1px 1px 0 var(--ink);
    }
    .plan-badge-soon {
      background: #f1f5f9;
      color: #64748b;
      border: 1.5px solid #cbd5e1;
      box-shadow: none;
    }
    .plan-name {
      font-size: 13px;
      font-weight: 800;
      text-transform: uppercase;
      letter-spacing: 0.05em;
      color: var(--ink-soft);
      margin-bottom: 6px;
    }
    .plan-price-wrap {
      display: flex;
      align-items: baseline;
      gap: 4px;
      margin-bottom: 12px;
    }
    .plan-price {
      font-size: 32px;
      font-weight: 800;
      letter-spacing: -0.03em;
      color: var(--ink);
      line-height: 1;
    }
    .plan-duration {
      font-size: 12px;
      color: var(--ink-mute);
      font-family: 'Geist Mono', monospace;
    }
    .plan-features {
      list-style: none;
      padding: 0;
      margin: 0 0 18px 0;
      font-size: 12px;
      color: var(--ink-soft);
      line-height: 1.5;
    }
    .plan-features li {
      display: flex;
      align-items: center;
      gap: 6px;
      margin-bottom: 5px;
    }
    .btn-plan {
      width: 100%;
      border: 2px solid var(--ink);
      background: #ffffff;
      color: var(--ink);
      font-weight: 800;
      font-size: 13px;
      font-family: inherit;
      padding: 12px 14px;
      border-radius: 12px;
      cursor: pointer;
      box-shadow: 3px 3px 0 var(--ink);
      transition: all 0.15s ease;
      text-align: center;
      display: block;
    }
    .btn-plan:hover {
      background: var(--bg);
      transform: translate(-1px, -1px);
      box-shadow: 4px 4px 0 var(--ink);
    }
    .btn-plan.popular {
      background: var(--ink);
      color: var(--accent);
    }
    .btn-plan.popular:hover {
      background: #252520;
    }
    .btn-plan:disabled {
      opacity: 0.55;
      cursor: not-allowed;
      background: #f1f5f9;
      color: #94a3b8;
      box-shadow: none;
      border-color: #cbd5e1;
      transform: none;
    }
    .payment-notice-bar {
      margin-top: 18px;
      padding: 12px 16px;
      background: #f7f6ed;
      border: 1.5px solid var(--border-dark);
      border-radius: 12px;
      font-size: 12px;
      font-family: 'Geist Mono', monospace;
      color: var(--ink-soft);
      display: flex;
      align-items: center;
      justify-content: space-between;
      flex-wrap: wrap;
      gap: 8px;
    }
    .nav-ig-pill {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      padding: 6px 12px;
      border-radius: 100px;
      background: #ffffff;
      border: 1.5px solid var(--ink);
      font-size: 12px;
      font-weight: 700;
      color: var(--ink);
      text-decoration: none;
      box-shadow: 2px 2px 0 var(--ink);
      transition: all 0.15s ease;
    }
    .nav-ig-pill:hover {
      background: var(--bg);
      transform: translate(-1px, -1px);
      box-shadow: 3px 3px 0 var(--ink);
    }
    .hr-gold-banner {
      margin-top: 18px;
      background: #ffffff;
      border: 2px solid var(--ink);
      border-radius: 16px;
      padding: 18px 22px;
      box-shadow: 4px 4px 0 var(--ink);
      display: flex;
      align-items: center;
      gap: 18px;
      flex-wrap: wrap;
    }
    .hr-gold-banner-badge {
      width: 48px;
      height: 48px;
      border-radius: 12px;
      background: var(--accent);
      border: 1.5px solid var(--ink);
      display: flex;
      align-items: center;
      justify-content: center;
      box-shadow: 2px 2px 0 var(--ink);
      flex-shrink: 0;
    }

    /* Lock Banners & Form States */
    .deploy-locked-banner {
      background: #fef3c7;
      border: 2px solid #d97706;
      color: #92400e;
      border-radius: 14px;
      padding: 16px 20px;
      margin-bottom: 24px;
      font-size: 14px;
      font-weight: 700;
      display: flex;
      align-items: center;
      justify-content: space-between;
      box-shadow: 4px 4px 0 #d97706;
    }
    .deploy-active-banner {
      background: #ecfdf5;
      border: 2px solid #059669;
      color: #065f46;
      border-radius: 14px;
      padding: 14px 20px;
      margin-bottom: 24px;
      font-size: 13px;
      font-weight: 700;
      display: flex;
      align-items: center;
      justify-content: space-between;
      box-shadow: 4px 4px 0 #059669;
    }
    .form-locked-state {
      opacity: 0.5;
      pointer-events: none;
      filter: grayscale(0.2);
      user-select: none;
    }

    /* ---------------- RIGHT SIDEBAR STYLES ---------------- */
    .deploy-sidebar {
      display: flex;
      flex-direction: column;
      gap: 20px;
      position: sticky;
      top: 24px;
    }
    .sidebar-card {
      background: #ffffff;
      border: 2px solid var(--ink);
      border-radius: 20px;
      padding: 20px;
      box-shadow: 4px 4px 0 var(--ink);
    }
    .sidebar-card-header {
      display: flex;
      justify-content: space-between;
      align-items: center;
      margin-bottom: 14px;
      padding-bottom: 10px;
      border-bottom: 1px dashed var(--border);
    }
    .sidebar-card-title {
      font-size: 14px;
      font-weight: 800;
      color: var(--ink);
      display: flex;
      align-items: center;
      gap: 8px;
    }
    .btn-sidebar-refresh {
      background: var(--bg);
      border: 1px solid var(--ink);
      border-radius: 6px;
      font-family: 'Geist Mono', monospace;
      font-size: 11px;
      font-weight: 700;
      padding: 4px 8px;
      cursor: pointer;
      color: var(--ink);
    }
    .btn-sidebar-refresh:hover { background: #ffffff; }
    .btn-sidebar-sync {
      background: var(--ink);
      color: var(--accent);
      border: none;
      border-radius: 6px;
      font-family: 'Geist Mono', monospace;
      font-size: 11px;
      font-weight: 700;
      padding: 6px 12px;
      cursor: pointer;
    }
    .btn-sidebar-sync:hover { opacity: 0.9; }

    .btn-preset-pill {
      background: #ffffff;
      border: 1.5px solid var(--ink);
      border-radius: 8px;
      font-size: 11px;
      font-weight: 700;
      color: var(--ink);
      padding: 7px 10px;
      cursor: pointer;
      text-align: left;
      transition: all 0.15s ease;
      box-shadow: 2px 2px 0 var(--ink);
      display: flex;
      align-items: center;
      gap: 6px;
    }
    .btn-preset-pill:hover {
      background: #fdfcf7;
      transform: translate(-1px, -1px);
      box-shadow: 3px 3px 0 var(--ink);
    }
    .btn-preset-pill:active {
      transform: translate(1px, 1px);
      box-shadow: 0 0 0 var(--ink);
    }

    /* Pulsing Status Dot */
    .status-dot {
      width: 10px;
      height: 10px;
      border-radius: 50%;
      background: #27ae60;
      display: inline-block;
      box-shadow: 0 0 0 0 rgba(39, 174, 96, 0.7);
      animation: pulse-green 2s infinite;
    }
    @keyframes pulse-green {
      0% { transform: scale(0.95); box-shadow: 0 0 0 0 rgba(39, 174, 96, 0.7); }
      70% { transform: scale(1); box-shadow: 0 0 0 6px rgba(39, 174, 96, 0); }
      100% { transform: scale(0.95); box-shadow: 0 0 0 0 rgba(39, 174, 96, 0); }
    }
    .status-dot.offline {
      background: #95a5a6;
      animation: none;
      box-shadow: none;
    }
    .status-dot.checking {
      background: #f39c12;
      animation: pulse-yellow 1.5s infinite;
    }
    @keyframes pulse-yellow {
      0% { transform: scale(0.95); box-shadow: 0 0 0 0 rgba(243, 156, 18, 0.7); }
      70% { transform: scale(1); box-shadow: 0 0 0 6px rgba(243, 156, 18, 0); }
      100% { transform: scale(0.95); box-shadow: 0 0 0 0 rgba(243, 156, 18, 0); }
    }

    /* Quick Links */
    .quick-links-list {
      display: flex;
      flex-direction: column;
      gap: 8px;
    }
    .quick-link-item {
      display: flex;
      align-items: center;
      gap: 12px;
      padding: 9px 12px;
      border: 1px solid var(--border-dark);
      border-radius: 12px;
      background: #faf8f0;
      color: var(--ink);
      text-decoration: none;
      transition: all 0.15s ease;
    }
    .quick-link-item:hover {
      background: #ffffff;
      border-color: var(--ink);
      transform: translateX(2px);
    }
    .quick-link-icon {
      width: 28px;
      height: 28px;
      border-radius: 8px;
      background: var(--bg);
      border: 1px solid var(--ink);
      display: flex;
      align-items: center;
      justify-content: center;
      flex-shrink: 0;
    }
    .quick-link-content {
      flex: 1;
      min-width: 0;
    }
    .quick-link-name {
      font-size: 13px;
      font-weight: 700;
      color: var(--ink);
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
    }
    .quick-link-sub {
      font-size: 10px;
      color: var(--ink-mute);
    }
    .quick-link-arrow {
      font-family: 'Geist Mono', monospace;
      font-size: 12px;
      font-weight: 700;
      color: var(--ink-mute);
    }


    /* Auth Gate Screen */
    @keyframes spin { to { transform: rotate(360deg); } }
    .auth-gate-card {
      background: #ffffff;
      border: 2px solid var(--ink);
      border-radius: 24px;
      padding: clamp(24px, 5vw, 40px);
      box-shadow: 6px 6px 0 var(--ink);
    }
    .btn-gate-google {
      width: 100%;
      background: #ffffff;
      color: var(--ink);
      border: 2px solid var(--ink);
      border-radius: 14px;
      padding: 13px 20px;
      font-size: 15px;
      font-weight: 700;
      font-family: inherit;
      display: inline-flex;
      align-items: center;
      justify-content: center;
      gap: 12px;
      cursor: pointer;
      box-shadow: 3px 3px 0 var(--ink);
      transition: all 0.15s ease;
    }
    .btn-gate-google:hover {
      transform: translate(-1px, -1px);
      box-shadow: 4px 4px 0 var(--ink);
      background: #fdfdfc;
    }
    .btn-gate-google:active {
      transform: translate(2px, 2px);
      box-shadow: 1px 1px 0 var(--ink);
    }
    .gate-divider {
      display: flex;
      align-items: center;
      margin: 22px 0 18px;
      color: var(--ink-mute);
      font-size: 12px;
      font-family: 'Geist Mono', monospace;
    }
    .gate-divider::before, .gate-divider::after {
      content: "";
      flex: 1;
      height: 1px;
      background: var(--border-dark);
    }
    .gate-divider span {
      padding: 0 12px;
    }
    .gate-tabs {
      display: flex;
      background: var(--paper);
      border: 1.5px solid var(--border-dark);
      border-radius: 12px;
      padding: 4px;
      margin-bottom: 20px;
      gap: 4px;
    }
    .gate-tab {
      flex: 1;
      border: none;
      background: transparent;
      padding: 9px 12px;
      font-size: 13px;
      font-weight: 700;
      font-family: inherit;
      color: var(--ink-mute);
      border-radius: 8px;
      cursor: pointer;
      transition: all 0.15s ease;
    }
    .gate-tab.active {
      background: #ffffff;
      color: var(--ink);
      border: 1.5px solid var(--ink);
      box-shadow: 2px 2px 0 var(--ink);
    }
    .gate-label {
      display: block;
      font-size: 13px;
      font-weight: 700;
      margin-bottom: 6px;
      color: var(--ink);
    }
    .gate-back-link {
      font-family: 'Geist Mono', monospace;
      font-size: 12px;
      font-weight: 700;
      color: var(--ink-soft);
      text-decoration: none;
    }
    .gate-back-link:hover {
      color: var(--ink);
      text-decoration: underline;
    }

    /* Cheat Sheet Commands */
    .cmd-row {
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 8px;
      padding: 5px 0;
      border-bottom: 1px dashed var(--border);
    }
    .cmd-row:last-child {
      border-bottom: none;
    }
    .cmd-row code {
      background: var(--bg);
      border: 1px solid var(--ink);
      border-radius: 4px;
      padding: 1px 6px;
      font-family: 'Geist Mono', monospace;
      font-size: 11px;
      font-weight: 700;
      color: var(--ink);
    }
    .cmd-row span {
      font-size: 11px;
      color: var(--ink-soft);
      text-align: right;
    }
  </style>
</head>
<body>

  <header class="deploy-nav">
    <a href="/" class="brand-link">zevray<span>*</span></a>
    <div style="display: flex; gap: 14px; align-items: center;">
      <a href="/" class="back-link">&larr; Home</a>
      <a href="https://www.instagram.com/shuvodipray99/" target="_blank" class="nav-ig-pill" title="Follow @shuvodipray99 on Instagram">
        <svg width="13" height="13" viewBox="0 0 24 24" fill="currentColor"><path d="M12 2.163c3.204 0 3.584.012 4.85.07 3.252.148 4.771 1.691 4.919 4.919.058 1.265.069 1.645.069 4.849 0 3.205-.012 3.584-.069 4.849-.149 3.225-1.664 4.771-4.919 4.919-1.266.058-1.644.07-4.85.07-3.204 0-3.584-.012-4.849-.07-3.26-.149-4.771-1.699-4.919-4.92-.058-1.265-.07-1.644-.07-4.849 0-3.204.013-3.583.07-4.849.149-3.227 1.664-4.771 4.919-4.919 1.266-.057 1.645-.069 4.849-.069zm0-2.163c-3.259 0-3.667.014-4.947.072-4.358.2-6.78 2.618-6.98 6.98-.059 1.281-.073 1.689-.073 4.948 0 3.259.014 3.668.072 4.948.2 4.358 2.618 6.78 6.98 6.98 1.281.058 1.689.072 4.948.072 3.259 0 3.668-.014 4.948-.072 4.354-.2 6.782-2.618 6.979-6.98.059-1.28.073-1.689.073-4.948 0-3.259-.014-3.667-.072-4.947-.196-4.354-2.617-6.78-6.979-6.98-1.281-.059-1.69-.073-4.949-.073zm0 5.838c-3.403 0-6.162 2.759-6.162 6.162s2.759 6.163 6.162 6.163 6.162-2.759 6.162-6.163c0-3.403-2.759-6.162-6.162-6.162zm0 10.162c-2.209 0-4-1.79-4-4 0-2.209 1.791-4 4-4s4 1.791 4 4c0 2.21-1.791 4-4 4zm6.406-11.845c-.796 0-1.441.645-1.441 1.44s.645 1.44 1.441 1.44c.795 0 1.439-.645 1.439-1.44s-.644-1.44-1.439-1.44z"/></svg>
        <span>@shuvodipray99</span>
      </a>
      
      <!-- Logged Out Google Auth Button in Nav -->
      <button type="button" class="btn-google-auth-nav" id="nav-login-google-btn" onclick="signInWithGoogle()" style="display:none;">
        <svg width="15" height="15" viewBox="0 0 24 24">
          <path fill="#4285F4" d="M22.56 12.25c0-.78-.07-1.53-.2-2.25H12v4.26h5.92c-.26 1.37-1.04 2.53-2.21 3.31v2.77h3.57c2.08-1.92 3.28-4.74 3.28-8.09z"/>
          <path fill="#34A853" d="M12 23c2.97 0 5.46-.98 7.28-2.66l-3.57-2.77c-.98.66-2.23 1.06-3.71 1.06-2.86 0-5.29-1.93-6.16-4.53H2.18v2.84C3.99 20.53 7.7 23 12 23z"/>
          <path fill="#FBBC05" d="M5.84 14.09c-.22-.66-.35-1.36-.35-2.09s.13-1.43.35-2.09V7.06H2.18C1.43 8.55 1 10.22 1 12s.43 3.45 1.18 4.94l2.85-2.22.81-.63z"/>
          <path fill="#EA4335" d="M12 5.38c1.62 0 3.06.56 4.21 1.64l3.15-3.15C17.45 2.09 14.97 1 12 1 7.7 1 3.99 3.47 2.18 7.06l3.66 2.84c.87-2.6 3.3-4.52 6.16-4.52z"/>
        </svg>
        <span>Sign In with Google</span>
      </button>

      <!-- Logged In User Pill -->
      <div id="nav-user-badge" style="display:none; align-items:center; gap:8px; background:#fff; border:1.5px solid var(--ink); border-radius:100px; padding:4px 12px 4px 6px;">
        <img id="nav-user-avatar" src="" alt="" style="width:22px; height:22px; border-radius:50%; display:none; object-fit:cover;">
        <span id="nav-user-label" style="font-family:'Geist Mono',monospace; font-size:12px; font-weight:700;"></span>
        <button onclick="handleSignOut()" title="Sign Out" style="background:none; border:none; color:var(--ink-mute); cursor:pointer; font-size:11px; font-weight:700; padding-left:4px;">(Sign Out)</button>
      </div>
    </div>
  </header>

  <main style="max-width: 1160px; margin: 0 auto; width: 100%; padding: 0 16px;">
    <!-- 1. Checking Session Skeleton / Spinner -->
    <div id="deploy-auth-loading" style="max-width:480px; margin:70px auto; text-align:center; font-family:'Geist Mono',monospace; font-size:13px; font-weight:700; color:var(--ink-mute);">
      <div style="display:inline-block; width:26px; height:26px; border:3px solid var(--ink); border-top-color:transparent; border-radius:50%; animation:spin 0.8s linear infinite; margin-bottom:12px;"></div>
      <div>Verifying account credentials...</div>
    </div>

    <!-- 2. Auth Gate Screen (Deploy page only accessible after login/signup) -->
    <div id="deploy-auth-gate" style="display:none; max-width:480px; margin:40px auto 60px; width:100%;">
      <div class="auth-gate-card">
        <div class="kicker" style="text-align:center;">( MEMBER ACCESS ONLY )</div>
        <h1 style="font-size:32px; font-weight:800; text-align:center; letter-spacing:-0.03em; line-height:1.1; margin-bottom:8px;">Sign In to Deploy</h1>
        <p style="font-size:14px; color:var(--ink-soft); text-align:center; line-height:1.5; margin-bottom:24px;">
          Connect your account to access the 60-second Highrise DJ bot studio, cloud jukebox, and persistent configurations.
        </p>

        <!-- Google OAuth Button -->
        <button type="button" class="btn-gate-google" onclick="signInWithGoogle()">
          <svg width="18" height="18" viewBox="0 0 24 24">
            <path fill="#4285F4" d="M22.56 12.25c0-.78-.07-1.53-.2-2.25H12v4.26h5.92c-.26 1.37-1.04 2.53-2.21 3.31v2.77h3.57c2.08-1.92 3.28-4.74 3.28-8.09z"/>
            <path fill="#34A853" d="M12 23c2.97 0 5.46-.98 7.28-2.66l-3.57-2.77c-.98.66-2.23 1.06-3.71 1.06-2.86 0-5.29-1.93-6.16-4.53H2.18v2.84C3.99 20.53 7.7 23 12 23z"/>
            <path fill="#FBBC05" d="M5.84 14.09c-.22-.66-.35-1.36-.35-2.09s.13-1.43.35-2.09V7.06H2.18C1.43 8.55 1 10.22 1 12s.43 3.45 1.18 4.94l2.85-2.22.81-.63z"/>
            <path fill="#EA4335" d="M12 5.38c1.62 0 3.06.56 4.21 1.64l3.15-3.15C17.45 2.09 14.97 1 12 1 7.7 1 3.99 3.47 2.18 7.06l3.66 2.84c.87-2.6 3.3-4.52 6.16-4.52z"/>
          </svg>
          <span>Continue with Google</span>
        </button>

        <div class="gate-divider">
          <span>or sign in with email</span>
        </div>

        <!-- Auth Tabs: Sign In / Create Account -->
        <div class="gate-tabs">
          <button type="button" id="gate-tab-login" class="gate-tab active" onclick="setGateTab('login')">Sign In</button>
          <button type="button" id="gate-tab-signup" class="gate-tab" onclick="setGateTab('signup')">Create Account</button>
        </div>

        <form id="gate-auth-form" onsubmit="handleGateAuth(event)">
          <div style="margin-bottom:14px;">
            <label class="gate-label" for="gate-email">Email Address</label>
            <input type="email" id="gate-email" class="app-input" placeholder="you@domain.com" required autocomplete="email">
          </div>

          <div style="margin-bottom:14px;">
            <div style="display:flex; justify-content:space-between; align-items:baseline;">
              <label class="gate-label" for="gate-password">Password</label>
            </div>
            <div class="input-box">
              <input type="password" id="gate-password" class="app-input" placeholder="••••••••" required autocomplete="current-password">
              <button type="button" class="btn-reveal" onclick="toggleVisibility('gate-password', this)" aria-label="Toggle password visibility">
                <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M2 12s3-7 10-7 10 7 10 7-3 7-10 7-10-7-10-7Z"/><circle cx="12" cy="12" r="3"/></svg>
              </button>
            </div>
          </div>

          <!-- Sign Up Only: Highrise Username -->
          <div id="gate-signup-extra" style="display:none; margin-bottom:16px;">
            <label class="gate-label" for="gate-hr-user">Highrise Username (Optional)</label>
            <input type="text" id="gate-hr-user" class="app-input" placeholder="e.g. shuvodip">
          </div>

          <!-- Error Alert -->
          <div id="gate-auth-err" style="display:none; background:#fee2e2; border:1.5px solid var(--ink); border-radius:10px; padding:10px 14px; font-size:12px; font-weight:600; color:#b91c1c; margin-bottom:16px;"></div>

          <button type="submit" id="btn-gate-submit" class="btn-submit" style="width:100%; padding:14px; font-size:15px;">
            <span id="gate-btn-txt">Sign In & Access Studio &rarr;</span>
          </button>
        </form>

        <div style="text-align:center; margin-top:20px;">
          <a href="/" class="gate-back-link">&larr; Return to Overview</a>
        </div>
      </div>
    </div>

    <!-- 3. The Protected 2-Column Responsive Dashboard Layout (Only visible after login/signup) -->
    <div class="deploy-grid-layout" id="deploy-grid-layout" style="display:none;">
      <!-- Main Column: Deploy Form & Results -->
      <div class="deploy-main-col">
        <!-- Active Fleet if Logged In -->
        <div class="fleet-box" id="user-fleet-box">
          <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:12px;">
            <span style="font-weight:800; font-size:16px;">Your Active Highrise Bot Fleet</span>
            <button class="btn-reveal" onclick="loadUserBots()" style="font-family:'Geist Mono',monospace; font-size:12px; font-weight:700; color:var(--ink);">Refresh Fleet</button>
          </div>
          <div id="fleet-list">Loading bots...</div>
        </div>

        <!-- Pricing & Subscription Section -->
        <div class="pricing-section" id="pricing-plans-section">
          <div class="pricing-header-row">
            <div>
              <div class="kicker" style="margin-bottom:4px;">( 24/7 BOT HOSTING PLANS )</div>
              <h2 style="font-size:24px; font-weight:800; letter-spacing:-0.02em; margin:0;">Choose Your Hosting Access</h2>
              <div style="font-size:13px; color:var(--ink-mute); margin-top:4px;">
                One-time purchase &bull; Non-recurring manual renewal &bull; Extend anytime
              </div>
            </div>

            <!-- Currency Switcher Pill -->
            <div class="currency-pill-box">
              <button type="button" id="curr-inr-btn" class="currency-pill-btn active" onclick="setCurrency('INR')">🇮🇳 INR (₹)</button>
              <button type="button" id="curr-usd-btn" class="currency-pill-btn" onclick="setCurrency('USD')">🌐 USD ($)</button>
              <button type="button" id="curr-hrg-btn" class="currency-pill-btn" onclick="setCurrency('HRG')">🪙 HR Gold</button>
            </div>
          </div>

          <!-- 3 Plan Cards Grid -->
          <div class="pricing-grid">
            <!-- 1. Weekly Plan -->
            <div class="plan-card">
              <div>
                <div class="plan-name">Weekly Access</div>
                <div class="plan-price-wrap">
                  <span class="plan-price" id="price-weekly-val">₹78</span>
                  <span class="plan-duration">/ 7 days</span>
                </div>
                <ul class="plan-features">
                  <li><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="#27ae60" stroke-width="3"><polyline points="20 6 9 17 4 12"/></svg> 24/7 Cloud Bot on Render</li>
                  <li><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="#27ae60" stroke-width="3"><polyline points="20 6 9 17 4 12"/></svg> In-Room MP3 Radio Stream</li>
                  <li><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="#27ae60" stroke-width="3"><polyline points="20 6 9 17 4 12"/></svg> 68+ Highrise Emote Loops</li>
                  <li><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="#27ae60" stroke-width="3"><polyline points="20 6 9 17 4 12"/></svg> Multi-Floor Teleports</li>
                </ul>
              </div>
              <button type="button" id="btn-plan-weekly" class="btn-plan" onclick="startPayment('weekly')">
                Get 7 Days Access &rarr;
              </button>
            </div>

            <!-- 2. Monthly Plan (Featured Popular) -->
            <div class="plan-card popular">
              <div class="plan-badge">MOST POPULAR</div>
              <div>
                <div class="plan-name">Monthly Access</div>
                <div class="plan-price-wrap">
                  <span class="plan-price" id="price-monthly-val">₹479</span>
                  <span class="plan-duration">/ 30 days</span>
                </div>
                <ul class="plan-features">
                  <li><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="#27ae60" stroke-width="3"><polyline points="20 6 9 17 4 12"/></svg> <b>Everything in Weekly</b></li>
                  <li><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="#27ae60" stroke-width="3"><polyline points="20 6 9 17 4 12"/></svg> Full 30-Day Uninterrupted Uptime</li>
                  <li><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="#27ae60" stroke-width="3"><polyline points="20 6 9 17 4 12"/></svg> Master Keep-Alive Priority Pings</li>
                  <li><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="#27ae60" stroke-width="3"><polyline points="20 6 9 17 4 12"/></svg> Persistent Outfit & Position Sync</li>
                </ul>
              </div>
              <button type="button" id="btn-plan-monthly" class="btn-plan popular" onclick="startPayment('monthly')">
                Get 30 Days Access &rarr;
              </button>
            </div>

            <!-- 3. Annual Plan (Coming Soon) -->
            <div class="plan-card">
              <div class="plan-badge plan-badge-soon">COMING SOON</div>
              <div>
                <div class="plan-name" style="color:#64748b;">Annual Pass</div>
                <div class="plan-price-wrap">
                  <span class="plan-price" style="font-size:22px; color:#64748b;">Coming Soon</span>
                  <span class="plan-duration">/ 365 days</span>
                </div>
                <ul class="plan-features" style="color:#64748b;">
                  <li><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="#94a3b8" stroke-width="2"><circle cx="12" cy="12" r="10"/><line x1="12" y1="8" x2="12" y2="12"/><line x1="12" y1="16" x2="12.01" y2="16"/></svg> Best Value Yearly Rate</li>
                  <li><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="#94a3b8" stroke-width="2"><circle cx="12" cy="12" r="10"/><line x1="12" y1="8" x2="12" y2="12"/><line x1="12" y1="16" x2="12.01" y2="16"/></svg> VIP Lounge Custom Themes</li>
                  <li><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="#94a3b8" stroke-width="2"><circle cx="12" cy="12" r="10"/><line x1="12" y1="8" x2="12" y2="12"/><line x1="12" y1="16" x2="12.01" y2="16"/></svg> Dedicated Stream Transcoder</li>
                </ul>
              </div>
              <button type="button" class="btn-plan" disabled>
                Coming Soon
              </button>
            </div>
          </div>

          <!-- Payment Method Notice -->
          <div class="payment-notice-bar" id="payment-notice-bar">
            <span id="payment-method-notice">⚡ <b>Razorpay:</b> UPI (GPay, PhonePe, Paytm), All Cards, Netbanking & Wallets</span>
            <span style="font-weight:700;">🔒 Instant Activation &bull; Zero Recurring Fees</span>
          </div>

          <!-- Permanent Highrise Gold Callout Banner -->
          <div class="hr-gold-banner">
            <div class="hr-gold-banner-badge">
              <span style="font-size:28px;">🪙</span>
            </div>
            <div style="flex:1;">
              <div style="font-weight:800; font-size:15px; margin-bottom:2px; display:flex; align-items:center; gap:8px;">
                Pay with Highrise Gold
                <span style="background:var(--accent); font-size:10px; font-weight:800; padding:1px 7px; border-radius:100px; border:1px solid var(--ink);">IN-GAME</span>
              </div>
              <div style="font-size:13px; color:var(--ink-soft); line-height:1.45;">
                Hosting is available in Highrise Gold: <b>Weekly = 400 Gold</b> &bull; <b>Monthly = 1,000 Gold</b>.<br>
                Say contact <b>@shuvodip</b> on HR or DM on Instagram <a href="https://www.instagram.com/shuvodipray99/" target="_blank" style="color:var(--ink); font-weight:800; text-decoration:underline;">@shuvodipray99</a> for instant activation!
              </div>
            </div>
            <button type="button" onclick="openGoldModal('weekly', 400)" class="btn-sidebar-sync" style="background:var(--ink); color:var(--accent); padding:10px 18px; font-size:13px; border-radius:100px; cursor:pointer;">
              Pay via Gold &rarr;
            </button>
          </div>
        </div>

        <!-- The 60-Second Setup Form Card -->
        <div class="deploy-container">
          <div class="kicker">( 60-Second Cloud Deployer )</div>
          <h1 class="deploy-h1">Configure & Launch Your Bot</h1>
          <p class="deploy-sub">
            Follow each step below. Your bot container will be created on your Render account and will connect to your room automatically.
          </p>

          <!-- Subscription State Banners -->
          <div id="sub-locked-banner" class="deploy-locked-banner" style="display:flex;">
            <div style="display:flex; align-items:center; gap:10px;">
              <span style="font-size:20px;">🔒</span>
              <div>
                <div><b>Active Hosting Subscription Required</b></div>
                <div style="font-size:12px; font-weight:500; opacity:0.9;">Choose a weekly (₹78 / $1.30) or monthly (₹479 / $5.70) plan above to unlock deployment.</div>
              </div>
            </div>
            <button type="button" onclick="scrollToPricing()" class="btn-plan popular" style="width:auto; padding:8px 16px; font-size:12px;">Choose Plan &uarr;</button>
          </div>

          <div id="sub-active-banner" class="deploy-active-banner" style="display:none;">
            <div style="display:flex; align-items:center; gap:10px;">
              <span style="font-size:20px;">✓</span>
              <div>
                <div><b>Active Subscription: <span id="sub-active-tier">PRO PLAN</span></b></div>
                <div style="font-size:12px; font-weight:500; opacity:0.9;">Expires in <span id="sub-active-days">--</span>. Bot is unlocked for hosting.</div>
              </div>
            </div>
            <button type="button" onclick="scrollToPricing()" class="btn-sidebar-sync" style="padding:6px 14px; font-size:11px;">Extend / Renew</button>
          </div>

          <form id="deploy-form" class="form-locked-state">
            <!-- Step 1: Highrise Token -->
            <div class="form-step">
              <div class="step-header">
                <span class="step-title">1. Highrise Bot API Token</span>
                <span class="badge-req">Required</span>
              </div>
              <div class="input-box">
                <input type="password" id="highrise-token" class="app-input" placeholder="e.g. 20d06551e88098d0b7c6..." required autocomplete="off">
                <button type="button" class="btn-reveal" onclick="toggleVisibility('highrise-token', this)" aria-label="Toggle token visibility">
                  <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M2 12s3-7 10-7 10 7 10 7-3 7-10 7-10-7-10-7Z"/><circle cx="12" cy="12" r="3"/></svg>
                </button>
              </div>
              <div class="tutorial-card">
                <div class="tutorial-heading">How to get your Bot Token:</div>
                <div class="tutorial-desc">
                  1. Sign in to <a href="https://create.highrise.game" target="_blank">create.highrise.game</a> &rarr; <b>Bots & API Keys</b>.<br>
                  2. Click <b>Create Bot</b>, give it a name, and copy the 64-character token.<br>
                  <span class="code-sample">Example: 20d06551e88098d0b7c6a084de450abf...</span>
                </div>
              </div>
            </div>

            <!-- Step 2: Room ID or URL -->
            <div class="form-step">
              <div class="step-header">
                <span class="step-title">2. Highrise Room ID or Share Link</span>
                <span class="badge-req">Required</span>
              </div>
              <div class="input-box">
                <input type="text" id="room-id" class="app-input" placeholder="e.g. 64005ecfb3d3644258e0040e or room link" required>
              </div>
              <div class="tutorial-card">
                <div class="tutorial-heading">How to find your Room ID:</div>
                <div class="tutorial-desc">
                  Open your room in Highrise &rarr; tap the share icon &rarr; tap <b>Copy Link</b>.<br>
                  You can paste the full link directly or just the 24-character ID at the end.<br>
                  <span class="code-sample">Example: https://highrise.game/room/64005ecfb3d3644258e0040e</span>
                </div>
              </div>
            </div>

            <!-- Step 3: Room Owner -->
            <div class="form-step">
              <div class="step-header">
                <span class="step-title">3. Room Owner Username</span>
                <span class="badge-req">Required</span>
              </div>
              <div class="input-box">
                <input type="text" id="room-owner" class="app-input" placeholder="e.g. subhadipray99 (without @)" required>
              </div>
              <div class="tutorial-card">
                <div class="tutorial-heading">Who has admin rights:</div>
                <div class="tutorial-desc">
                  This user receives full owner commands (<code>!setpos</code>, <code>!setfloor</code>, <code>!fit</code>, <code>!copyfit</code>, <code>!top</code>).
                </div>
              </div>
            </div>

            <!-- Step 4: Room Title -->
            <div class="form-step">
              <div class="step-header">
                <span class="step-title">4. Room Title / Bot Display Name</span>
                <span class="badge-opt">Optional</span>
              </div>
              <div class="input-box">
                <input type="text" id="room-title" class="app-input" placeholder="e.g. The Neon Lounge">
              </div>
              <div class="tutorial-card">
                <div class="tutorial-desc">
                  Shown in chat greetings when players walk in: <i>"Welcome @guest to The Neon Lounge!"</i>
                </div>
              </div>
            </div>

            <!-- Step 5: Render API Key -->
            <div class="form-step">
              <div class="step-header">
                <span class="step-title">5. Render API Key</span>
                <span class="badge-req">Required for Cloud Hosting</span>
              </div>
              <div class="input-box">
                <input type="password" id="render-key" class="app-input" placeholder="e.g. rnd_a8f92b7c6..." required autocomplete="off">
                <button type="button" class="btn-reveal" onclick="toggleVisibility('render-key', this)" aria-label="Toggle Render key visibility">
                  <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M2 12s3-7 10-7 10 7 10 7-3 7-10 7-10-7-10-7Z"/><circle cx="12" cy="12" r="3"/></svg>
                </button>
              </div>
              <div class="tutorial-card">
                <div class="tutorial-heading">How to get your free Render API Key:</div>
                <div class="tutorial-desc">
                  1. Go to <a href="https://dashboard.render.com" target="_blank">dashboard.render.com</a> &rarr; Profile (bottom left) &rarr; <b>Account Settings</b>.<br>
                  2. Scroll down to <b>API Keys</b> &rarr; click <b>Create API Key</b>.<br>
                  3. Paste the key here. It will deploy your container under Render's 100% free web service tier.
                </div>
              </div>
            </div>

            <!-- Step 6: Cron-Job.org API Key -->
            <div class="form-step">
              <div class="step-header">
                <span class="step-title">6. Cron-Job.org API Key</span>
                <span class="badge-opt">Optional &bull; Autonomous Keep-Alive</span>
              </div>
              <div class="input-box">
                <input type="password" id="cron-key" class="app-input" placeholder="Optional: e.g. cj_928172..." autocomplete="off">
                <button type="button" class="btn-reveal" onclick="toggleVisibility('cron-key', this)" aria-label="Toggle cron key visibility">
                  <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M2 12s3-7 10-7 10 7 10 7-3 7-10 7-10-7-10-7Z"/><circle cx="12" cy="12" r="3"/></svg>
                </button>
              </div>
              <div class="tutorial-card">
                <div class="tutorial-heading">Keep-Alive Network:</div>
                <div class="tutorial-desc">
                  Leave this blank! Our Master Keep-Alive network automatically enrolls your bot and pings it every 10 minutes so Render never sleeps.
                </div>
              </div>
            </div>

            <!-- Cloud Database Sync Toggle -->
            <div class="pref-row" style="background:#f7f6ed; border:1.5px solid var(--border-dark); border-radius:14px; padding:16px;">
              <div>
                <div style="font-size:14px; font-weight:700; display:flex; align-items:center; gap:8px;">
                  <span>Save & sync credentials to Cloud Database</span>
                  <span style="font-family:'Geist Mono',monospace; font-size:10px; font-weight:700; background:var(--ink); color:var(--accent); padding:2px 6px; border-radius:4px;">CLOUD SYNC</span>
                </div>
                <div style="font-size:12px; color:var(--ink-mute); margin-top:2px;">
                  Saves to your user account so your credentials and room settings persist across all your devices.
                </div>
              </div>
              <div style="display:flex; align-items:center; gap:10px;">
                <button type="button" onclick="saveConfigToDb()" class="btn-sidebar-sync" style="padding:6px 12px; font-size:11px;">Save Now</button>
                <label class="switch">
                  <input type="checkbox" id="save-db-pref" checked>
                  <span class="slider"></span>
                </label>
              </div>
            </div>

            <div class="deploy-actions-row">
              <button type="submit" id="btn-submit-deploy" class="btn-submit">
                <span id="submit-text">Deploy 24/7 Bot to Render &rarr;</span>
              </button>
              <button type="button" class="btn-print-backup" onclick="printCredentialsBackup()" title="Print and save a backup of all input field details with date">
                <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polyline points="6 9 6 2 18 2 18 9"/><path d="M6 18H4a2 2 0 0 1-2-2v-5a2 2 0 0 1 2-2h16a2 2 0 0 1 2 2v5a2 2 0 0 1-2 2h-2"/><rect x="6" y="14" width="12" height="8"/></svg>
                <span>Print / Save Backup</span>
              </button>
            </div>
          </form>

          <!-- Status Alerts -->
          <div id="deploy-loading" style="display:none; margin-top:20px; font-weight:700; color:var(--ink); font-family:'Geist Mono',monospace; font-size:13px; text-align:center;">
            Connecting to Render cloud & building service container...
          </div>
          <div id="deploy-err" style="display:none; margin-top:20px; background:#fee2e2; border:1.5px solid var(--ink); border-radius:12px; padding:14px; color:#b91c1c; font-size:13px; font-weight:600;"></div>

          <!-- Result Card -->
          <div id="deploy-res" class="result-box">
            <div id="res-badge-kicker" style="font-family:'Geist Mono',monospace; font-size:12px; font-weight:700; margin-bottom:6px;">SUCCESS &bull; DEPLOYMENT INITIATED</div>
            <h2 id="res-title-h2" style="font-size:26px; font-weight:800; margin-bottom:8px;">Your Bot is Building on Render!</h2>
            <p id="res-desc-p" style="font-size:14px; color:var(--ink-soft); margin-bottom:16px;">
              Render is compiling your container. It will join your Highrise room in 60-90 seconds.
            </p>

            <!-- MP3 Stream Link -->
            <div class="stream-card">
              <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:8px;">
                <span style="font-weight:800; font-size:14px;">Highrise In-Room Radio (.mp3 URL)</span>
                <span style="font-family:'Geist Mono',monospace; font-size:10px; font-weight:700; background:var(--bg); border:1px solid var(--ink); padding:2px 6px; border-radius:4px;">PASTE INTO ROOM RADIO</span>
              </div>
              <div style="display:flex; gap:8px;">
                <input type="text" id="res-stream-input" readonly value="" class="app-input" style="font-family:'Geist Mono',monospace; font-weight:600; padding:10px 14px;">
                <button type="button" class="btn-submit" style="width:auto; padding:10px 20px; font-size:13px;" onclick="copyStream()">
                  <span id="copy-stream-lbl">Copy Link</span>
                </button>
              </div>
            </div>

            <div style="font-size:13px; margin-bottom:12px;">
              <b>Web Jukebox:</b> <a id="res-jukebox-link" href="#" target="_blank" style="color:var(--ink); font-weight:700;">Open /player Dashboard &rarr;</a>
            </div>

            <div style="background:#ffffff; border:1.5px solid var(--ink); border-radius:12px; padding:14px; font-size:12px; line-height:1.6;">
              <b>Quick Checklist:</b><br>
              1. Invite your bot into your Highrise room.<br>
              2. Room Settings &rarr; Privileges &rarr; Give your bot <b>Designer</b> rights.<br>
              3. Room Settings &rarr; Custom Radio Station &rarr; Paste your copied <b>.mp3 URL</b>.<br>
              4. Walk into your DJ booth and type <code>!setpos</code> in chat!
            </div>
          </div>
        </div>
      </div>

      <!-- Right Column: Sidebar (Live Bot Status, Quick Links, Cheat Sheet) -->
      <aside class="deploy-sidebar">
        <!-- Card 0: Hosting Subscription Status -->
        <div class="sidebar-card" id="sidebar-sub-card">
          <div class="sidebar-card-header">
            <span class="sidebar-card-title">Hosting Subscription</span>
            <span id="sidebar-sub-badge" style="font-family:'Geist Mono',monospace; font-size:10px; font-weight:700; padding:2px 8px; border-radius:4px; background:#fef3c7; color:#92400e; border:1px solid #d97706;">CHECKING...</span>
          </div>
          <div id="sidebar-sub-desc" style="font-size:12px; color:var(--ink-soft); line-height:1.5;">
            Active subscription required to keep your bot 24/7 online.
          </div>
          <div style="display:flex; align-items:center; justify-content:space-between; margin-top:12px;">
            <span id="sidebar-sub-expires" style="font-family:'Geist Mono',monospace; font-size:11px; font-weight:700; color:var(--ink);"></span>
            <button type="button" id="sidebar-sub-action-btn" onclick="scrollToPricing()" class="btn-sidebar-sync" style="background:var(--ink); color:var(--accent);">Upgrade to Pro</button>
          </div>
        </div>

        <!-- Card 1: Bot System Status -->
        <div class="sidebar-card">
          <div class="sidebar-card-header">
            <span class="sidebar-card-title">
              <span class="status-dot offline" id="status-dot"></span>
              Live Bot Status
            </span>
            <button type="button" class="btn-sidebar-refresh" onclick="refreshBotStatus()" title="Refresh Status">Refresh</button>
          </div>

          <div id="bot-status-container">
            <div id="bot-status-idle" style="font-size:13px; color:var(--ink-soft); line-height:1.5;">
              <div style="font-weight:700; color:var(--ink); margin-bottom:4px;" id="bot-status-title">Ready to Deploy</div>
              <p id="bot-status-desc">No active bot instance registered yet. Fill in the form on the left to deploy your bot in 60 seconds.</p>
            </div>

            <div id="bot-status-active" style="display:none;">
              <div style="background:#f7f6ed; border:1px solid var(--border-dark); border-radius:12px; padding:12px; margin-bottom:12px;">
                <div style="font-weight:800; font-size:14px;" id="active-bot-name">Highrise Bot</div>
                <div style="font-size:12px; color:var(--ink-soft); margin-top:2px;" id="active-bot-room">Room: --</div>
                <div style="font-family:'Geist Mono',monospace; font-size:11px; color:#27ae60; font-weight:700; margin-top:6px;" id="active-bot-ping">
                  Latency: --ms &bull; Operational
                </div>
              </div>

              <div style="display:flex; flex-direction:column; gap:7px; font-size:12px;">
                <div style="display:flex; justify-content:space-between;">
                  <span style="color:var(--ink-mute);">Highrise In-Room:</span>
                  <span style="font-weight:700;" id="active-bot-hr-status"><span style="color:#27ae60;">🟢 Connected</span></span>
                </div>
                <div style="display:flex; justify-content:space-between;">
                  <span style="color:var(--ink-mute);">Auto Keep-Alive:</span>
                  <span style="font-weight:700; color:#27ae60;">Active (Every 3m)</span>
                </div>
                <div style="display:flex; justify-content:space-between;">
                  <span style="color:var(--ink-mute);">Fleet Mesh Pinger:</span>
                  <span style="font-weight:700; color:#27ae60;">Active</span>
                </div>
                <div style="display:flex; justify-content:space-between;">
                  <span style="color:var(--ink-mute);">Radio Stream:</span>
                  <span style="font-weight:700;">MP3 Live</span>
                </div>
                <div style="display:flex; justify-content:space-between;">
                  <span style="color:var(--ink-mute);">Cloud Database:</span>
                  <span style="font-weight:700; color:#27ae60;">Connected</span>
                </div>
              </div>
            </div>
          </div>
        </div>

        <!-- Card 1b: 24/7 Keep-Alive Shield -->
        <div class="sidebar-card" style="border-left: 3.5px solid #27ae60;">
          <div class="sidebar-card-header">
            <span class="sidebar-card-title">
              <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="#27ae60" stroke-width="2.5"><path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/></svg>
              24/7 Keep-Alive Shield
            </span>
            <span style="font-family:'Geist Mono',monospace; font-size:10px; font-weight:800; color:#27ae60; background:#e8f8f0; padding:2px 6px; border-radius:4px;">ENABLED</span>
          </div>
          <div style="font-size:12px; color:var(--ink-soft); line-height:1.5;">
            <p style="margin-bottom:8px;">
              Your bot automatically pings itself every <b>3 minutes</b> and syncs with the mesh fleet so Render free tier never spins down to sleep.
            </p>
            <div style="background:#f7f6ed; border:1px solid var(--border-dark); border-radius:8px; padding:8px 10px; margin-bottom:8px;">
              <div style="font-size:11px; font-weight:700; color:var(--ink); margin-bottom:4px;">Bot Health URL:</div>
              <div style="display:flex; gap:6px;">
                <input type="text" id="sidebar-health-url" readonly value="" placeholder="Deploy bot to reveal" style="width:100%; font-family:'Geist Mono',monospace; font-size:11px; padding:4px 6px; border:1px solid var(--border-dark); border-radius:4px; background:#fff;">
                <button type="button" onclick="copySidebarHealthUrl()" style="background:var(--ink); color:#fff; border:none; border-radius:4px; font-size:11px; font-weight:700; padding:4px 8px; cursor:pointer; white-space:nowrap;">Copy</button>
              </div>
            </div>
            <div style="font-size:11px; color:var(--ink-mute);">
              <b>Want 100% fail-safe backup?</b> Paste this URL into <a href="https://console.cron-job.org" target="_blank" style="color:var(--ink); font-weight:700; text-decoration:underline;">cron-job.org</a> or <a href="https://uptimerobot.com" target="_blank" style="color:var(--ink); font-weight:700; text-decoration:underline;">UptimeRobot</a> for free external monitoring.
            </div>
          </div>
        </div>

        <!-- Card 1c: Bot Wardrobe & Look Manager -->
        <div class="sidebar-card" id="sidebar-wardrobe-card">
          <div class="sidebar-card-header">
            <span class="sidebar-card-title">
              <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M20.38 3.46 16 2a4 4 0 0 1-8 0L3.62 3.46a2 2 0 0 0-1.34 2.23l.58 3.47a1 1 0 0 0 .99.84H6v10c0 1.1.9 2 2 2h8a2 2 0 0 0 2-2V10h2.15a1 1 0 0 0 .99-.84l.58-3.47a2 2 0 0 0-1.34-2.23z"/></svg>
              Bot Wardrobe & Look
            </span>
            <span id="wardrobe-count-badge" style="font-family:'Geist Mono',monospace; font-size:10px; font-weight:800; color:var(--ink); background:#f0ede1; border:1px solid var(--border-dark); padding:2px 6px; border-radius:4px;">SYNCING...</span>
          </div>
          <div style="font-size:12px; color:var(--ink-soft); line-height:1.5;">
            <p style="margin-bottom:10px;">
              Equip stylish preset outfits or any clothing item the bot owns with 1 click.
            </p>
            
            <div style="font-size:11px; font-weight:700; color:var(--ink); margin-bottom:6px; text-transform:uppercase; letter-spacing:0.5px;">1-Click Presets:</div>
            <div style="display:grid; grid-template-columns:1fr 1fr; gap:6px; margin-bottom:12px;">
              <button type="button" onclick="equipPresetWeb('dj')" class="btn-preset-pill">🎧 Signature DJ</button>
              <button type="button" onclick="equipPresetWeb('suit')" class="btn-preset-pill">🤵 Sharp Suit</button>
              <button type="button" onclick="equipPresetWeb('street')" class="btn-preset-pill">🛹 Streetwear</button>
              <button type="button" onclick="equipPresetWeb('camo')" class="btn-preset-pill">🪖 Camo SpecOps</button>
              <button type="button" onclick="equipPresetWeb('goth')" class="btn-preset-pill">🖤 Goth Punk</button>
              <button type="button" onclick="equipPresetWeb('puffer')" class="btn-preset-pill">❄️ Winter Puffer</button>
            </div>

            <div style="background:#f7f6ed; border:1px solid var(--border-dark); border-radius:10px; padding:10px; margin-bottom:10px;">
              <div style="font-size:11px; font-weight:700; color:var(--ink); margin-bottom:6px;">Equip Specific Inventory Item:</div>
              <div style="display:flex; gap:6px;">
                <select id="wardrobe-item-select" style="width:100%; font-family:'Geist Mono',monospace; font-size:11px; padding:6px; border:1px solid var(--border-dark); border-radius:6px; background:#fff;">
                  <option value="">Loading owned items...</option>
                </select>
                <button type="button" onclick="equipSelectedItemWeb()" style="background:var(--ink); color:#fff; border:none; border-radius:6px; font-size:11px; font-weight:700; padding:6px 12px; cursor:pointer; white-space:nowrap;">Equip</button>
              </div>
            </div>

            <div id="wardrobe-feedback" style="display:none; font-family:'Geist Mono',monospace; font-size:11px; font-weight:700; padding:8px 10px; border-radius:8px; margin-bottom:10px; border:1px solid transparent;"></div>

            <div style="font-size:11px; color:var(--ink-mute); line-height:1.45; background:#fff; border:1px dashed var(--border); border-radius:8px; padding:8px 10px;">
              💡 <b>Tip:</b> Gift any clothing item to your bot in Highrise—it will thank you and automatically add it to this permanent wardrobe!
            </div>
          </div>
        </div>

        <!-- Card 2: Quick Links -->
        <div class="sidebar-card">
          <div class="sidebar-card-header">
            <span class="sidebar-card-title">Quick Links</span>
            <span style="font-family:'Geist Mono',monospace; font-size:10px; font-weight:700; text-transform:uppercase; color:var(--ink-mute);">Portals</span>
          </div>

          <div class="quick-links-list">
            <a href="/player" target="_blank" class="quick-link-item">
              <div class="quick-link-icon">
                <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="10"/><polygon points="10 8 16 12 10 16 10 8"/></svg>
              </div>
              <div class="quick-link-content">
                <div class="quick-link-name">Live Jukebox Player</div>
                <div class="quick-link-sub">Queue music & listen live</div>
              </div>
              <div class="quick-link-arrow">&rarr;</div>
            </a>

            <a href="https://create.highrise.game" target="_blank" class="quick-link-item">
              <div class="quick-link-icon">
                <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M12 2L2 7l10 5 10-5-10-5z"/><path d="M2 17l10 5 10-5"/><path d="M2 12l10 5 10-5"/></svg>
              </div>
              <div class="quick-link-content">
                <div class="quick-link-name">Highrise Developer Portal</div>
                <div class="quick-link-sub">Manage Bot API keys</div>
              </div>
              <div class="quick-link-arrow">&rarr;</div>
            </a>

            <a id="quick-room-link" href="#" target="_blank" class="quick-link-item" style="display:none;">
              <div class="quick-link-icon">
                <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M3 9l9-7 9 7v11a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/><polyline points="9 22 9 12 15 12 15 22"/></svg>
              </div>
              <div class="quick-link-content">
                <div class="quick-link-name">Open Highrise Room</div>
                <div class="quick-link-sub">Join directly in browser or app</div>
              </div>
              <div class="quick-link-arrow">&rarr;</div>
            </a>

            <a href="https://dashboard.render.com" target="_blank" class="quick-link-item">
              <div class="quick-link-icon">
                <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="2" y="3" width="20" height="14" rx="2"/><line x1="8" y1="21" x2="16" y2="21"/><line x1="12" y1="17" x2="12" y2="21"/></svg>
              </div>
              <div class="quick-link-content">
                <div class="quick-link-name">Render Dashboard</div>
                <div class="quick-link-sub">View container logs & specs</div>
              </div>
              <div class="quick-link-arrow">&rarr;</div>
            </a>

            <a href="https://console.cron-job.org" target="_blank" class="quick-link-item">
              <div class="quick-link-icon">
                <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="10"/><polyline points="12 6 12 12 16 14"/></svg>
              </div>
              <div class="quick-link-content">
                <div class="quick-link-name">Cron-Job.org Monitor</div>
                <div class="quick-link-sub">Inspect keep-alive schedule</div>
              </div>
              <div class="quick-link-arrow">&rarr;</div>
            </a>

            <button type="button" class="quick-link-item" onclick="copyStream()" style="width:100%; text-align:left; background:none; border:none; cursor:pointer;">
              <div class="quick-link-icon">
                <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg>
              </div>
              <div class="quick-link-content">
                <div class="quick-link-name" id="sidebar-copy-stream-txt">Copy Radio Stream URL</div>
                <div class="quick-link-sub">For Highrise Room Radio</div>
              </div>
              <div class="quick-link-arrow">&plus;</div>
            </button>

            <button type="button" class="quick-link-item" onclick="printCredentialsBackup()" style="width:100%; text-align:left; background:none; border:none; cursor:pointer;">
              <div class="quick-link-icon">
                <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polyline points="6 9 6 2 18 2 18 9"/><path d="M6 18H4a2 2 0 0 1-2-2v-5a2 2 0 0 1 2-2h16a2 2 0 0 1 2 2v5a2 2 0 0 1-2 2h-2"/><rect x="6" y="14" width="12" height="8"/></svg>
              </div>
              <div class="quick-link-content">
                <div class="quick-link-name">Print / Save Backup</div>
                <div class="quick-link-sub">Save credentials with date</div>
              </div>
              <div class="quick-link-arrow">&rarr;</div>
            </button>
          </div>
        </div>

        <!-- Card 3: Cloud Database Sync Status -->
        <div class="sidebar-card">
          <div class="sidebar-card-header">
            <span class="sidebar-card-title">Cloud Account Sync</span>
            <span style="font-family:'Geist Mono',monospace; font-size:10px; font-weight:700; color:#27ae60;">ACTIVE</span>
          </div>
          <div style="font-size:12px; color:var(--ink-soft); line-height:1.5;">
            Credentials & configurations are securely synced to your cloud account so you never lose them.
          </div>
          <div style="display:flex; align-items:center; justify-content:space-between; margin-top:12px;">
            <span id="cloud-sync-status" style="font-family:'Geist Mono',monospace; font-size:11px; font-weight:700; color:var(--ink);">Checking sync...</span>
            <button type="button" onclick="saveConfigToDb()" class="btn-sidebar-sync">Sync Now</button>
          </div>
        </div>

        <!-- Card 4: In-Game Commands Cheat Sheet -->
        <div class="sidebar-card">
          <div class="sidebar-card-header">
            <span class="sidebar-card-title">In-Game Commands</span>
            <span style="font-family:'Geist Mono',monospace; font-size:10px; font-weight:700; color:var(--ink-mute);">CHEATSHEET</span>
          </div>
          <div style="display:flex; flex-direction:column; gap:8px; font-size:12px;">
            <div class="cmd-row"><code>!setpos</code><span>Lock DJ booth coordinates</span></div>
            <div class="cmd-row"><code>/play &lt;song&gt;</code><span>Request song to queue</span></div>
            <div class="cmd-row"><code>/emotes</code><span>View 68+ emotes catalog</span></div>
            <div class="cmd-row"><code>/emote &lt;name&gt;</code><span>Loop emote non-stop</span></div>
            <div class="cmd-row"><code>/stop</code><span>Stop active emote loop</span></div>
            <div class="cmd-row"><code>/f1, /f2</code><span>Teleport to floor spawns</span></div>
            <div class="cmd-row"><code>!fit</code><span>Save current bot outfit</span></div>
            <div class="cmd-row"><code>!fit list</code><span>View preset outfits</span></div>
            <div class="cmd-row"><code>!copyfit @user</code><span>Clone player's outfit</span></div>
            <div class="cmd-row"><code>!inspect @user</code><span>Show item IDs worn</span></div>
            <div class="cmd-row"><code>!wardrobe</code><span>List items bot owns</span></div>
            <div class="cmd-row"><code>!fit equip &lt;id&gt;</code><span>Equip item by ID</span></div>
          </div>
        </div>

        <!-- Card 5: Creator & Gold Hosting Support -->
        <div class="sidebar-card">
          <div class="sidebar-card-header">
            <span class="sidebar-card-title">Creator & Support</span>
            <span style="font-family:'Geist Mono',monospace; font-size:10px; font-weight:700; color:var(--ink);">DEVELOPER</span>
          </div>
          <div style="display:flex; align-items:center; gap:12px; margin-bottom:12px;">
            <img src="https://cdn.highrisegame.com/user/63f3bbdf56dab79de656aea7/1a1a294c813_avatar.png" alt="@shuvodip" style="width:44px; height:44px; border-radius:50%; border:1.5px solid var(--ink); object-fit:cover; background:var(--bg);">
            <div>
              <div style="font-weight:800; font-size:14px; display:flex; align-items:center; gap:4px;">
                @shuvodip
                <span style="font-size:10px; background:#dcfce7; color:#15803d; padding:1px 6px; border-radius:100px; border:1px solid #16a34a;">BUILDER</span>
              </div>
              <div style="font-size:11px; color:var(--ink-mute);">Highrise Bot Architect</div>
            </div>
          </div>
          <div style="font-size:12px; color:var(--ink-soft); line-height:1.45; margin-bottom:12px;">
            Pay with HR Gold: <b>400 Gold (Weekly)</b> &bull; <b>1,000 Gold (Monthly)</b>.<br>
            Say contact <b>@shuvodip</b> on HR or message on Instagram for instant activation.
          </div>
          <div style="display:flex; flex-direction:column; gap:8px;">
            <a href="https://www.instagram.com/shuvodipray99/" target="_blank" class="quick-link-item" style="border:1px solid var(--border-dark); padding:8px 10px;">
              <div class="quick-link-icon" style="color:#e1306c;">
                <svg width="15" height="15" fill="currentColor" viewBox="0 0 24 24"><path d="M12 2.163c3.204 0 3.584.012 4.85.07 3.252.148 4.771 1.691 4.919 4.919.058 1.265.069 1.645.069 4.849 0 3.205-.012 3.584-.069 4.849-.149 3.225-1.664 4.771-4.919 4.919-1.266.058-1.644.07-4.85.07-3.204 0-3.584-.012-4.849-.07-3.26-.149-4.771-1.699-4.919-4.92-.058-1.265-.07-1.644-.07-4.849 0-3.204.013-3.583.07-4.849.149-3.227 1.664-4.771 4.919-4.919 1.266-.057 1.645-.069 4.849-.069zm0-2.163c-3.259 0-3.667.014-4.947.072-4.358.2-6.78 2.618-6.98 6.98-.059 1.281-.073 1.689-.073 4.948 0 3.259.014 3.668.072 4.948.2 4.358 2.618 6.78 6.98 6.98 1.281.058 1.689.072 4.948.072 3.259 0 3.668-.014 4.948-.072 4.354-.2 6.782-2.618 6.979-6.98.059-1.28.073-1.689.073-4.948 0-3.259-.014-3.667-.072-4.947-.196-4.354-2.617-6.78-6.979-6.98-1.281-.059-1.69-.073-4.949-.073zm0 5.838c-3.403 0-6.162 2.759-6.162 6.162s2.759 6.163 6.162 6.163 6.162-2.759 6.162-6.163c0-3.403-2.759-6.162-6.162-6.162zm0 10.162c-2.209 0-4-1.79-4-4 0-2.209 1.791-4 4-4s4 1.791 4 4c0 2.21-1.791 4-4 4zm6.406-11.845c-.796 0-1.441.645-1.441 1.44s.645 1.44 1.441 1.44c.795 0 1.439-.645 1.439-1.44s-.644-1.44-1.439-1.44z"/></svg>
              </div>
              <div class="quick-link-content">
                <div class="quick-link-name">DM on Instagram</div>
                <div class="quick-link-sub">@shuvodipray99</div>
              </div>
              <div class="quick-link-arrow">&rarr;</div>
            </a>
            <button type="button" class="quick-link-item" onclick="openGoldModal('weekly', 400)" style="width:100%; text-align:left; background:none; border:1px solid var(--border-dark); cursor:pointer; padding:8px 10px;">
              <div class="quick-link-icon" style="color:#d97706;">🪙</div>
              <div class="quick-link-content">
                <div class="quick-link-name">Buy with Highrise Gold</div>
                <div class="quick-link-sub">Contact @shuvodip on HR</div>
              </div>
              <div class="quick-link-arrow">&rarr;</div>
            </button>
          </div>
        </div>
      </aside>
    </div>
  </main>

  <!-- Highrise Gold Payment Instructions Dialog -->
  <dialog id="gold-modal" closedby="any" aria-labelledby="gold-modal-title">
    <div class="auth-box" style="max-width:440px;">
      <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:16px;">
        <span style="font-weight:800; font-size:18px; display:flex; align-items:center; gap:6px;" id="gold-modal-title">
          <span>🪙</span> Pay with Highrise Gold
        </span>
        <button onclick="document.getElementById('gold-modal').close()" style="background:none; border:none; font-size:22px; cursor:pointer;">&times;</button>
      </div>

      <div style="display:flex; align-items:center; gap:14px; background:#faf8f0; border:1.5px solid var(--border-dark); border-radius:14px; padding:12px; margin-bottom:16px;">
        <img src="https://cdn.highrisegame.com/user/63f3bbdf56dab79de656aea7/1a1a294c813_avatar.png" alt="@shuvodip" style="width:52px; height:52px; border-radius:50%; border:2px solid var(--ink); object-fit:cover; background:var(--bg);">
        <div>
          <div style="font-weight:800; font-size:15px;">Contact @shuvodip on Highrise</div>
          <div style="font-size:12px; color:var(--ink-mute);">Selected Plan: <b id="gold-modal-plan-name">Weekly (7 Days)</b></div>
          <div style="font-size:13px; font-weight:800; color:#b45309; margin-top:2px;" id="gold-modal-amount">400 Highrise Gold</div>
        </div>
      </div>

      <div style="font-size:13px; color:var(--ink-soft); line-height:1.55; margin-bottom:18px;">
        <b>3 Easy Steps to Activate via Gold:</b>
        <ol style="margin-left:18px; margin-top:6px; display:flex; flex-direction:column; gap:4px;">
          <li>Contact <b>@shuvodip</b> on Highrise (or tip/whisper in-game).</li>
          <li>DM on Instagram <a href="https://www.instagram.com/shuvodipray99/" target="_blank" style="color:#e1306c; font-weight:700;">@shuvodipray99</a> or whisper your account email.</li>
          <li>Once 400G (Weekly) or 1000G (Monthly) is received, your hosting access is unlocked immediately!</li>
        </ol>
      </div>

      <div style="display:flex; flex-direction:column; gap:8px;">
        <a href="https://www.instagram.com/shuvodipray99/" target="_blank" class="btn-pill-ink" style="width:100%; justify-content:center; padding:12px; font-size:14px;">
          <svg width="15" height="15" viewBox="0 0 24 24" fill="currentColor"><path d="M12 2.163c3.204 0 3.584.012 4.85.07 3.252.148 4.771 1.691 4.919 4.919.058 1.265.069 1.645.069 4.849 0 3.205-.012 3.584-.069 4.849-.149 3.225-1.664 4.771-4.919 4.919-1.266.058-1.644.07-4.85.07-3.204 0-3.584-.012-4.849-.07-3.26-.149-4.771-1.699-4.919-4.92-.058-1.265-.07-1.644-.07-4.849 0-3.204.013-3.583.07-4.849.149-3.227 1.664-4.771 4.919-4.919 1.266-.057 1.645-.069 4.849-.069zm0-2.163c-3.259 0-3.667.014-4.947.072-4.358.2-6.78 2.618-6.98 6.98-.059 1.281-.073 1.689-.073 4.948 0 3.259.014 3.668.072 4.948.2 4.358 2.618 6.78 6.98 6.98 1.281.058 1.689.072 4.948.072 3.259 0 3.668-.014 4.948-.072 4.354-.2 6.782-2.618 6.979-6.98.059-1.28.073-1.689.073-4.948 0-3.259-.014-3.667-.072-4.947-.196-4.354-2.617-6.78-6.979-6.98-1.281-.059-1.69-.073-4.949-.073zm0 5.838c-3.403 0-6.162 2.759-6.162 6.162s2.759 6.163 6.162 6.163 6.162-2.759 6.162-6.163c0-3.403-2.759-6.162-6.162-6.162zm0 10.162c-2.209 0-4-1.79-4-4 0-2.209 1.791-4 4-4s4 1.791 4 4c0 2.21-1.791 4-4 4zm6.406-11.845c-.796 0-1.441.645-1.441 1.44s.645 1.44 1.441 1.44c.795 0 1.439-.645 1.439-1.44s-.644-1.44-1.439-1.44z"/></svg>
          <span>Message on Instagram (@shuvodipray99) &rarr;</span>
        </a>
        <button type="button" onclick="navigator.clipboard.writeText('@shuvodip'); alert('Copied Highrise username @shuvodip to clipboard!');" class="btn-sidebar-sync" style="justify-content:center; padding:10px;">
          Copy Highrise Username (@shuvodip)
        </button>
      </div>
    </div>
  </dialog>

  <!-- Deploy Page Footer -->
  <footer class="cs-footer" style="margin-top:60px; border-top:1px solid var(--border); padding:32px 16px;">
    <div style="max-width:1160px; margin:0 auto; display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:16px; font-family:'Geist Mono',monospace; font-size:12px; color:var(--ink-mute);">
      <div>
        <b>zevray*</b> &bull; Built by <a href="https://www.instagram.com/shuvodipray99/" target="_blank" style="color:var(--ink); font-weight:800; text-decoration:none;">@shuvodip</a> on Highrise &bull; 24/7 Cloud Bot Engine
      </div>
      <div style="display:flex; gap:18px; align-items:center;">
        <a href="/" style="color:var(--ink); text-decoration:none; font-weight:600;">Home</a>
        <a href="/player" target="_blank" style="color:var(--ink); text-decoration:none; font-weight:600;">Jukebox</a>
        <a href="https://www.instagram.com/shuvodipray99/" target="_blank" style="color:#e1306c; text-decoration:none; font-weight:700;">Instagram (@shuvodipray99)</a>
      </div>
    </div>
  </footer>

  <script>
    const SUPABASE_URL = "__SUPABASE_URL__";
    const SUPABASE_ANON_KEY = "__SUPABASE_ANON_KEY__";
    const sb = window.supabase ? window.supabase.createClient(SUPABASE_URL, SUPABASE_ANON_KEY) : null;
    let currentUser = null;
    let latestDeployedBot = null;

    // Reveal/Hide Eye toggles
    const SVG_EYE = `<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M2 12s3-7 10-7 10 7 10 7-3 7-10 7-10-7-10-7Z"/><circle cx="12" cy="12" r="3"/></svg>`;
    const SVG_EYE_SLASH = `<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M9.88 9.88a3 3 0 1 0 4.24 4.24"/><path d="M10.73 5.08A10.43 10.43 0 0 1 12 5c7 0 10 7 10 7a13.16 13.16 0 0 1-1.67 2.68"/><path d="M6.61 6.61A13.526 13.526 0 0 0 2 12s3 7 10 7a9.74 9.74 0 0 0 5.39-1.61"/><line x1="2" y1="2" x2="22" y2="22"/></svg>`;

    function toggleVisibility(inputId, btn) {
      const el = document.getElementById(inputId);
      if (el.type === 'password') {
        el.type = 'text';
        btn.innerHTML = SVG_EYE_SLASH;
      } else {
        el.type = 'password';
        btn.innerHTML = SVG_EYE;
      }
    }

    // Dynamic Room Link in Quick Links
    const roomInput = document.getElementById('room-id');
    roomInput.addEventListener('input', () => {
      const match = roomInput.value.match(/[0-9a-f]{24}/i);
      updateRoomQuickLink(match ? match[0] : null);
    });

    function updateRoomQuickLink(roomId) {
      const linkEl = document.getElementById('quick-room-link');
      if (!linkEl) return;
      if (roomId) {
        linkEl.href = `https://highrise.game/room/${roomId}`;
        linkEl.style.display = 'flex';
      } else {
        linkEl.style.display = 'none';
      }
    }

    // ---------------- DATABASE CREDENTIAL PERSISTENCE ----------------
    async function loadUserConfigFromDb(userId) {
      const statusEl = document.getElementById('cloud-sync-status');
      if (statusEl) statusEl.innerText = 'Syncing...';
      try {
        const res = await fetch(`/api/user-config?user_id=${userId}`);
        const data = await res.json();
        if (data.success && data.config) {
          const c = data.config;
          if (c.highrise_token) document.getElementById('highrise-token').value = c.highrise_token;
          if (c.room_id) {
            document.getElementById('room-id').value = c.room_id;
            updateRoomQuickLink(c.room_id);
          }
          if (c.room_owner) document.getElementById('room-owner').value = c.room_owner;
          if (c.room_title) document.getElementById('room-title').value = c.room_title;
          if (c.render_key) document.getElementById('render-key').value = c.render_key;
          if (c.cron_key) document.getElementById('cron-key').value = c.cron_key;

          if (statusEl) statusEl.innerText = 'Synced with Cloud';
          return;
        }
      } catch (e) {
        console.debug('Cloud config load exception:', e);
      }
      if (statusEl) statusEl.innerText = 'Account ready';
    }

    async function saveConfigToDb() {
      if (!currentUser) {
        alert('Please sign in first to save your credentials to your personal cloud account.');
        return;
      }
      const payload = {
        highrise_token: document.getElementById('highrise-token').value.trim(),
        room_id: document.getElementById('room-id').value.trim(),
        room_owner: document.getElementById('room-owner').value.trim(),
        room_title: document.getElementById('room-title').value.trim(),
        render_key: document.getElementById('render-key').value.trim(),
        cron_key: document.getElementById('cron-key').value.trim()
      };

      const statusEl = document.getElementById('cloud-sync-status');
      if (statusEl) statusEl.innerText = 'Saving to database...';

      try {
        const res = await fetch('/api/user-config', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ user_id: currentUser.id, config: payload })
        });
        const d = await res.json();
        if (d.success) {
          if (statusEl) statusEl.innerText = 'Saved to Cloud';
          alert('Configuration saved to your cloud account!');
        } else {
          if (statusEl) statusEl.innerText = 'Save error';
          alert('Could not save to database: ' + (d.error || 'Unknown error'));
        }
      } catch (err) {
        if (statusEl) statusEl.innerText = 'Network error';
        alert('Error saving config: ' + err.message);
      }
    }

    // Fallback localStorage for unauthenticated users
    const STORE_KEY = 'zevray_creds';
    function loadSavedLocal() {
      try {
        const val = localStorage.getItem(STORE_KEY);
        if (val) {
          const d = JSON.parse(val);
          if (d.highrise_token && !document.getElementById('highrise-token').value) document.getElementById('highrise-token').value = d.highrise_token;
          if (d.room_id && !document.getElementById('room-id').value) {
            document.getElementById('room-id').value = d.room_id;
            updateRoomQuickLink(d.room_id);
          }
          if (d.room_owner && !document.getElementById('room-owner').value) document.getElementById('room-owner').value = d.room_owner;
          if (d.room_title && !document.getElementById('room-title').value) document.getElementById('room-title').value = d.room_title;
          if (d.render_key && !document.getElementById('render-key').value) document.getElementById('render-key').value = d.render_key;
          if (d.cron_key && !document.getElementById('cron-key').value) document.getElementById('cron-key').value = d.cron_key;
        }
      } catch (e) {}
    }

    function saveLocalFallback(payload) {
      try { localStorage.setItem(STORE_KEY, JSON.stringify(payload)); } catch (e) {}
    }

    // ---------------- LIVE BOT STATUS MONITOR ----------------
    async function refreshBotStatus() {
      const dot = document.getElementById('status-dot');
      dot.className = 'status-dot checking';

      let targetHealthUrl = '';
      let targetStatusUrl = '';
      let botInfo = null;

      if (latestDeployedBot) {
        botInfo = latestDeployedBot;
        const base = (botInfo.render_service_url || botInfo.service_url || '').replace(/[/]+$/, '');
        targetHealthUrl = botInfo.health_url || (base ? `${base}/health` : '');
        targetStatusUrl = base ? `${base}/api/status` : targetHealthUrl;
        
        const healthInput = document.getElementById('sidebar-health-url');
        if (healthInput && targetHealthUrl) {
          healthInput.value = targetHealthUrl;
        }
      } else {
        targetHealthUrl = window.location.origin + '/health';
        targetStatusUrl = window.location.origin + '/api/status';
      }

      try {
        const res = await fetch(`/api/bot-health-check?url=${encodeURIComponent(targetStatusUrl || targetHealthUrl)}`);
        const data = await res.json();
        
        if (data.online) {
          dot.className = 'status-dot';
          const botData = data.data || {};
          
          if (botInfo) {
            document.getElementById('bot-status-idle').style.display = 'none';
            document.getElementById('bot-status-active').style.display = 'block';
            document.getElementById('active-bot-name').innerText = botInfo.room_title || 'Highrise Bot';
            document.getElementById('active-bot-room').innerText = `Room: ${botInfo.room_id || '--'}`;
            
            const isHrConnected = botData.highrise_connected;
            const hrStatusEl = document.getElementById('active-bot-hr-status');
            if (hrStatusEl) {
              if (isHrConnected) {
                hrStatusEl.innerHTML = `<span style="color:#27ae60; font-weight:700;">🟢 In-Room (${botData.connection_uptime || 'Active'})</span>`;
              } else {
                hrStatusEl.innerHTML = `<span style="color:#e67e22; font-weight:700;">🟡 Connecting (Retry #${botData.reconnect_count || 1})</span>`;
              }
            }
            
            document.getElementById('active-bot-ping').innerText = `Latency: ${data.latency_ms}ms • Web Uptime: ${botData.uptime || 'Active'}`;
          } else {
            document.getElementById('bot-status-title').innerText = 'Engine Online & Ready';
            document.getElementById('bot-status-desc').innerText = `Cloud engine healthy (${data.latency_ms}ms). Fill in the form on the left to deploy your bot container.`;
          }
        } else {
          dot.className = 'status-dot offline';
          if (botInfo) {
            document.getElementById('active-bot-ping').innerText = `Container Asleep / Starting • Retrying...`;
            const hrStatusEl = document.getElementById('active-bot-hr-status');
            if (hrStatusEl) {
              hrStatusEl.innerHTML = `<span style="color:#e74c3c; font-weight:700;">🔴 Offline (Waking up...)</span>`;
            }
          }
        }
      } catch (e) {
        dot.className = 'status-dot offline';
      }
    }

    function copySidebarHealthUrl() {
      const input = document.getElementById('sidebar-health-url');
      if (!input || !input.value) {
        alert('Please deploy your bot first or wait for the service URL to generate.');
        return;
      }
      navigator.clipboard.writeText(input.value);
      alert('Copied Bot Health URL to clipboard! Paste it into cron-job.org or UptimeRobot.');
    }

    // ---------------- WARDROBE & LOOK MANAGER ----------------
    async function loadWardrobeWeb() {
      try {
        const res = await fetch('/api/bot-wardrobe');
        const data = await res.json();
        const badge = document.getElementById('wardrobe-count-badge');
        const sel = document.getElementById('wardrobe-item-select');
        if (data.status === 'success') {
          const inv = data.inventory || [];
          if (badge) badge.innerText = `${inv.length} Items`;
          if (sel) {
            sel.innerHTML = '<option value="">-- Choose Item from Inventory --</option>';
            const cats = data.categories || {};
            for (const [catName, items] of Object.entries(cats)) {
              if (items && items.length > 0) {
                const optgroup = document.createElement('optgroup');
                optgroup.label = catName.toUpperCase() + ` (${items.length})`;
                for (const it of items) {
                  const opt = document.createElement('option');
                  opt.value = it.id;
                  opt.innerText = it.id;
                  optgroup.appendChild(opt);
                }
                sel.appendChild(optgroup);
              }
            }
          }
        }
      } catch (e) {
        console.error('Failed to load wardrobe:', e);
      }
    }

    async function equipPresetWeb(preset) {
      const fb = document.getElementById('wardrobe-feedback');
      if (fb) {
        fb.style.display = 'block';
        fb.style.background = '#fef3c7';
        fb.style.color = '#92400e';
        fb.style.borderColor = '#d97706';
        fb.innerText = `Equipping ${preset}...`;
      }
      try {
        const res = await fetch('/api/bot-outfit', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ preset })
        });
        const data = await res.json();
        if (data.status === 'success') {
          if (fb) {
            fb.style.background = '#dcfce7';
            fb.style.color = '#15803d';
            fb.style.borderColor = '#16a34a';
            fb.innerText = `✨ ${data.message || 'Outfit equipped!'}`;
            setTimeout(() => { fb.style.display = 'none'; }, 4000);
          }
          loadWardrobeWeb();
        } else {
          if (fb) {
            fb.style.background = '#fee2e2';
            fb.style.color = '#b91c1c';
            fb.style.borderColor = '#dc2626';
            fb.innerText = `❌ ${data.error || 'Failed to equip'}`;
          }
        }
      } catch (e) {
        if (fb) {
          fb.style.background = '#fee2e2';
          fb.style.color = '#b91c1c';
          fb.style.borderColor = '#dc2626';
          fb.innerText = `❌ Error: ${e.message}`;
        }
      }
    }

    async function equipSelectedItemWeb() {
      const sel = document.getElementById('wardrobe-item-select');
      const item_id = sel ? sel.value : '';
      if (!item_id) {
        alert('Please select an item from the wardrobe list first.');
        return;
      }
      const fb = document.getElementById('wardrobe-feedback');
      if (fb) {
        fb.style.display = 'block';
        fb.style.background = '#fef3c7';
        fb.style.color = '#92400e';
        fb.style.borderColor = '#d97706';
        fb.innerText = `Equipping ${item_id}...`;
      }
      try {
        const res = await fetch('/api/bot-outfit', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ item_id })
        });
        const data = await res.json();
        if (data.status === 'success') {
          if (fb) {
            fb.style.background = '#dcfce7';
            fb.style.color = '#15803d';
            fb.style.borderColor = '#16a34a';
            fb.innerText = `✨ Equipped ${item_id}!`;
            setTimeout(() => { fb.style.display = 'none'; }, 4000);
          }
          loadWardrobeWeb();
        } else {
          if (fb) {
            fb.style.background = '#fee2e2';
            fb.style.color = '#b91c1c';
            fb.style.borderColor = '#dc2626';
            fb.innerText = `❌ ${data.error || 'Failed to equip'}`;
          }
        }
      } catch (e) {
        if (fb) {
          fb.style.background = '#fee2e2';
          fb.style.color = '#b91c1c';
          fb.style.borderColor = '#dc2626';
          fb.innerText = `❌ Error: ${e.message}`;
        }
      }
    }

    // ---------------- DEPLOY FORM SUBMISSION ----------------
    const form = document.getElementById('deploy-form');
    form.addEventListener('submit', async (e) => {
      e.preventDefault();

      if (!currentSubscription || !currentSubscription.is_active) {
        scrollToPricing();
        alert("Active hosting subscription required to deploy your bot. Please choose a weekly (₹78 / $1.30) or monthly (₹479 / $5.70) plan above.");
        return;
      }

      document.getElementById('deploy-err').style.display = 'none';
      document.getElementById('deploy-res').style.display = 'none';
      document.getElementById('deploy-loading').style.display = 'block';
      document.getElementById('btn-submit-deploy').disabled = true;

      const payload = {
        highrise_token: document.getElementById('highrise-token').value.trim(),
        room_id: document.getElementById('room-id').value.trim(),
        room_owner: document.getElementById('room-owner').value.trim(),
        room_title: document.getElementById('room-title').value.trim(),
        render_api_key: document.getElementById('render-key').value.trim(),
        cron_api_key: document.getElementById('cron-key').value.trim(),
        user_id: currentUser ? currentUser.id : ''
      };

      // Save to database if checkbox is enabled and user is logged in
      if (document.getElementById('save-db-pref').checked) {
        if (currentUser) {
          saveConfigToDb();
        } else {
          saveLocalFallback(payload);
        }
      }

      try {
        const res = await fetch('/api/deploy-render', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload)
        });
        const data = await res.json();
        document.getElementById('deploy-loading').style.display = 'none';
        document.getElementById('btn-submit-deploy').disabled = false;

        if (!res.ok || !data.success) {
          document.getElementById('deploy-err').innerText = data.error || 'Deployment failed. Check credentials.';
          document.getElementById('deploy-err').style.display = 'block';
          return;
        }

        if (data.already_existed) {
          const badgeEl = document.getElementById('res-badge-kicker');
          if (badgeEl) badgeEl.innerText = 'CONNECTED • EXISTING BOT FOUND';
          const titleEl = document.getElementById('res-title-h2');
          if (titleEl) titleEl.innerText = 'Your Bot is Live on Render!';
          const descEl = document.getElementById('res-desc-p');
          if (descEl) descEl.innerText = data.message || 'Connected to your existing service on Render. Credentials and 24/7 keep-alive network synced.';
        } else {
          const badgeEl = document.getElementById('res-badge-kicker');
          if (badgeEl) badgeEl.innerText = 'SUCCESS • DEPLOYMENT INITIATED';
          const titleEl = document.getElementById('res-title-h2');
          if (titleEl) titleEl.innerText = 'Your Bot is Building on Render!';
          const descEl = document.getElementById('res-desc-p');
          if (descEl) descEl.innerText = 'Render is compiling your container. It will join your Highrise room in 60-90 seconds.';
        }

        document.getElementById('res-stream-input').value = data.radio_url;
        document.getElementById('res-jukebox-link').href = data.player_url;
        document.getElementById('deploy-res').style.display = 'block';
        document.getElementById('deploy-res').scrollIntoView({ behavior: 'smooth' });

        // Update active bot in sidebar
        latestDeployedBot = {
          room_title: payload.room_title || 'Highrise Bot',
          room_id: payload.room_id,
          room_owner: payload.room_owner,
          service_url: data.service_url,
          health_url: data.health_url
        };
        refreshBotStatus();

        if (currentUser) loadUserBots();
      } catch (err) {
        document.getElementById('deploy-loading').style.display = 'none';
        document.getElementById('btn-submit-deploy').disabled = false;
        document.getElementById('deploy-err').innerText = 'Network error: ' + err.message;
        document.getElementById('deploy-err').style.display = 'block';
      }
    });

    // ---------------- PRINT / EXPORT CREDENTIALS BACKUP ----------------
    function downloadCredentialsTxt() {
      const highriseToken = document.getElementById('highrise-token').value.trim();
      const roomId = document.getElementById('room-id').value.trim();
      const roomOwner = document.getElementById('room-owner').value.trim();
      const roomTitle = document.getElementById('room-title').value.trim();
      const renderKey = document.getElementById('render-key').value.trim();
      const cronKey = document.getElementById('cron-key').value.trim();
      const userEmail = (currentUser && currentUser.email) ? currentUser.email : 'Not signed in';

      const now = new Date();
      const dateFormatted = now.toLocaleDateString(undefined, { weekday: 'long', year: 'numeric', month: 'long', day: 'numeric' });
      const timeFormatted = now.toLocaleTimeString(undefined, { hour: '2-digit', minute: '2-digit', second: '2-digit', timeZoneName: 'short' });
      const fullTimestamp = dateFormatted + " at " + timeFormatted;

      const streamUrl = document.getElementById('res-stream-input').value || (window.location.origin + '/radio.mp3');
      const playerUrl = window.location.origin + '/player';
      const roomLink = roomId ? ("https://highrise.game/room/" + roomId) : "https://highrise.game";

      const lines = [
        "=============================================================================",
        "ZEVRAY HIGHRISE DJ BOT - CREDENTIALS & DEPLOYMENT BACKUP",
        "Exported: " + fullTimestamp,
        "=============================================================================",
        "",
        "PLEASE SAVE THIS FILE IN A SAFE AND SECURE LOCATION (e.g. Password Manager).",
        "Do not share your API tokens publicly.",
        "",
        "--- HIGHRISE BOT CONFIGURATION ---",
        "Room Title:       " + (roomTitle || "My Lounge"),
        "Room ID:          " + (roomId || "N/A"),
        "Room Owner:       @" + (roomOwner || "N/A"),
        "Bot API Token:    " + (highriseToken || "N/A"),
        "Room Link:        " + roomLink,
        "",
        "--- CLOUD HOSTING & AUTOMATION ---",
        "Render API Key:   " + (renderKey || "N/A"),
        "Cron-Job Key:     " + (cronKey || "Master Keep-Alive Network (Automated)"),
        "Cloud Database:   Connected & Active",
        "User Account:     " + userEmail,
        "",
        "--- IN-ROOM RADIO & JUKEBOX ---",
        "Radio Stream URL: " + streamUrl,
        "Live Jukebox URL: " + playerUrl,
        "",
        "--- USEFUL IN-GAME COMMANDS ---",
        "!setpos           - Save DJ booth spot and facing direction",
        "/play <song>      - Queue any song to live jukebox",
        "/emotes           - View full 68+ emotes list",
        "/emote <name>     - Loop animation continuously",
        "/stop             - Cancel active emote loop",
        "/f1, /f2          - Multi-floor teleport",
        "!fit              - Lock bot wardrobe and outfit",
        "",
        "============================================================================="
      ];

      const text = lines.join(String.fromCharCode(10));
      const blob = new Blob([text], { type: 'text/plain;charset=utf-8' });
      const a = document.createElement('a');
      a.href = URL.createObjectURL(blob);
      a.download = 'zevray-bot-credentials-backup.txt';
      document.body.appendChild(a);
      a.click();
      document.body.removeChild(a);
    }

    function printCredentialsBackup() {
      const highriseToken = document.getElementById('highrise-token').value.trim();
      const roomId = document.getElementById('room-id').value.trim();
      const roomOwner = document.getElementById('room-owner').value.trim();
      const roomTitle = document.getElementById('room-title').value.trim();
      const renderKey = document.getElementById('render-key').value.trim();
      const cronKey = document.getElementById('cron-key').value.trim();
      const userEmail = (currentUser && currentUser.email) ? currentUser.email : 'Not signed in';

      if (!highriseToken && !roomId && !roomOwner && !renderKey) {
        alert("Please enter your bot details or load your saved credentials first before printing.");
        return;
      }

      const now = new Date();
      const dateFormatted = now.toLocaleDateString(undefined, { weekday: 'long', year: 'numeric', month: 'long', day: 'numeric' });
      const timeFormatted = now.toLocaleTimeString(undefined, { hour: '2-digit', minute: '2-digit', second: '2-digit', timeZoneName: 'short' });
      const fullTimestamp = `${dateFormatted} at ${timeFormatted}`;

      const streamUrl = document.getElementById('res-stream-input').value || (window.location.origin + '/radio.mp3');
      const playerUrl = window.location.origin + '/player';
      const roomLink = roomId ? `https://highrise.game/room/${roomId}` : 'https://highrise.game';

      // Ask user to save it safely
      const proceed = confirm(
        `IMPORTANT SECURITY NOTICE:

Please make sure to save or print this document somewhere safe (such as your password manager, encrypted notes, or saved file) in case you lose your credentials.

Click OK to open your printable backup.`
      );
      if (!proceed) return;

      const printWindow = window.open('', '_blank');
      if (!printWindow) {
        alert("Popup was blocked by your browser. Please allow popups for zevray.com to print your backup.");
        return;
      }

      const docHtml = `<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>ZevRay Highrise Bot Credentials Backup &bull; ${dateFormatted}</title>
  <style>
    body {
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
      color: #0e0e0c;
      background: #ffffff;
      padding: 40px;
      max-width: 820px;
      margin: 0 auto;
      line-height: 1.5;
    }
    .header {
      border-bottom: 2px solid #0e0e0c;
      padding-bottom: 16px;
      margin-bottom: 24px;
      display: flex;
      justify-content: space-between;
      align-items: flex-end;
    }
    .brand {
      font-size: 26px;
      font-weight: 800;
      letter-spacing: -0.02em;
    }
    .brand span { color: #d97706; }
    .badge-date {
      font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
      font-size: 12px;
      color: #666;
      text-align: right;
    }
    .alert-box {
      background: #fefce8;
      border: 1.5px solid #ca8a04;
      border-radius: 10px;
      padding: 14px 18px;
      margin-bottom: 24px;
      font-size: 13px;
      color: #713f12;
      line-height: 1.5;
    }
    .alert-box b { color: #991b1b; }
    .section-title {
      font-size: 14px;
      font-weight: 800;
      text-transform: uppercase;
      letter-spacing: 0.05em;
      margin: 24px 0 10px 0;
      color: #333;
      border-bottom: 1px dashed #ccc;
      padding-bottom: 4px;
    }
    table {
      width: 100%;
      border-collapse: collapse;
      margin-bottom: 20px;
      font-size: 13px;
    }
    th, td {
      border: 1px solid #d1d5db;
      padding: 10px 14px;
      text-align: left;
      vertical-align: top;
    }
    th {
      background: #f9fafb;
      font-weight: 700;
      width: 32%;
    }
    td code {
      font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
      font-size: 12px;
      background: #f3f4f6;
      padding: 2px 6px;
      border-radius: 4px;
      word-break: break-all;
    }
    .btn-bar {
      display: flex;
      gap: 12px;
      margin-bottom: 24px;
    }
    .btn-action {
      background: #0e0e0c;
      color: #ffffff;
      border: none;
      border-radius: 6px;
      padding: 10px 18px;
      font-size: 13px;
      font-weight: 700;
      cursor: pointer;
    }
    .btn-action:hover { opacity: 0.9; }
    .footer-note {
      font-size: 11px;
      color: #888;
      margin-top: 32px;
      border-top: 1px solid #e5e7eb;
      padding-top: 12px;
      text-align: center;
    }
    @media print {
      body { padding: 0; }
      .btn-bar { display: none; }
    }
  </style>
</head>
<body>

  <div class="btn-bar">
    <button type="button" class="btn-action" onclick="window.print()">Print Document / Save as PDF</button>
    <button type="button" class="btn-action" style="background:#4b5563;" onclick="if(window.opener&&window.opener.downloadCredentialsTxt){window.opener.downloadCredentialsTxt();}else{window.print();}">Download .TXT Backup</button>
  </div>

  <div class="header">
    <div>
      <div class="brand">zevray<span>*</span> Highrise DJ Bot</div>
      <div style="font-size:13px; color:#555; margin-top:2px;">Official Credentials & Deployment Configuration Backup</div>
    </div>
    <div class="badge-date">
      <div><b>Exported On:</b></div>
      <div>${fullTimestamp}</div>
    </div>
  </div>

  <div class="alert-box">
    <b>CRITICAL SECURITY NOTICE:</b> Save this document in a secure location (e.g., your password manager, Apple Notes, or an encrypted drive). It contains your personal bot token and Render API keys. Never share this document publicly.
  </div>

  <div class="section-title">1. Highrise Room & Bot Information</div>
  <table>
    <tr><th>Room Title</th><td><b>${roomTitle || 'My Lounge'}</b></td></tr>
    <tr><th>Room ID</th><td><code>${roomId || 'Not set'}</code></td></tr>
    <tr><th>Room Owner</th><td>@${roomOwner || 'Not set'}</td></tr>
    <tr><th>Room Link</th><td><a href="${roomLink}" target="_blank">${roomLink}</a></td></tr>
    <tr><th>Highrise Bot API Token</th><td><code>${highriseToken || 'Not set'}</code></td></tr>
  </table>

  <div class="section-title">2. Cloud Infrastructure & Automation</div>
  <table>
    <tr><th>Connected User Account</th><td>${userEmail}</td></tr>
    <tr><th>Render API Key</th><td><code>${renderKey || 'Not set'}</code></td></tr>
    <tr><th>Cron-Job.org Key</th><td><code>${cronKey || 'Using Master 24/7 Keep-Alive Network'}</code></td></tr>
    <tr><th>Cloud Database Sync</th><td><code>Connected & Active</code></td></tr>
  </table>

  <div class="section-title">3. Live Streaming & Web Jukebox</div>
  <table>
    <tr><th>Room Radio (.mp3 Stream URL)</th><td><code>${streamUrl}</code></td></tr>
    <tr><th>Web Jukebox Player URL</th><td><a href="${playerUrl}" target="_blank">${playerUrl}</a></td></tr>
  </table>

  <div class="section-title">4. Useful In-Game Commands</div>
  <table>
    <tr><th style="width:25%;"><code>!setpos</code></th><td>Stand in your DJ booth and type this to lock bot position & facing direction.</td></tr>
    <tr><th><code>/play &lt;song&gt;</code></th><td>Queue any song request into the synchronized live radio stream.</td></tr>
    <tr><th><code>/emotes</code></th><td>Whispers the full catalog of 68+ Highrise emotes.</td></tr>
    <tr><th><code>/emote &lt;name&gt;</code></th><td>Loops any emote continuously until stopped.</td></tr>
    <tr><th><code>/stop</code></th><td>Stops your active emote loop.</td></tr>
    <tr><th><code>/f1, /f2</code></th><td>Teleports you to configured floor spawns.</td></tr>
    <tr><th><code>!fit</code></th><td>Saves the bot's current outfit permanently.</td></tr>
  </table>

  <div class="footer-note">
    Document generated by ZevRay Highrise Cloud Engine &bull; Exported on ${fullTimestamp} &bull; Save and store safely.
  </div>
</body>
</html>`;

      printWindow.document.open();
      printWindow.document.write(docHtml);
      printWindow.document.close();
      printWindow.focus();
      setTimeout(() => {
        try {
          printWindow.print();
        } catch (e) {
          console.warn("Print preview notice:", e);
        }
      }, 500);
    }

    function copyStream() {
      const val = document.getElementById('res-stream-input').value || (window.location.origin + '/radio.mp3');
      navigator.clipboard.writeText(val).then(() => {
        const lbl = document.getElementById('copy-stream-lbl');
        if (lbl) lbl.innerText = 'Copied!';
        const sideLbl = document.getElementById('sidebar-copy-stream-txt');
        if (sideLbl) sideLbl.innerText = 'Copied Radio URL!';
        setTimeout(() => {
          if (lbl) lbl.innerText = 'Copy Link';
          if (sideLbl) sideLbl.innerText = 'Copy Radio Stream URL';
        }, 2000);
      });
    }

    async function loadUserBots() {
      if (!currentUser) return;
      const listEl = document.getElementById('fleet-list');
      try {
        const res = await fetch(`/api/user-bots?user_id=${currentUser.id}`);
        const data = await res.json();
        if (!data.success || !data.bots || data.bots.length === 0) {
          listEl.innerHTML = '<span style="font-size:13px; color:var(--ink-mute);">No bots deployed yet on your account.</span>';
          return;
        }
        let html = '';
        data.bots.forEach((b, idx) => {
          if (idx === 0 && !latestDeployedBot) {
            latestDeployedBot = b;
            refreshBotStatus();
          }
          const stream = b.radio_stream_url || `${b.render_service_url}/radio.mp3`;
          html += `
            <div style="background:#fff; border:1px solid var(--border-dark); border-radius:10px; padding:10px 14px; margin-top:8px; display:flex; justify-content:space-between; align-items:center;">
              <div>
                <b>${b.room_title || 'Highrise Bot'}</b> &bull; Room <code>${b.room_id}</code> &bull; @${b.room_owner}
              </div>
              <div style="display:flex; gap:8px;">
                <button onclick="navigator.clipboard.writeText('${stream}'); alert('Copied stream link!');" style="background:var(--bg); border:1px solid var(--ink); border-radius:6px; font-weight:700; font-size:11px; padding:4px 8px; cursor:pointer;">Copy Radio URL</button>
                <a href="${b.render_service_url}/player" target="_blank" style="font-size:11px; font-weight:700; color:var(--ink);">Open Player</a>
              </div>
            </div>
          `;
        });
        listEl.innerHTML = html;
      } catch (e) {
        listEl.innerHTML = 'Error loading bots: ' + e.message;
      }
    }

    async function signInWithGoogle() {
      if (!sb) {
        alert("Authentication client not initialized.");
        return;
      }
      try {
        const { data, error } = await sb.auth.signInWithOAuth({
          provider: 'google',
          options: {
            redirectTo: window.location.origin + '/deploy'
          }
        });
        if (error) throw error;
      } catch (err) {
        alert("Google Sign-In failed: " + err.message);
      }
    }

    async function handleSignOut() {
      if (sb) {
        await sb.auth.signOut();
        window.location.reload();
      }
    }

    let gateAuthMode = 'login';

    function setGateTab(mode) {
      gateAuthMode = mode;
      document.getElementById('gate-tab-login').classList.toggle('active', mode === 'login');
      document.getElementById('gate-tab-signup').classList.toggle('active', mode === 'signup');
      document.getElementById('gate-signup-extra').style.display = mode === 'signup' ? 'block' : 'none';
      document.getElementById('gate-btn-txt').innerText = mode === 'signup' ? 'Create Account & Access Studio →' : 'Sign In & Access Studio →';
      document.getElementById('gate-auth-err').style.display = 'none';
    }

    async function handleGateAuth(e) {
      e.preventDefault();
      if (!sb) {
        alert('Authentication service not ready.');
        return;
      }
      const email = document.getElementById('gate-email').value.trim();
      const password = document.getElementById('gate-password').value;
      const hrUser = document.getElementById('gate-hr-user') ? document.getElementById('gate-hr-user').value.trim() : '';
      const errBox = document.getElementById('gate-auth-err');
      const submitBtn = document.getElementById('btn-gate-submit');

      errBox.style.display = 'none';
      submitBtn.disabled = true;

      try {
        if (gateAuthMode === 'signup') {
          const { data, error } = await sb.auth.signUp({
            email,
            password,
            options: { data: { highrise_username: hrUser } }
          });
          if (error) throw error;
          if (data.session && data.session.user) {
            renderUserSession(data.session.user);
          } else {
            alert('Account created! Please check your email inbox to verify your account, then sign in.');
            setGateTab('login');
          }
        } else {
          const { data, error } = await sb.auth.signInWithPassword({ email, password });
          if (error) throw error;
          if (data.user) {
            renderUserSession(data.user);
          }
        }
      } catch (err) {
        errBox.innerText = err.message || 'Authentication error. Please check your credentials.';
        errBox.style.display = 'block';
      } finally {
        submitBtn.disabled = false;
      }
    }

    // ---------------- PRICING & PAYMENT GATEWAY (RAZORPAY) ----------------
    let currentCurrency = 'INR';
    let currentSubscription = null;

    function setCurrency(curr) {
      currentCurrency = curr;
      const inrBtn = document.getElementById('curr-inr-btn');
      const usdBtn = document.getElementById('curr-usd-btn');
      const hrgBtn = document.getElementById('curr-hrg-btn');
      if (inrBtn) inrBtn.classList.toggle('active', curr === 'INR');
      if (usdBtn) usdBtn.classList.toggle('active', curr === 'USD');
      if (hrgBtn) hrgBtn.classList.toggle('active', curr === 'HRG');

      const weeklyPriceEl = document.getElementById('price-weekly-val');
      const monthlyPriceEl = document.getElementById('price-monthly-val');
      const methodNoticeEl = document.getElementById('payment-method-notice');
      const weeklyBtn = document.getElementById('btn-plan-weekly');
      const monthlyBtn = document.getElementById('btn-plan-monthly');

      if (curr === 'INR') {
        if (weeklyPriceEl) weeklyPriceEl.innerHTML = '₹78';
        if (monthlyPriceEl) monthlyPriceEl.innerHTML = '₹479';
        if (methodNoticeEl) methodNoticeEl.innerHTML = '⚡ <b>Razorpay:</b> UPI (GPay, PhonePe, Paytm), All Cards, Netbanking & Wallets';
        if (weeklyBtn) {
          weeklyBtn.innerHTML = 'Get 7 Days Access &rarr;';
          weeklyBtn.onclick = () => startPayment('weekly');
        }
        if (monthlyBtn) {
          monthlyBtn.innerHTML = 'Get 30 Days Access &rarr;';
          monthlyBtn.onclick = () => startPayment('monthly');
        }
      } else if (curr === 'USD') {
        if (weeklyPriceEl) weeklyPriceEl.innerHTML = '$1.30';
        if (monthlyPriceEl) monthlyPriceEl.innerHTML = '$5.70';
        if (methodNoticeEl) methodNoticeEl.innerHTML = '🌐 <b>Razorpay:</b> PayPal Only';
        if (weeklyBtn) {
          weeklyBtn.innerHTML = 'Get 7 Days Access &rarr;';
          weeklyBtn.onclick = () => startPayment('weekly');
        }
        if (monthlyBtn) {
          monthlyBtn.innerHTML = 'Get 30 Days Access &rarr;';
          monthlyBtn.onclick = () => startPayment('monthly');
        }
      } else if (curr === 'HRG') {
        if (weeklyPriceEl) weeklyPriceEl.innerHTML = '400 <span style="font-size:18px; font-weight:700;">Gold</span>';
        if (monthlyPriceEl) monthlyPriceEl.innerHTML = '1,000 <span style="font-size:18px; font-weight:700;">Gold</span>';
        if (methodNoticeEl) methodNoticeEl.innerHTML = '🪙 <b>Highrise Gold:</b> 400 Gold (Weekly) / 1,000 Gold (Monthly). Say contact <b>@shuvodip</b> on HR or DM on Instagram <a href="https://www.instagram.com/shuvodipray99/" target="_blank" style="color:var(--ink); font-weight:800; text-decoration:underline;">@shuvodipray99</a>.';
        if (weeklyBtn) {
          weeklyBtn.innerHTML = '🪙 Pay 400 Gold (Contact @shuvodip) &rarr;';
          weeklyBtn.onclick = () => openGoldModal('weekly', 400);
        }
        if (monthlyBtn) {
          monthlyBtn.innerHTML = '🪙 Pay 1,000 Gold (Contact @shuvodip) &rarr;';
          monthlyBtn.onclick = () => openGoldModal('monthly', 1000);
        }
      }
    }

    function openGoldModal(plan, gold) {
      const modal = document.getElementById('gold-modal');
      const planNameEl = document.getElementById('gold-modal-plan-name');
      const amountEl = document.getElementById('gold-modal-amount');
      if (planNameEl) planNameEl.innerText = (plan === 'weekly' ? 'Weekly Access (7 Days)' : 'Monthly Access (30 Days)');
      if (amountEl) amountEl.innerText = (gold === 400 ? '400 Highrise Gold' : '1,000 Highrise Gold');
      if (modal && typeof modal.showModal === 'function') {
        modal.showModal();
      } else {
        alert("To pay with " + gold + " Highrise Gold:\n\n1. Contact @shuvodip on Highrise\n2. DM on Instagram: https://www.instagram.com/shuvodipray99/\n3. Send your account email to activate instantly!");
      }
    }

    async function checkUserSubscription() {
      if (!currentUser) return;
      try {
        const res = await fetch('/api/subscription-status?user_id=' + encodeURIComponent(currentUser.id));
        const data = await res.json();
        if (data && data.success && data.subscription) {
          currentSubscription = data.subscription;
          applySubscriptionUI(data.subscription);
        }
      } catch (e) {
        console.warn("Could not check subscription:", e);
      }
    }

    function applySubscriptionUI(sub) {
      const isActive = sub && sub.is_active;
      const lockedBanner = document.getElementById('sub-locked-banner');
      const activeBanner = document.getElementById('sub-active-banner');
      const deployForm = document.getElementById('deploy-form');
      const submitBtn = document.getElementById('btn-submit-deploy');
      const submitText = document.getElementById('submit-text');

      const sbBadge = document.getElementById('sidebar-sub-badge');
      const sbDesc = document.getElementById('sidebar-sub-desc');
      const sbExpires = document.getElementById('sidebar-sub-expires');
      const sbActionBtn = document.getElementById('sidebar-sub-action-btn');

      if (isActive) {
        if (lockedBanner) lockedBanner.style.display = 'none';
        if (activeBanner) activeBanner.style.display = 'flex';
        if (deployForm) deployForm.classList.remove('form-locked-state');

        const activeTierEl = document.getElementById('sub-active-tier');
        const activeDaysEl = document.getElementById('sub-active-days');
        const tierName = (sub.tier || 'pro').toUpperCase();
        if (activeTierEl) activeTierEl.innerText = tierName + ' PLAN';

        let remainingTxt = '';
        if (sub.days_left > 0) {
          remainingTxt = sub.days_left + ' day' + (sub.days_left === 1 ? '' : 's') + ' (' + sub.hours_left + 'h)';
        } else {
          remainingTxt = sub.hours_left + ' hours';
        }
        if (activeDaysEl) activeDaysEl.innerText = remainingTxt;

        if (submitBtn) submitBtn.disabled = false;
        if (submitText) submitText.innerHTML = 'Deploy 24/7 Bot to Render &rarr;';

        if (sbBadge) {
          sbBadge.innerText = 'ACTIVE • ' + tierName;
          sbBadge.style.background = '#dcfce7';
          sbBadge.style.color = '#15803d';
          sbBadge.style.border = '1px solid #16a34a';
        }
        if (sbDesc) sbDesc.innerText = 'Your 24/7 Highrise bot hosting is fully activated.';
        if (sbExpires) sbExpires.innerText = remainingTxt + ' left';
        if (sbActionBtn) {
          sbActionBtn.innerText = 'Extend / Renew';
          sbActionBtn.style.background = '#0e0e0c';
          sbActionBtn.style.color = '#FFF48D';
        }
      } else {
        if (lockedBanner) lockedBanner.style.display = 'flex';
        if (activeBanner) activeBanner.style.display = 'none';
        if (deployForm) deployForm.classList.add('form-locked-state');

        if (submitBtn) submitBtn.disabled = false;
        if (submitText) submitText.innerHTML = 'Subscribe to Unlock Deployment 🔒';

        if (sbBadge) {
          const isExpired = sub && sub.status === 'expired';
          sbBadge.innerText = isExpired ? 'EXPIRED' : 'FREE TIER';
          sbBadge.style.background = isExpired ? '#fee2e2' : '#fef3c7';
          sbBadge.style.color = isExpired ? '#b91c1c' : '#92400e';
          sbBadge.style.border = isExpired ? '1px solid #dc2626' : '1px solid #d97706';
        }
        if (sbDesc) sbDesc.innerText = 'Active subscription is required to deploy and keep your bot 24/7 online.';
        if (sbExpires) sbExpires.innerText = '0 days remaining';
        if (sbActionBtn) {
          sbActionBtn.innerText = 'Upgrade to Pro';
          sbActionBtn.style.background = '#0e0e0c';
          sbActionBtn.style.color = '#FFF48D';
        }
      }
    }

    function scrollToPricing() {
      const el = document.getElementById('pricing-plans-section');
      if (el) {
        el.scrollIntoView({ behavior: 'smooth', block: 'center' });
        el.style.transform = 'scale(1.02)';
        el.style.transition = 'transform 0.3s ease';
        setTimeout(() => { el.style.transform = 'none'; }, 600);
      }
    }

    async function startPayment(planId) {
      if (!currentUser) {
        alert("Please sign in or create an account first to purchase a subscription.");
        return;
      }
      const currency = currentCurrency;
      const btn = document.getElementById('btn-plan-' + planId);
      const originalText = btn ? btn.innerText : '';
      if (btn) {
        btn.disabled = true;
        btn.innerText = 'Creating Order...';
      }

      try {
        const res = await fetch('/api/create-razorpay-order', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            plan_id: planId,
            currency: currency,
            user_id: currentUser.id
          })
        });
        const data = await res.json();
        if (!data || !data.success) {
          alert("Could not create Razorpay order: " + (data ? data.error : 'Unknown error'));
          if (btn) {
            btn.disabled = false;
            btn.innerText = originalText;
          }
          return;
        }

        const options = {
          key: data.key_id,
          amount: data.amount,
          currency: data.currency,
          name: "ZevRay Highrise DJ Bot",
          description: (planId === 'weekly' ? '7-Day' : '30-Day') + ' 24/7 Bot Hosting Access',
          order_id: data.order_id,
          prefill: {
            email: currentUser.email || '',
            name: (currentUser.user_metadata && (currentUser.user_metadata.full_name || currentUser.user_metadata.name)) || ''
          },
          theme: { color: "#0e0e0c" },
          handler: async function (response) {
            try {
              if (btn) btn.innerText = 'Verifying...';
              const vRes = await fetch('/api/verify-razorpay-payment', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                  razorpay_order_id: response.razorpay_order_id,
                  razorpay_payment_id: response.razorpay_payment_id,
                  razorpay_signature: response.razorpay_signature,
                  plan_id: planId,
                  currency: currency,
                  user_id: currentUser.id
                })
              });
              const vData = await vRes.json();
              if (vData && vData.success) {
                alert("🎉 Payment Successful! Your " + planId.toUpperCase() + " subscription is now active!");
                await checkUserSubscription();
              } else {
                alert("Payment verification issue: " + (vData ? vData.error : 'Verification error. Contact support.'));
              }
            } catch (vErr) {
              alert("Network error verifying payment: " + vErr.message);
            } finally {
              if (btn) {
                btn.disabled = false;
                btn.innerText = originalText;
              }
            }
          }
        };

        // When currency is USD: configure Razorpay modal to show PayPal only!
        if (currency === 'USD') {
          options.config = {
            display: {
              blocks: {
                paypal_block: {
                  name: "Pay with PayPal",
                  instruments: [
                    {
                      method: "wallet",
                      wallets: ["paypal"]
                    }
                  ]
                }
              },
              sequence: ["block.paypal_block"],
              preferences: {
                show_default_blocks: false
              }
            }
          };
        }

        if (typeof window.Razorpay === 'undefined') {
          alert("Razorpay checkout failed to load. Please check your internet connection.");
          if (btn) {
            btn.disabled = false;
            btn.innerText = originalText;
          }
          return;
        }

        const rzp = new window.Razorpay(options);
        rzp.on('payment.failed', function (resp) {
          alert("Payment failed or cancelled: " + (resp.error.description || resp.error.reason || 'Payment cancelled'));
          if (btn) {
            btn.disabled = false;
            btn.innerText = originalText;
          }
        });
        rzp.open();
      } catch (err) {
        alert("Checkout error: " + err.message);
        if (btn) {
          btn.disabled = false;
          btn.innerText = originalText;
        }
      }
    }

    function renderUserSession(user) {
      currentUser = user;
      const meta = user.user_metadata || {};
      const name = meta.full_name || meta.name || user.email.split('@')[0];
      const avatar = meta.avatar_url || meta.picture || '';

      const loginBtn = document.getElementById('nav-login-google-btn');
      if (loginBtn) loginBtn.style.display = 'none';

      const badge = document.getElementById('nav-user-badge');
      if (badge) badge.style.display = 'inline-flex';

      const avatarEl = document.getElementById('nav-user-avatar');
      if (avatarEl) {
        if (avatar) {
          avatarEl.src = avatar;
          avatarEl.style.display = 'inline-block';
        } else {
          avatarEl.style.display = 'none';
        }
      }

      const labelEl = document.getElementById('nav-user-label');
      if (labelEl) labelEl.innerText = name;

      // HIDE AUTH LOADING & AUTH GATE
      const loadingEl = document.getElementById('deploy-auth-loading');
      if (loadingEl) loadingEl.style.display = 'none';
      const gateEl = document.getElementById('deploy-auth-gate');
      if (gateEl) gateEl.style.display = 'none';

      // REVEAL PROTECTED DEPLOY STUDIO
      const gridLayout = document.getElementById('deploy-grid-layout');
      if (gridLayout) gridLayout.style.display = 'grid';

      const fleetBox = document.getElementById('user-fleet-box');
      if (fleetBox) fleetBox.style.display = 'block';

      // Load bot fleet, cloud config, and subscription status
      loadUserBots();
      loadUserConfigFromDb(user.id);
      checkUserSubscription();
      refreshBotStatus();
    }

    function renderLoggedOut() {
      currentUser = null;
      const loginBtn = document.getElementById('nav-login-google-btn');
      if (loginBtn) loginBtn.style.display = 'inline-flex';

      const badge = document.getElementById('nav-user-badge');
      if (badge) badge.style.display = 'none';

      // HIDE AUTH LOADING & DEPLOY STUDIO
      const loadingEl = document.getElementById('deploy-auth-loading');
      if (loadingEl) loadingEl.style.display = 'none';
      const gridLayout = document.getElementById('deploy-grid-layout');
      if (gridLayout) gridLayout.style.display = 'none';

      // SHOW AUTH GATE
      const gateEl = document.getElementById('deploy-auth-gate');
      if (gateEl) gateEl.style.display = 'block';

      const fleetBox = document.getElementById('user-fleet-box');
      if (fleetBox) fleetBox.style.display = 'none';

      const statusEl = document.getElementById('cloud-sync-status');
      if (statusEl) statusEl.innerText = 'Sign in to sync';
    }

    async function initUser() {
      if (!sb) {
        renderLoggedOut();
        return;
      }

      const { data: { session } } = await sb.auth.getSession();
      if (session && session.user) {
        renderUserSession(session.user);
      } else {
        renderLoggedOut();
      }

      sb.auth.onAuthStateChange((event, session) => {
        if (session && session.user) {
          renderUserSession(session.user);
        } else {
          renderLoggedOut();
        }
      });

      refreshBotStatus();
      loadWardrobeWeb();
    }
    initUser();
  </script>
</body>
</html>
"""

async def handle_landing_page(request: web.Request) -> web.Response:
    """Serve the Cloudstudio-inspired high-craft landing page on root /."""
    rendered = LANDING_HTML.replace("__SUPABASE_URL__", config.SUPABASE_URL).replace("__SUPABASE_ANON_KEY__", config.SUPABASE_ANON_KEY)
    return web.Response(
        text=rendered,
        content_type="text/html",
        headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
    )


async def handle_deploy_page(request: web.Request) -> web.Response:
    """Serve the dedicated 60-second cloud deployer and bot setup form on /deploy."""
    rendered = DEPLOY_HTML.replace("__SUPABASE_URL__", config.SUPABASE_URL).replace("__SUPABASE_ANON_KEY__", config.SUPABASE_ANON_KEY)
    return web.Response(
        text=rendered,
        content_type="text/html",
        headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
    )


async def handle_portal_page(request: web.Request) -> web.Response:
    """Backwards compatibility for /portal redirecting to /deploy."""
    return await handle_deploy_page(request)


async def handle_user_config_api(request: web.Request) -> web.Response:
    """API endpoint to get or save user bot credentials in Supabase database."""
    if request.method == "GET":
        user_id = request.query.get("user_id", "").strip()
        if not user_id:
            return web.json_response({"success": False, "error": "user_id is required"}, status=400)
        try:
            cfg = await db.get_user_config(user_id)
            return web.json_response({"success": True, "config": cfg or {}})
        except Exception as e:
            return web.json_response({"success": False, "error": str(e)}, status=500)

    elif request.method == "POST":
        try:
            data = await request.json()
            user_id = str(data.get("user_id", "")).strip()
            config_data = data.get("config", {})
            if not user_id:
                return web.json_response({"success": False, "error": "user_id is required"}, status=400)
            success = await db.save_user_config(user_id, config_data)
            return web.json_response({"success": success})
        except Exception as e:
            return web.json_response({"success": False, "error": str(e)}, status=500)


async def handle_bot_health_check(request: web.Request) -> web.Response:
    """Proxy health check to verify live connectivity and latency to a bot endpoint."""
    url = request.query.get("url", "").strip()
    if not url or url.startswith("/") or "127.0.0.1" in url or "localhost" in url:
        # Check current server health directly
        try:
            h_resp = await handle_health(request)
            return web.json_response({
                "online": True,
                "latency_ms": 1,
                "status": 200,
                "data": {"status": "OK"}
            })
        except Exception as e:
            return web.json_response({
                "online": False,
                "latency_ms": 1,
                "error": str(e)
            })

    t0 = asyncio.get_event_loop().time()
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(url, timeout=aiohttp.ClientTimeout(total=5)) as resp:
                elapsed_ms = int((asyncio.get_event_loop().time() - t0) * 1000)
                if resp.status == 200:
                    try:
                        data = await resp.json()
                    except Exception:
                        data = {}
                    return web.json_response({
                        "online": True,
                        "latency_ms": elapsed_ms,
                        "status": resp.status,
                        "data": data
                    })
                else:
                    return web.json_response({
                        "online": False,
                        "latency_ms": elapsed_ms,
                        "status": resp.status
                    })
    except Exception as e:
        elapsed_ms = int((asyncio.get_event_loop().time() - t0) * 1000)
        return web.json_response({
            "online": False,
            "latency_ms": elapsed_ms,
            "error": str(e)
        })

async def handle_user_bots_api(request: web.Request) -> web.Response:
    """Fetch all bots deployed by a specific authenticated user from Supabase."""
    user_id = request.query.get("user_id", "").strip()
    if not user_id:
        return web.json_response({"success": False, "error": "user_id parameter is required"}, status=400)
    try:
        bots = await db.get_user_bots_from_db(user_id)
        return web.json_response({"success": True, "bots": bots})
    except Exception as e:
        logger.error(f"[API] Failed to fetch user bots: {e}")
        return web.json_response({"success": False, "error": str(e)}, status=500)


# ---------------- SUBSCRIPTION & PAYMENT API ENDPOINTS ----------------

async def handle_subscription_status(request: web.Request) -> web.Response:
    """Return active subscription details, plan tier, and remaining days for a user."""
    user_id = request.query.get("user_id", "").strip()
    if not user_id:
        return web.json_response({"success": False, "error": "user_id is required"}, status=400)
    try:
        sub = await db.get_user_subscription(user_id)
        return web.json_response({"success": True, "subscription": sub})
    except Exception as e:
        logger.error(f"[API] Error checking subscription status: {e}")
        return web.json_response({"success": False, "error": str(e)}, status=500)


async def handle_create_razorpay_order(request: web.Request) -> web.Response:
    """Create a one-time product order via Razorpay Orders API (INR or USD)."""
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"success": False, "error": "Invalid JSON payload."}, status=400)

    plan_id = str(data.get("plan_id", "")).lower().strip()
    currency = str(data.get("currency", "INR")).upper().strip()
    user_id = str(data.get("user_id", "")).strip()

    if not user_id:
        return web.json_response({"success": False, "error": "User authentication required. Please sign in."}, status=401)
    if plan_id not in ("weekly", "monthly"):
        return web.json_response({"success": False, "error": "Invalid plan selected. Choose weekly or monthly."}, status=400)
    if currency not in ("INR", "USD"):
        return web.json_response({"success": False, "error": "Invalid currency. Must be INR or USD."}, status=400)

    if not config.RAZORPAY_KEY_ID or not config.RAZORPAY_KEY_SECRET:
        return web.json_response({
            "success": False,
            "error": "Razorpay payment keys are not configured on the server. Please add RAZORPAY_KEY_ID and RAZORPAY_KEY_SECRET to environment."
        }, status=500)

    # Compute exact amount in smallest currency subunit (paise for INR, cents for USD)
    if currency == "INR":
        amount_val = config.PRICE_WEEKLY_INR if plan_id == "weekly" else config.PRICE_MONTHLY_INR
        subunits = int(amount_val * 100)
    else:
        amount_val = config.PRICE_WEEKLY_USD if plan_id == "weekly" else config.PRICE_MONTHLY_USD
        subunits = int(round(amount_val * 100))

    receipt = f"rcpt_{plan_id[:4]}_{user_id[:8]}_{int(time.time())}"
    order_payload = {
        "amount": subunits,
        "currency": currency,
        "receipt": receipt,
        "notes": {
            "user_id": user_id,
            "plan_id": plan_id,
            "currency": currency,
            "product": f"Highrise DJ Bot 24/7 ({plan_id.title()} Plan)"
        }
    }

    import base64
    auth_str = f"{config.RAZORPAY_KEY_ID}:{config.RAZORPAY_KEY_SECRET}"
    auth_header = base64.b64encode(auth_str.encode("utf-8")).decode("utf-8")
    headers = {
        "Authorization": f"Basic {auth_header}",
        "Content-Type": "application/json"
    }

    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(
                "https://api.razorpay.com/v1/orders",
                headers=headers,
                json=order_payload,
                timeout=aiohttp.ClientTimeout(total=15)
            ) as resp:
                resp_json = await resp.json()
                if resp.status not in (200, 201):
                    err_msg = resp_json.get("error", {}).get("description") or str(resp_json)
                    logger.error(f"[Razorpay] Order creation failed ({resp.status}): {err_msg}")
                    return web.json_response({"success": False, "error": f"Razorpay error: {err_msg}"}, status=400)

                order_id = resp_json.get("id")
                return web.json_response({
                    "success": True,
                    "order_id": order_id,
                    "key_id": config.RAZORPAY_KEY_ID,
                    "amount": subunits,
                    "currency": currency,
                    "plan_id": plan_id,
                    "display_amount": amount_val
                })
    except Exception as e:
        logger.error(f"[Razorpay] Network exception during order creation: {e}")
        return web.json_response({"success": False, "error": f"Failed to connect to Razorpay: {e}"}, status=500)


async def handle_verify_razorpay_payment(request: web.Request) -> web.Response:
    """Verify HMAC SHA256 payment signature and activate user's subscription."""
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"success": False, "error": "Invalid JSON payload."}, status=400)

    order_id = str(data.get("razorpay_order_id", "")).strip()
    payment_id = str(data.get("razorpay_payment_id", "")).strip()
    signature = str(data.get("razorpay_signature", "")).strip()
    plan_id = str(data.get("plan_id", "weekly")).lower().strip()
    currency = str(data.get("currency", "INR")).upper().strip()
    user_id = str(data.get("user_id", "")).strip()

    if not order_id or not payment_id or not signature or not user_id:
        return web.json_response({"success": False, "error": "Missing payment verification parameters."}, status=400)

    if not config.RAZORPAY_KEY_SECRET:
        return web.json_response({"success": False, "error": "Server payment secret not configured."}, status=500)

    import hmac
    import hashlib
    msg = f"{order_id}|{payment_id}".encode("utf-8")
    expected_sig = hmac.new(config.RAZORPAY_KEY_SECRET.encode("utf-8"), msg, hashlib.sha256).hexdigest()

    if not hmac.compare_digest(expected_sig, signature):
        logger.warning(f"[Razorpay] Signature mismatch for order {order_id}, payment {payment_id}")
        return web.json_response({"success": False, "error": "Payment verification failed. Invalid signature."}, status=400)

    amount = config.PRICE_WEEKLY_INR if (currency == "INR" and plan_id == "weekly") else (
        config.PRICE_MONTHLY_INR if currency == "INR" else (
            config.PRICE_WEEKLY_USD if plan_id == "weekly" else config.PRICE_MONTHLY_USD
        )
    )

    updated_sub = await db.activate_subscription(
        user_id=user_id,
        plan_id=plan_id,
        currency=currency,
        amount=amount,
        gateway="razorpay",
        payment_id=payment_id,
        order_id=order_id
    )

    logger.info(f"[Razorpay] Verified payment {payment_id} for user {user_id}. Plan: {plan_id} ({currency} {amount})")
    return web.json_response({
        "success": True,
        "message": f"Successfully activated {plan_id.title()} subscription!",
        "subscription": updated_sub
    })


async def handle_deploy_render(request: web.Request) -> web.Response:
    """Automated backend API to validate credentials and deploy a web service on buyer's Render account."""
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"success": False, "error": "Invalid JSON payload."}, status=400)

    render_key = str(data.get("render_api_key", "")).strip()
    cron_key = str(data.get("cron_api_key", "")).strip()
    highrise_token = str(data.get("highrise_token", "")).strip()
    raw_room_id = str(data.get("room_id", "")).strip()
    room_owner = str(data.get("room_owner", "")).strip().lstrip("@")
    room_title = str(data.get("room_title", "the room")).strip() or "the room"
    bot_name = str(data.get("bot_name", "")).strip()
    user_id = str(data.get("user_id", "")).strip() or None

    # Paywall verification: require active subscription to deploy or manage bot
    if user_id:
        sub = await db.get_user_subscription(user_id)
        if not sub.get("is_active"):
            return web.json_response({
                "success": False,
                "error": "Active subscription required. Please choose a weekly (₹78 / $1.30) or monthly (₹479 / $5.70) plan to host your 24/7 bot."
            }, status=403)
    else:
        return web.json_response({
            "success": False,
            "error": "Authentication required. Please sign in and activate your subscription to deploy your 24/7 bot."
        }, status=401)

    if not render_key:
        return web.json_response({"success": False, "error": "Render API Key is required."}, status=400)
    if not highrise_token:
        return web.json_response({"success": False, "error": "Highrise Bot API Token is required."}, status=400)
    if not raw_room_id:
        return web.json_response({"success": False, "error": "Highrise Room ID or URL is required."}, status=400)

    # Extract 24-character hexadecimal ID from raw input or URL
    match = re.search(r"[0-9a-f]{24}", raw_room_id.lower())
    if not match:
        return web.json_response({
            "success": False,
            "error": "Could not find a valid 24-character Highrise Room ID. Example format: 64005ecfb3d3644258e0040e"
        }, status=400)
    room_id = match.group(0)

    # Build safe unique slug for Render service name
    if bot_name:
        slug = re.sub(r"[^a-z0-9-]", "", bot_name.lower().replace(" ", "-"))[:28]
    else:
        owner_slug = re.sub(r"[^a-z0-9-]", "", room_owner.lower()) if room_owner else "dj"
        slug = f"hrbot-{owner_slug[:10]}-{room_id[-6:]}"

    headers = {
        "Authorization": f"Bearer {render_key}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }

    async with aiohttp.ClientSession() as session:
        # Step 1: Validate Render API Key & Retrieve Owner ID
        try:
            async with session.get("https://api.render.com/v1/owners", headers=headers, timeout=aiohttp.ClientTimeout(total=15)) as resp:
                if resp.status in (401, 403):
                    return web.json_response({
                        "success": False,
                        "error": "Invalid Render API Key. Please verify your API key from Render.com -> Account Settings -> API Keys."
                    }, status=401)
                if resp.status != 200:
                    err_txt = await resp.text()
                    return web.json_response({
                        "success": False,
                        "error": f"Render API error ({resp.status}): {err_txt}"
                    }, status=400)
                owners_data = await resp.json()
        except Exception as e:
            return web.json_response({"success": False, "error": f"Failed to connect to Render API: {e}"}, status=500)

        if not owners_data:
            return web.json_response({"success": False, "error": "No Render owner account found for this API key."}, status=400)

        first_owner = owners_data[0]
        owner_id = first_owner.get("owner", {}).get("id") or first_owner.get("id")

        # Step 2: Create Web Service via Render API
        env_vars_list = [
            {"key": "PYTHON_VERSION", "value": "3.11.9"},
            {"key": "API_TOKEN", "value": highrise_token},
            {"key": "ROOM_ID", "value": room_id},
            {"key": "ROOM_OWNER", "value": room_owner or "owner"},
            {"key": "ROOM_TITLE", "value": room_title},
            {"key": "BOT_PREFIX", "value": "!"},
            {"key": "AUTOPLAY_ENABLED", "value": "true"},
            {"key": "SUPABASE_URL", "value": config.SUPABASE_URL},
            {"key": "SUPABASE_KEY", "value": config.SUPABASE_KEY},
            {"key": "SUPABASE_ANON_KEY", "value": config.SUPABASE_ANON_KEY},
        ]

        create_payload = {
            "type": "web_service",
            "name": slug,
            "ownerId": owner_id,
            "repo": "https://github.com/subhadipray99/raydjbot",
            "branch": "main",
            "autoDeploy": "yes",
            "serviceDetails": {
                "env": "python",
                "plan": "free",
                "region": "oregon",
                "healthCheckPath": "/health",
                "envSpecificDetails": {
                    "buildCommand": "pip install -r requirements.txt",
                    "startCommand": "python main.py",
                },
                "envVars": env_vars_list,
            },
            "envVars": env_vars_list,
        }

        try:
            async with session.post("https://api.render.com/v1/services", headers=headers, json=create_payload, timeout=aiohttp.ClientTimeout(total=20)) as resp:
                resp_json = await resp.json()
                already_existed = False

                if resp.status not in (200, 201):
                    err_msg = resp_json.get("message") or str(resp_json)
                    # Handle duplicate/existing service gracefully
                    if "already in use" in err_msg.lower() or "already exists" in err_msg.lower() or resp.status == 409:
                        already_existed = True
                        logger.info(f"Render service '{slug}' already exists. Resolving existing service details...")
                        srv_id = ""
                        srv_name = slug
                        srv_url = f"https://{slug}.onrender.com"

                        # Query Render services list to find the exact service ID and URL
                        try:
                            async with session.get("https://api.render.com/v1/services?limit=100", headers=headers, timeout=aiohttp.ClientTimeout(total=15)) as srv_list_resp:
                                if srv_list_resp.status == 200:
                                    srv_list_data = await srv_list_resp.json()
                                    for item in srv_list_data:
                                        svc = item.get("service") if isinstance(item, dict) and "service" in item else item
                                        if svc.get("name") == slug:
                                            srv_id = svc.get("id", "")
                                            srv_name = svc.get("name", slug)
                                            srv_url = svc.get("serviceDetails", {}).get("url") or f"https://{srv_name}.onrender.com"
                                            logger.info(f"Found existing Render service ID: {srv_id}, URL: {srv_url}")
                                            break
                        except Exception as srv_find_err:
                            logger.warning(f"Could not list services from Render: {srv_find_err}")
                    else:
                        return web.json_response({
                            "success": False,
                            "error": f"Render rejected service creation: {err_msg}"
                        }, status=400)
                else:
                    srv_data = resp_json
                    srv_id = srv_data.get("id", "")
                    srv_name = srv_data.get("name", slug)
                    srv_url = srv_data.get("serviceDetails", {}).get("url") or f"https://{srv_name}.onrender.com"

                # Step 3: Firmly commit environment variables via dedicated endpoint
                if srv_id:
                    try:
                        await session.put(
                            f"https://api.render.com/v1/services/{srv_id}/env-vars",
                            headers=headers,
                            json=env_vars_list,
                            timeout=aiohttp.ClientTimeout(total=10),
                        )
                        logger.info(f"Successfully synced env vars to Render service {srv_id}")
                    except Exception as ev_err:
                        logger.warning(f"Secondary env-vars sync notice: {ev_err}")

                    # If service already existed, trigger a redeploy so latest code/env vars apply
                    if already_existed:
                        try:
                            await session.post(
                                f"https://api.render.com/v1/services/{srv_id}/deploys",
                                headers=headers,
                                json={"clearCache": "do_not_clear"},
                                timeout=aiohttp.ClientTimeout(total=10),
                            )
                            logger.info(f"Triggered re-deploy for existing service {srv_name} ({srv_id})")
                        except Exception as dep_err:
                            logger.debug(f"Redeploy trigger notice: {dep_err}")

                # Step 4: Automatically enroll in 10-minute master keep-alive network
                register_bot_url(srv_url)

                # Step 4b: Record bot deployment in Supabase bots table
                try:
                    bot_record = {
                        "room_id": room_id,
                        "room_owner": room_owner or "owner",
                        "room_title": room_title,
                        "render_service_id": srv_id,
                        "render_service_name": srv_name,
                        "render_service_url": srv_url,
                        "radio_stream_url": f"{srv_url}/radio.mp3",
                        "health_url": f"{srv_url}/health",
                        "is_active": True,
                    }
                    if user_id:
                        bot_record["user_id"] = user_id
                    await db.register_bot_in_db(bot_record)
                except Exception as db_err:
                    logger.warning(f"Failed to queue db.register_bot_in_db: {db_err}")

                # Step 5: If buyer provided personal cron-job.org API key, automatically create the 10-min job
                cron_job_created = False
                cron_job_notice = ""
                if cron_key:
                    try:
                        cron_payload = {
                            "job": {
                                "title": f"Highrise DJ Bot ({slug})",
                                "url": f"{srv_url}/health",
                                "enabled": True,
                                "saveResponses": True,
                                "requestMethod": 0,
                                "schedule": {
                                    "timezone": "UTC",
                                    "hours": [-1],
                                    "mdays": [-1],
                                    "months": [-1],
                                    "wdays": [-1],
                                    "minutes": [0, 10, 20, 30, 40, 50],
                                },
                            }
                        }
                        cron_headers = {
                            "Authorization": f"Bearer {cron_key}",
                            "Content-Type": "application/json",
                        }
                        async with session.put(
                            "https://api.cron-job.org/jobs",
                            headers=cron_headers,
                            json=cron_payload,
                            timeout=aiohttp.ClientTimeout(total=15),
                        ) as c_resp:
                            if c_resp.status in (200, 201):
                                cron_job_created = True
                                logger.info(f"Successfully auto-created 10-min cron job for {slug} on cron-job.org")
                            else:
                                c_txt = await c_resp.text()
                                cron_job_notice = f"cron-job.org status {c_resp.status}"
                                logger.warning(f"cron-job.org returned {c_resp.status}: {c_txt}")
                    except Exception as ce:
                        cron_job_notice = str(ce)
                        logger.warning(f"cron-job.org API exception: {ce}")

                return web.json_response({
                    "success": True,
                    "service_id": srv_id,
                    "service_name": srv_name,
                    "service_url": srv_url,
                    "player_url": f"{srv_url}/player",
                    "health_url": f"{srv_url}/health",
                    "radio_url": f"{srv_url}/radio.mp3",
                    "cron_job_created": cron_job_created,
                    "cron_job_notice": cron_job_notice,
                    "master_pinger_enrolled": True,
                    "already_existed": already_existed,
                    "message": f"Connected to existing Render service '{srv_name}'. Bot credentials and keep-alive updated!" if already_existed else "Bot container created successfully on Render."
                })
        except Exception as e:
            return web.json_response({"success": False, "error": f"Error communicating with Render: {e}"}, status=500)


STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")


def _create_static_file_handler(file_path: str):
    async def _handler(request: web.Request) -> web.StreamResponse:
        if os.path.isfile(file_path):
            return web.FileResponse(file_path)
        return web.Response(status=404, text="Not Found")
    return _handler


def create_app() -> web.Application:
    app = web.Application()
    app.router.add_get("/", handle_root)

    # Static files and Favicons
    if os.path.isdir(STATIC_DIR):
        app.router.add_static("/static/", path=STATIC_DIR, name="static")
        for fav_file in [
            "favicon.ico",
            "favicon-16x16.png",
            "favicon-32x32.png",
            "apple-touch-icon.png",
            "android-chrome-192x192.png",
            "android-chrome-512x512.png",
            "site.webmanifest",
            "hr-logo.jpg",
        ]:
            fpath = os.path.join(STATIC_DIR, fav_file)
            if os.path.isfile(fpath):
                app.router.add_get(f"/{fav_file}", _create_static_file_handler(fpath))

    app.router.add_get("/status", handle_status_api)
    app.router.add_get("/api/status", handle_status_api)
    app.router.add_get("/health", handle_health)
    app.router.add_get("/player", handle_player_page)
    app.router.add_get("/portal", handle_portal_page)
    app.router.add_get("/deploy", handle_deploy_page)
    app.router.add_post("/api/deploy-render", handle_deploy_render)
    app.router.add_get("/api/subscription-status", handle_subscription_status)
    app.router.add_post("/api/create-razorpay-order", handle_create_razorpay_order)
    app.router.add_post("/api/verify-razorpay-payment", handle_verify_razorpay_payment)
    app.router.add_get("/api/user-bots", handle_user_bots_api)
    app.router.add_get("/api/user-config", handle_user_config_api)
    app.router.add_post("/api/user-config", handle_user_config_api)
    app.router.add_get("/api/bot-health-check", handle_bot_health_check)
    app.router.add_get("/api/player-state", handle_player_state)
    app.router.add_get("/api/casino", handle_casino_api)
    app.router.add_get("/api/bot-wardrobe", handle_bot_wardrobe_api)
    app.router.add_post("/api/bot-outfit", handle_bot_outfit_post)
    app.router.add_get("/audio/search", handle_audio_search)
    app.router.add_get("/audio/thumb", handle_audio_thumb)
    app.router.add_get("/audio/prepare", handle_audio_prepare)
    app.router.add_get("/audio/ready-catalog", handle_audio_ready_catalog)
    app.router.add_get("/audio/info", handle_audio_info)
    app.router.add_get("/audio/play.mp3", handle_audio_play_query)
    app.router.add_get("/audio/play", handle_audio_play_query)
    app.router.add_get("/audio/current.mp3", handle_audio_current)
    app.router.add_get("/audio/current", handle_audio_current)
    app.router.add_get("/radio.mp3", handle_radio_stream)
    app.router.add_get("/radio", handle_radio_stream)
    app.router.add_get("/stream.mp3", handle_radio_stream)
    app.router.add_get("/debug/logs", handle_debug_logs)
    app.router.add_get("/debug/download", handle_debug_download)
    return app


async def start_web_server(port: int) -> web.AppRunner:
    music_manager.start()
    broadcaster.start()
    asyncio.create_task(run_self_pinger_loop())
    asyncio.create_task(run_mesh_keepalive_loop())
    asyncio.create_task(_prewarm_starter_catalog_loop())
    app = create_app()
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    logger.info(f"[Web] Keep-alive Web Server listening on http://0.0.0.0:{port}")
    return runner
