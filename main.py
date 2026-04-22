import json
import os
import asyncio
import time
import logging
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Optional

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse, FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

# ── paths ────────────────────────────────────────────────────────────────────
BASE_DIR   = Path(__file__).parent
DATA_DIR   = Path(os.environ.get("SMC_DATA_DIR", BASE_DIR / "data"))
DATA_FILE  = DATA_DIR / "sub.json"
OUTPUT_DIR = DATA_DIR / "output"
PLAYLIST   = OUTPUT_DIR / "playlist.m3u"
STATE_FILE = OUTPUT_DIR / "state.json"
LOG_FILE   = DATA_DIR / "server.log"
STREAMLINK_CONF = DATA_DIR / "streamlink.conf"

DATA_DIR.mkdir(parents=True, exist_ok=True)
OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

# ── logging ───────────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    handlers=[
        logging.FileHandler(LOG_FILE, encoding="utf-8"),
        logging.StreamHandler(),
    ],
)
log = logging.getLogger("smc")

# ── init sub.json if missing ──────────────────────────────────────────────────
if not DATA_FILE.exists():
    DATA_FILE.write_text("[]")

# ── streamlink.conf — parse and prepare at startup ───────────────────────────
def _parse_cookies(raw: str) -> dict:
    cookies = {}
    for part in raw.split(";"):
        part = part.strip()
        if "=" in part:
            k, _, v = part.partition("=")
            cookies[k.strip()] = v.strip()
    return cookies

def _load_conf():
    """Parse streamlink.conf, return ready-to-use (bilibili_cookies, plugin_dirs)."""
    bilibili_cookies: dict = {}
    plugin_dirs: list = []

    if not STREAMLINK_CONF.exists():
        STREAMLINK_CONF.write_text(
            "# streamlink-m3u-converter 配置文件\n"
            "# 修改后重启服务生效\n"
            "\n"
            "# 哔哩哔哩 Cookie（用于获取高清流，仅对 bilibili.com 直播生效）\n"
            "# 从浏览器 DevTools -> Network -> 任意 B 站请求 -> Request Headers -> Cookie 复制\n"
            "# 至少需要：SESSDATA、bili_jct、DedeUserID\n"
            "# bilibili-cookie=SESSDATA=xxxx; bili_jct=xxxx; DedeUserID=xxxx\n"
            "\n"
            "# 外部插件目录（用于加载 streamlink 不内置支持的平台插件，如斗鱼）\n"
            "# 填写插件文件所在目录的绝对路径，插件需自行获取\n"
            "# 多个目录用英文逗号分隔\n"
            "# plugin-dirs=/absolute/path/to/your/plugins\n",
            encoding="utf-8",
        )
        log.info("streamlink.conf created at %s", STREAMLINK_CONF)
        return bilibili_cookies, plugin_dirs

    raw_conf = {}
    for line in STREAMLINK_CONF.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" in line:
            key, _, val = line.partition("=")
            raw_conf[key.strip()] = val.strip()

    if "bilibili-cookie" in raw_conf:
        bilibili_cookies = _parse_cookies(raw_conf["bilibili-cookie"])
        log.info("  bilibili-cookie: loaded (%d keys: %s)",
                 len(bilibili_cookies), ", ".join(bilibili_cookies.keys()))

    if "plugin-dirs" in raw_conf:
        for d in raw_conf["plugin-dirs"].split(","):
            d = d.strip()
            if d:
                plugin_dirs.append(d)
                log.info("  plugin-dirs: %s", d)

    return bilibili_cookies, plugin_dirs

log.info("loading streamlink.conf ...")
_bilibili_cookies, _plugin_dirs = _load_conf()

def apply_conf_to_session(session, url: str = ""):
    """Apply pre-parsed conf to a streamlink session."""
    if _bilibili_cookies and "bilibili.com" in url:
        session.set_option("http-cookies", _bilibili_cookies)
    for d in _plugin_dirs:
        session.plugins.load_path(d)

app = FastAPI()

# ── in-memory generation state ────────────────────────────────────────────────
gen_state: dict = {"running": False}
_gen_lock = asyncio.Lock()

# ── models ────────────────────────────────────────────────────────────────────
class Channel(BaseModel):
    id: str
    name: str
    url: str
    logo: Optional[str] = ""
    group: Optional[str] = "默认"

# ── streamlink helper (blocking, run in thread) ───────────────────────────────
def get_stream_info(url: str) -> dict:
    """Returns {"real_url": str|None, "title": str|None}"""
    # build log lines in-thread, emit as single call to avoid interleaving
    lines = []
    level = "info"

    def emit():
        block = "\n".join(lines)
        if level == "warning":
            log.warning("%s", block)
        else:
            log.info("%s", block)

    try:
        import streamlink as sl
        session = sl.Streamlink()
        apply_conf_to_session(session, url)

        plugin_name, plugin_cls, resolved_url = session.resolve_url(url)
        plugin = plugin_cls(session, resolved_url)

        # streams() triggers full page parse — metadata must be fetched after
        streams = plugin.streams()

        title = None
        try: title = plugin.get_title() or None
        except Exception: pass

        lines.append(f"┌─ {url}")
        lines.append(f"│  plugin   : {plugin_name}")
        lines.append(f"│  title    : {title or '(none)'}")

        if not streams:
            lines.append("│  status   : OFFLINE — no streams returned")
            lines.append("└─")
            emit()
            return {"real_url": None, "title": title}

        quality_list = sorted(streams.keys())
        lines.append(f"│  qualities: {', '.join(quality_list)}")

        chosen_quality = None
        chosen_stream  = None
        for quality in ("best", "1080p", "720p", "480p", "360p", "worst"):
            if quality in streams:
                s = streams[quality]
                if hasattr(s, "url"):
                    chosen_quality = quality
                    chosen_stream  = s
                    break

        if chosen_stream is None:
            lines.append("│  status   : OFFLINE — no usable stream URL in results")
            lines.append("└─")
            emit()
            return {"real_url": None, "title": title, "author": author,
                    "category": category, "live_id": live_id}

        real_url = chosen_stream.url
        url_display = real_url if len(real_url) <= 120 else real_url[:117] + "..."
        lines.append("│  status   : ONLINE")
        lines.append(f"│  selected : {chosen_quality}")
        lines.append(f"│  real_url : {url_display}")
        lines.append("└─")
        emit()
        return {"real_url": real_url, "title": title}

    except Exception as e:
        level = "warning"
        lines.append(f"┌─ {url}")
        lines.append("│  status   : ERROR")
        lines.append(f"│  reason   : {e}")
        lines.append("└─")
        emit()
        return {"real_url": None, "title": None}


# ── SSE generator ─────────────────────────────────────────────────────────────
async def generate_playlist_sse():
    global gen_state
    if _gen_lock.locked():
        log.warning("generation already running, rejected duplicate request")
        yield "data: {\"type\":\"error\",\"msg\":\"already running\"}\n\n"
        return
    async with _gen_lock:

        subs = json.loads(DATA_FILE.read_text())
        total = len(subs)
        gen_state = {"running": True, "total": total, "done": 0}
        gen_start = time.time()

        log.info("=" * 60)
        log.info("generation started — %d channels", total)
        for i, ch in enumerate(subs):
            log.info("  [%02d] %s  %s", i + 1, ch.get("name", ""), ch.get("url", ""))

        yield f"data: {json.dumps({'type':'start','total':total})}\n\n"

        loop = asyncio.get_event_loop()
        executor = ThreadPoolExecutor(max_workers=6)

        # kick off all fetches concurrently, preserve order via list of futures
        start_times = [time.time()] * total
        futs = []
        for i, ch in enumerate(subs):
            start_times[i] = time.time()
            futs.append(loop.run_in_executor(executor, get_stream_info, ch["url"]))

        results = []
        # await each future in original order → status tab + m3u both match sub.json order
        for i, (ch, fut) in enumerate(zip(subs, futs)):
            info    = await fut
            elapsed = round(time.time() - start_times[i], 1)
            real_url = info["real_url"]
            status   = "online" if real_url else "offline"
            entry = {
                "id":       ch.get("id", str(i)),
                "name":     ch["name"],
                "title":    info["title"] or ch["name"],
                "url":      ch["url"],
                "logo":     ch.get("logo", ""),
                "group":    ch.get("group", "默认"),
                "real_url": real_url,
                "status":   status,
                "elapsed":  elapsed,
            }
            results.append(entry)
            gen_state["done"] += 1
            progress = round(gen_state["done"] / total * 100)

            status_tag = "ONLINE " if status == "online" else "OFFLINE"
            log.info("[%02d/%02d] %s  %-20s  %.1fs  title=%r",
                     gen_state["done"], total, status_tag, ch.get("name", ""), elapsed, entry["title"])

            payload = {
                "type":     "progress",
                "progress": progress,
                "done":     gen_state["done"],
                "total":    total,
                "channel": {
                    "id":       entry["id"],
                    "name":     entry["name"],
                    "title":    entry["title"],
                    "status":   entry["status"],
                    "elapsed":  entry["elapsed"],
                }
            }
            yield f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"

        # write playlist
        online = [r for r in results if r["real_url"]]
        lines = ["#EXTM3U"]
        for r in online:
            lines.append(
                f'#EXTINF:-1 tvg-id="{r["url"]}" tvg-logo="{r["logo"]}" '
                f'group-title="{r["group"]}",{r["title"]}'
            )
            lines.append(r["real_url"])
        PLAYLIST.write_text("\n".join(lines), encoding="utf-8")

        # write state
        state = {
            "generated_at": datetime.now().isoformat(timespec="seconds"),
            "total": total,
            "online": len(online),
            "offline": total - len(online),
            "channels": results,
        }
        STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2))

        total_elapsed = round(time.time() - gen_start, 1)
        log.info("generation finished — online=%d offline=%d total_time=%.1fs",
                 len(online), total - len(online), total_elapsed)
        log.info("playlist written: %s", PLAYLIST)
        log.info("=" * 60)

        yield f"data: {json.dumps({'type':'done','online':len(online),'offline':total-len(online),'generated_at':state['generated_at']}, ensure_ascii=False)}\n\n"
        executor.shutdown(wait=False)

# ── API routes ────────────────────────────────────────────────────────────────
@app.get("/api/generate")
async def generate():
    return StreamingResponse(
        generate_playlist_sse(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )

@app.get("/api/subs")
async def get_subs():
    return json.loads(DATA_FILE.read_text())

@app.post("/api/subs")
async def save_subs(channels: list[Channel]):
    DATA_FILE.write_text(
        json.dumps([c.model_dump() for c in channels], ensure_ascii=False, indent=2)
    )
    return {"ok": True}

@app.get("/api/state")
async def get_state():
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text())
    return {}

@app.get("/output/playlist.m3u")
async def get_playlist():
    if not PLAYLIST.exists():
        raise HTTPException(404, "尚未生成订阅文件")
    return FileResponse(PLAYLIST, media_type="application/x-mpegURL", filename="playlist.m3u")

# ── frontend ──────────────────────────────────────────────────────────────────
@app.get("/", response_class=HTMLResponse)
async def index():
    return (BASE_DIR / "index.html").read_text(encoding="utf-8")