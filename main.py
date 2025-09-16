import os, json, time, subprocess, pathlib, threading, sqlite3
import datetime as dt
from dataclasses import dataclass
from typing import Optional, Dict, Any, List, Tuple
import requests
from watchdog.observers import Observer
from watchdog.events import FileSystemEventHandler
from dotenv import load_dotenv
from urllib.parse import quote

load_dotenv()

# ------- Config -------
RIOT_KEY = os.getenv("RIOT_API_KEY")
SUMMONER_NAME = os.getenv("SUMMONER_NAME","").strip()
TAG_LINE = os.getenv("TAG_LINE","").strip()
PLATFORM = os.getenv("PLATFORM_ROUTING","na1").strip().lower()
REGION = os.getenv("REGION_ROUTING","americas").strip().lower()
RANK_REGION_LABEL = os.getenv("RANK_REGION_LABEL","NA").strip()
UPLOAD_DEST = os.getenv("UPLOAD_DEST","none").strip().lower()
TITLE_CHAMP_FORMAT = os.getenv("TITLE_CHAMP_FORMAT","full").strip()
DELAY_MIN = int(os.getenv("DELAY_MINUTES","60"))
CONFIDENCE_SEC = int(os.getenv("CONFIDENCE_SEC","180"))
CONFIDENCE_PCT = float(os.getenv("CONFIDENCE_PCT","0.1"))
MEDAL_DIR = pathlib.Path(os.getenv("MEDAL_DIR","")).expanduser()
RANK_TIER_OVERRIDE = os.getenv("RANK_TIER_OVERRIDE","").strip()

STITCH_WAIT_MIN = int(os.getenv("STITCH_WAIT_MIN","20"))
STITCH_MAX_GAP_SEC = int(os.getenv("STITCH_MAX_GAP_SEC","1200"))
STITCH_MIN_SEG_SEC = int(os.getenv("STITCH_MIN_SEG_SEC","30"))
TARGET_VCODEC = os.getenv("TARGET_VCODEC","h264")
TARGET_ACODEC = os.getenv("TARGET_ACODEC","aac")
TARGET_FPS = int(os.getenv("TARGET_FPS","60"))
TARGET_WIDTH = int(os.getenv("TARGET_WIDTH","1920"))
TARGET_HEIGHT = int(os.getenv("TARGET_HEIGHT","1080"))

assert RIOT_KEY, "RIOT_API_KEY missing"
assert SUMMONER_NAME, "SUMMONER_NAME missing"
assert MEDAL_DIR and MEDAL_DIR.exists(), "MEDAL_DIR missing or not found"

# ------- Routing maps -------
PLATFORM_TO_REGION = {
    "na1":"americas","br1":"americas","la1":"americas","la2":"americas",
    "euw1":"europe","eun1":"europe","tr1":"europe","ru":"europe",
    "kr":"asia","jp1":"asia",
    "oc1":"sea","ph2":"sea","sg2":"sea","th2":"sea","tw2":"sea","vn2":"sea",
}
MATCH_PREFIX_TO_PLATFORM = {
    "NA1":"na1","BR1":"br1","LA1":"la1","LA2":"la2",
    "EUW1":"euw1","EUN1":"eun1","TR1":"tr1","RU":"ru",
    "KR":"kr","JP1":"jp1","OC1":"oc1","PH2":"ph2","SG2":"sg2",
    "TH2":"th2","TW2":"tw2","VN2":"vn2",
}

def sync_region_with_platform():
    global REGION
    r = PLATFORM_TO_REGION.get(PLATFORM)
    if r and r != REGION:
        REGION = r

sync_region_with_platform()

HEADERS = {
    "X-Riot-Token": RIOT_KEY,
    "User-Agent": "medal-watcher/1.2"
}
S = requests.Session(); S.headers.update(HEADERS)

DB = sqlite3.connect("processed_matches.sqlite", check_same_thread=False)
DB.execute("""CREATE TABLE IF NOT EXISTS processed(
  match_id TEXT PRIMARY KEY,
  title TEXT,
  uploaded INTEGER DEFAULT 0,
  path TEXT,
  created_utc INTEGER
)""")
DB.execute("""CREATE TABLE IF NOT EXISTS pending_segments(
  match_id TEXT,
  path TEXT,
  duration REAL,
  mtime_utc INTEGER,
  ready_at_utc INTEGER
)""")
DB.execute("""CREATE UNIQUE INDEX IF NOT EXISTS ux_pending_segments_match_path
              ON pending_segments(match_id, path)""")
DB.commit()

# ------- Riot helpers -------
def list_recent_match_ids(puuid: str, count=20) -> List[str]:
    url = f"https://{REGION}.api.riotgames.com/lol/match/v5/matches/by-puuid/{puuid}/ids"
    r = S.get(url, params={"count": count}, timeout=10); r.raise_for_status()
    return r.json()

def get_match(match_id: str) -> Dict[str,Any]:
    url = f"https://{REGION}.api.riotgames.com/lol/match/v5/matches/{match_id}"
    r = S.get(url, timeout=10); r.raise_for_status()
    return r.json()

def platform_from_recent_matches(puuid: str) -> Optional[str]:
    try:
        mids = list_recent_match_ids(puuid, count=1)
        if not mids: return None
        prefix = mids[0].split("_",1)[0].upper()
        return MATCH_PREFIX_TO_PLATFORM.get(prefix)
    except Exception:
        return None

def lookup_puuid_via_riot_id(name: str, tag: str) -> str:
    name_q = quote(name, safe="")
    tag_q  = quote(tag,  safe="")
    url = f"https://{REGION}.api.riotgames.com/riot/account/v1/accounts/by-riot-id/{name_q}/{tag_q}"
    r = S.get(url, timeout=10); r.raise_for_status()
    return r.json()["puuid"]

def get_rank_tier_by_puuid(puuid: str) -> str:
    if RANK_TIER_OVERRIDE:
        return RANK_TIER_OVERRIDE
    try:
        url = f"https://{PLATFORM}.api.riotgames.com/lol/league/v4/entries/by-puuid/{puuid}"
        r = S.get(url, timeout=10)
        if r.status_code == 403:
            return "Unranked"
        r.raise_for_status()
        entries = r.json() or []
        solo = next((e for e in entries if e.get("queueType")=="RANKED_SOLO_5x5"), None)
        target = solo or (entries[0] if entries else None)
        if not target: return "Unranked"
        tier = (target.get("tier") or "Unranked").title()
        div = target.get("rank","")
        if tier in ("Master","Grandmaster","Challenger"):
            return tier
        return f"{tier} {div}".strip()
    except Exception:
        return "Unranked"

# ------- Media helpers -------
def ffprobe(path: pathlib.Path) -> Dict[str,Any]:
    try:
        out = subprocess.check_output([
            "ffprobe","-v","error",
            "-show_entries","format=duration:stream=index,codec_type,codec_name,avg_frame_rate,width,height",
            "-of","json", str(path)
        ], stderr=subprocess.STDOUT, text=True)
        return json.loads(out)
    except Exception:
        return {}

def get_duration(path: pathlib.Path) -> Optional[float]:
    info = ffprobe(path)
    try:
        return float(info.get("format",{}).get("duration"))
    except Exception:
        return None

def normalize(path: pathlib.Path, out: pathlib.Path) -> pathlib.Path:
    scale = []
    if TARGET_WIDTH and TARGET_HEIGHT:
        scale = ["-vf", f"scale={TARGET_WIDTH}:{TARGET_HEIGHT}:force_original_aspect_ratio=decrease,pad={TARGET_WIDTH}:{TARGET_HEIGHT}:(ow-iw)/2:(oh-ih)/2"]
    cmd = ["ffmpeg","-y","-i",str(path)]
    if TARGET_FPS and TARGET_FPS > 0:
        cmd += ["-r", str(TARGET_FPS)]
    cmd += [
        *scale,
        "-c:v", TARGET_VCODEC, "-preset", "veryfast", "-crf", "20",
        "-c:a", TARGET_ACODEC, "-b:a", "160k",
        "-movflags", "+faststart",
        str(out)
    ]
    subprocess.run(cmd, check=True)
    return out

def concat_segments(paths: List[pathlib.Path], out_path: pathlib.Path) -> pathlib.Path:
    list_file = out_path.with_suffix(".txt")
    with list_file.open("w", encoding="utf-8") as f:
        for p in paths:
            safe = p.as_posix().replace("'", "'\\''")
            f.write(f"file '{safe}'\n")
    try:
        subprocess.run(["ffmpeg","-y","-f","concat","-safe","0","-i",str(list_file),"-c","copy",str(out_path)], check=True)
    except subprocess.CalledProcessError:
        tmp = out_path.with_suffix(".reenc.mp4")
        subprocess.run(["ffmpeg","-y","-f","concat","-safe","0","-i",str(list_file),
                        "-c:v",TARGET_VCODEC,"-preset","veryfast","-crf","20",
                        "-c:a",TARGET_ACODEC,"-b:a","160k",str(tmp)], check=True)
        tmp.replace(out_path)
    finally:
        try: list_file.unlink()
        except Exception: pass
    return out_path

# ------- Matching -------
def find_best_match(puuid: str, video_path: pathlib.Path) -> Optional[Dict[str,Any]]:
    vid_mtime = video_path.stat().st_mtime
    vid_end = dt.datetime.fromtimestamp(vid_mtime, tz=dt.timezone.utc)
    vid_dur = get_duration(video_path)
    best = None; best_score = 1e12
    for mid in list_recent_match_ids(puuid, count=20):
        data = get_match(mid)
        info = data["info"]
        has_end_ts = "gameEndTimestamp" in info and info["gameEndTimestamp"]
        game_dur_raw = info["gameDuration"]
        game_dur_s = game_dur_raw if has_end_ts else (game_dur_raw / 1000.0)

        end_ms = info.get("gameEndTimestamp") or (info["gameStartTimestamp"] + int(game_dur_s * 1000))
        game_end = dt.datetime.fromtimestamp(end_ms/1000, tz=dt.timezone.utc)

        vid_dur = get_duration(video_path)  # seconds
        dur_delta = abs((vid_dur or game_dur_s) - game_dur_s)
        if end_delta <= CONFIDENCE_SEC and dur_delta <= max(CONFIDENCE_PCT*game_dur, 30):
            score = end_delta + dur_delta
            if score < best_score:
                best, best_score = data, score
    return best

LANE_MAP = {"TOP":"TOP","JUNGLE":"JNG","MIDDLE":"MID","BOTTOM":"BOT","UTILITY":"SUP"}

def champ_disp(name: str) -> str:
    return name[:3].upper() if TITLE_CHAMP_FORMAT=="upper3" else name

def format_mmss(seconds: int) -> str:
    m = seconds // 60; s = seconds % 60; return f"{m}.{s:02d}"

def infer_lane_opponent(info: Dict[str,Any], me: Dict[str,Any]) -> Tuple[str,str]:
    my_lane = (me.get("teamPosition") or me.get("individualPosition") or "MIDDLE").upper()
    opps = [p for p in info["participants"] if p["teamId"] != me["teamId"]]
    same = [p for p in opps if (p.get("teamPosition") or p.get("individualPosition")) == my_lane]
    cand = same[0] if same else max(opps, key=lambda p: p.get("timePlayed",0))
    lane_short = LANE_MAP.get(my_lane, my_lane[:3])
    return champ_disp(cand["championName"]), lane_short

def make_title(match: Dict[str,Any], puuid: str, rank_tier: str) -> str:
    info = match["info"]
    me = next(p for p in info["participants"] if p["puuid"] == puuid)
    k,d,a = me["kills"], me["deaths"], me["assists"]
    result = "Victory" if me["win"] else "Defeat"
    ally = champ_disp(me["championName"])
    enemy, lane_short = infer_lane_opponent(info, me)
    duration = format_mmss(int(info["gameDuration"]))
    return f"{ally} vs {enemy} ({lane_short}) | {result}, {k}/{d}/{a} | {RANK_REGION_LABEL} {rank_tier} | {duration}"

# ------- YouTube (optional) -------
_YT = None
def youtube_upload_init():
    from googleapiclient.discovery import build
    from google_auth_oauthlib.flow import InstalledAppFlow
    from google.auth.transport.requests import Request
    import pickle
    creds = None
    tok = pathlib.Path("token.pickle")
    if tok.exists():
        with tok.open("rb") as f: creds = pickle.load(f)
    if not creds or not getattr(creds,"valid",False):
        if creds and getattr(creds,"expired",False) and getattr(creds,"refresh_token",None):
            creds.refresh(Request())
        else:
            flow = InstalledAppFlow.from_client_secrets_file("client_secret.json", ['https://www.googleapis.com/auth/youtube.upload'])
            creds = flow.run_local_server(port=0)
        with tok.open("wb") as f: pickle.dump(creds, f)
    return build("youtube","v3", credentials=creds)

def youtube_upload(path: pathlib.Path, title: str):
    global _YT
    if _YT is None: _YT = youtube_upload_init()
    from googleapiclient.http import MediaFileUpload
    body = {"snippet":{"title":title,"description":"","tags":["league of legends","replay","medal"]},"status":{"privacyStatus":"public"}}
    media = MediaFileUpload(str(path), chunksize=-1, resumable=True)
    req = _YT.videos().insert(part="snippet,status", body=body, media_body=media)
    resp = None
    while resp is None:
        _, resp = req.next_chunk()
    return resp.get("id")

# ------- Orchestrator -------
@dataclass
class PendingVideo:
    path: pathlib.Path
    ready_at: dt.datetime

class MedalHandler(FileSystemEventHandler):
    def __init__(self, enqueue):
        self.enqueue = enqueue
    def on_created(self, event):
        if event.is_directory: return
        p = pathlib.Path(event.src_path)
        if p.suffix.lower() not in (".mp4",".mkv",".mov",".webm"): return
        threading.Thread(target=self._after_stable, args=(p,), daemon=True).start()
    def _after_stable(self, p: pathlib.Path):
        last = -1
        while True:
            try: sz = p.stat().st_size
            except FileNotFoundError: return
            if sz == last and sz > 0: break
            last = sz; time.sleep(2)
        ready_at = dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=DELAY_MIN)
        self.enqueue(PendingVideo(p, ready_at))
        print(f"Queued: {p.name}")

class Orchestrator:
    def __init__(self):
        self.pending: List[PendingVideo] = []
        if TAG_LINE:
            puuid = lookup_puuid_via_riot_id(SUMMONER_NAME, TAG_LINE)
        else:
            raise AssertionError("TAG_LINE required for RiotID lookup")
        inferred = platform_from_recent_matches(puuid)
        if inferred and inferred != PLATFORM:
            globals()["PLATFORM"] = inferred
            sync_region_with_platform()
        self.puuid = puuid
        self.rank_tier = get_rank_tier_by_puuid(self.puuid)
        print("Account:", self.puuid, "| Rank:", self.rank_tier)

    def enqueue(self, item: PendingVideo):
        self.pending.append(item)

    def tick(self):
        now = dt.datetime.now(dt.timezone.utc)
        ready = [x for x in self.pending if x.ready_at <= now]
        self.pending = [x for x in self.pending if x.ready_at > now]
        for item in ready:
            self.process(item)

    def already_processed(self, match_id: str) -> bool:
        cur = DB.execute("SELECT 1 FROM processed WHERE match_id=?", (match_id,)).fetchone()
        return cur is not None

    def mark_processed(self, match_id: str, title: str, path: pathlib.Path, uploaded: int):
        DB.execute("INSERT OR REPLACE INTO processed(match_id,title,uploaded,path,created_utc) VALUES(?,?,?,?,?)",
                   (match_id, title, uploaded, str(path), int(time.time())))
        DB.commit()

    def add_pending_segment(self, match_id: str, path: pathlib.Path, duration: float, ready_at: int):
        DB.execute(
            "INSERT OR IGNORE INTO pending_segments(match_id,path,duration,mtime_utc,ready_at_utc) VALUES(?,?,?,?,?)",
            (match_id, str(path), duration, int(path.stat().st_mtime), ready_at)
        )
        DB.commit()

    def get_segments_for_match(self, match_id: str) -> List[Dict[str,Any]]:
        rows = DB.execute("SELECT path,duration,mtime_utc FROM pending_segments WHERE match_id=? ORDER BY mtime_utc", (match_id,)).fetchall()
        return [{"path": pathlib.Path(r[0]), "duration": r[1], "mtime": r[2]} for r in rows]

    def clear_segments(self, match_id: str):
        DB.execute("DELETE FROM pending_segments WHERE match_id=?", (match_id,))
        DB.commit()

    def process(self, item: PendingVideo):
        print("Processing:", item.path.name)
        try:
            match = find_best_match(self.puuid, item.path)
            if not match:
                print("No confident match. Skipping.")
                return
            match_id = match["metadata"]["matchId"]
            if self.already_processed(match_id):
                print("Match already processed. Skipping.")
                return

            dur = get_duration(item.path) or 0
            now_utc = int(time.time())
            self.add_pending_segment(match_id, item.path, dur, now_utc)

            segs = self.get_segments_for_match(match_id)
            if len(segs) == 1:
                print(f"First segment detected for {match_id}. Waiting up to {STITCH_WAIT_MIN} min for more.")
                self.pending.append(PendingVideo(item.path, dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=STITCH_WAIT_MIN)))
                return

            stitchable = []
            last_mtime = None
            for s in segs:
                if s["duration"] < STITCH_MIN_SEG_SEC:
                    continue
                if last_mtime is not None and (s["mtime"] - last_mtime) > STITCH_MAX_GAP_SEC:
                    continue
                stitchable.append(s)
                last_mtime = s["mtime"]

            if not stitchable:
                longest = max(segs, key=lambda x: x["duration"])
                final_path = longest["path"]
                title = make_title(match, self.puuid, self.rank_tier)
                print("TITLE:", title)
                uploaded = 0
                if UPLOAD_DEST == "youtube":
                    youtube_upload(final_path, title); uploaded = 1
                self.mark_processed(match_id, title, final_path, uploaded)
                self.clear_segments(match_id)
                return

            norm_paths = []
            workdir = item.path.parent
            for i, s in enumerate(stitchable):
                src = s["path"]
                norm = workdir / f"norm_{match_id}_{i}.mp4"
                print("Normalizing:", src.name)
                normalize(src, norm)
                norm_paths.append(norm)

            out = workdir / f"{match_id}_stitched.mp4"
            print("Concatenating ->", out.name)
            concat_segments(norm_paths, out)

            title = make_title(match, self.puuid, self.rank_tier)
            print("TITLE:", title)
            uploaded = 0
            if UPLOAD_DEST == "youtube":
                youtube_upload(out, title); uploaded = 1
            self.mark_processed(match_id, title, out, uploaded)
            self.clear_segments(match_id)

            for p in norm_paths:
                try: p.unlink()
                except Exception: pass

        except requests.HTTPError as e:
            print("HTTPError:", e.response.status_code, e.response.text[:300])
        except Exception as e:
            print("Error:", repr(e))

def main():
    orch = Orchestrator()
    obs = Observer()
    handler = MedalHandler(orch.enqueue)
    obs.schedule(handler, str(MEDAL_DIR), recursive=False)
    obs.start()
    try:
        while True:
            orch.tick()
            time.sleep(2)
    finally:
        obs.stop(); obs.join()

if __name__ == "__main__":
    main()
