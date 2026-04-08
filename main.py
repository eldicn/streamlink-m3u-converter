import json
import asyncio
import time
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
DATA_FILE  = BASE_DIR / "sub.json"
OUTPUT_DIR = BASE_DIR / "output"
PLAYLIST   = OUTPUT_DIR / "playlist.m3u"
STATE_FILE = OUTPUT_DIR / "state.json"

OUTPUT_DIR.mkdir(exist_ok=True)

# ── init sub.json if missing ──────────────────────────────────────────────────
if not DATA_FILE.exists():
    DATA_FILE.write_text("[]")

app = FastAPI()

# ── in-memory generation state ────────────────────────────────────────────────
gen_state: dict = {"running": False}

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
    try:
        import streamlink as sl
        session = sl.Streamlink()
        streams = session.streams(url)
        if not streams:
            return {"real_url": None, "title": None}
        # try to get title via plugin
        title = None
        try:
            plugin_cls, options, resolved_url = session.resolve_url(url)
            plugin = plugin_cls(session, resolved_url)
            title = plugin.get_title()
        except Exception:
            pass
        for quality in ("best", "1080p", "720p", "480p", "360p", "worst"):
            if quality in streams:
                s = streams[quality]
                if hasattr(s, "url"):
                    return {"real_url": s.url, "title": title}
        return {"real_url": None, "title": title}
    except Exception:
        return {"real_url": None, "title": None}

# ── SSE generator ─────────────────────────────────────────────────────────────
async def generate_playlist_sse():
    global gen_state
    if gen_state.get("running"):
        yield "data: {\"type\":\"error\",\"msg\":\"already running\"}\n\n"
        return

    subs = json.loads(DATA_FILE.read_text())
    total = len(subs)
    gen_state = {"running": True, "total": total, "done": 0}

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
        title    = info["title"] or ch["name"]
        status   = "online" if real_url else "offline"
        entry = {
            "id":      ch.get("id", str(i)),
            "name":    ch["name"],
            "title":   title,
            "url":     ch["url"],
            "logo":    ch.get("logo", ""),
            "group":   ch.get("group", "默认"),
            "real_url": real_url,
            "status":  status,
            "elapsed": elapsed,
        }
        results.append(entry)
        gen_state["done"] += 1
        progress = round(gen_state["done"] / total * 100)
        payload = {
            "type":    "progress",
            "progress": progress,
            "done":    gen_state["done"],
            "total":   total,
            "channel": {
                "id":      entry["id"],
                "name":    entry["name"],
                "title":   entry["title"],
                "status":  entry["status"],
                "elapsed": entry["elapsed"],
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
    gen_state["running"] = False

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