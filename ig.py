#!/usr/bin/env python3
"""Instagram Reels queue. Stdlib only. One file, two jobs:

  Local (this Mac):
    pbpaste | python3 -I tools/ig.py setup      # once: token from the clipboard -> creds + GitHub secrets
    python3 -I tools/ig.py queue EP001 A "2026-12-02 04:30" [--dry]   # time in SLT (UTC+5:30)
    python3 -I tools/ig.py queue-file SH005 VIDEO.mp4 COVER.jpg|- caption.txt "2026-12-11 06:30"   # standalone Short
    python3 -I tools/ig.py probe EP001_A        # make the Reel container, wait for FINISHED, do NOT publish
    python3 -I tools/ig.py status               # queue + token check
  CI (GitHub Actions in the queue repo, every 15 min):
    python3 ig.py publish-due                   # env IG_TOKEN, IG_USER_ID

Why a queue repo: Instagram's API has no scheduler and fetches video from a public URL, so `queue`
puts the video (edit lists stripped), cover and caption in the public repo OWNER_REPO; the Action
posts each one when due and deletes its files. Caption = the "TikTok / Instagram / Facebook caption"
block of the episode playbook + CTA line. Creds: ~/.motivelore/instagram/creds.json (0600).
"""
import glob, json, os, re, shutil, subprocess, sys, time, urllib.error, urllib.parse, urllib.request
from datetime import datetime, timedelta, timezone

SLT = timezone(timedelta(hours=5, minutes=30))
GRAPH = "https://graph.facebook.com/v27.0"   # Unified login (Meta app "motivelore"): system-user token, no expiry
OWNER_REPO = "Chamikajaya/ml-reels-queue"
HANDLE = "motivelorehq"
IG_USER_ID = "17841413677144994"
HOME = os.path.expanduser("~/.motivelore/instagram")
CLONE = f"{HOME}/queue-repo"
GRACE = timedelta(hours=3)          # later than this the slot is "missed", never posted at a bad hour
CHANNEL = "https://www.youtube.com/@motiveloreofficial"
ISO = "%Y-%m-%dT%H:%M:%SZ"


class Fail(Exception):
    pass


def api(method, path, token, params=None):
    url = path if path.startswith("http") else f"{GRAPH}/{path}"
    p = {**(params or {}), "access_token": token}
    data = None
    if method == "GET":
        url += "?" + urllib.parse.urlencode(p)
    else:
        data = urllib.parse.urlencode(p).encode()
    try:
        with urllib.request.urlopen(urllib.request.Request(url, data=data, method=method), timeout=120) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:   # url without its query: the token must never reach a log
        raise Fail(f"{method} {url.split('?')[0]} -> {e.code}: {e.read().decode()[:600]}")


def creds():
    p = f"{HOME}/creds.json"
    if not os.path.exists(p):
        raise Fail("not set up: copy the token, then run  pbpaste | python3 -I tools/ig.py setup")
    return json.load(open(p))


def secret(name, value):
    subprocess.run(["gh", "secret", "set", name, "-R", OWNER_REPO], input=value.encode(), check=True)


def save_creds(tok, uid, user):
    os.makedirs(HOME, mode=0o700, exist_ok=True)
    with open(os.open(f"{HOME}/creds.json", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        json.dump({"token": tok, "user_id": uid, "username": user}, f)


# ---------------------------------------------------------------- local commands
def setup():
    tok = sys.stdin.read().strip()
    if len(tok) < 40:
        raise Fail("no token on stdin (copy it first, then: pbpaste | python3 -I tools/ig.py setup)")
    me = api("GET", IG_USER_ID, tok, {"fields": "username"})
    if me.get("username", "").lower() != HANDLE:
        raise Fail(f"token reaches @{me.get('username')}, expected @{HANDLE}")
    save_creds(tok, IG_USER_ID, me["username"])
    secret("IG_TOKEN", tok)
    secret("IG_USER_ID", IG_USER_ID)
    print(f"ok: @{me['username']} (id {IG_USER_ID}); saved locally and as GitHub secrets")


def git(*a):
    return subprocess.run(["git", "-C", CLONE, *a], check=True, capture_output=True, text=True).stdout


def probe_video(p):
    j = json.loads(subprocess.run(["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", p],
                                  check=True, capture_output=True, text=True).stdout)
    v = next(s for s in j["streams"] if s["codec_type"] == "video")
    dur, size = float(j["format"]["duration"]), int(j["format"]["size"])
    if v["codec_name"] not in ("h264", "hevc") or v["pix_fmt"] != "yuv420p" or int(v["width"]) > 1920 \
            or not 3 <= dur <= 900 or size > 300e6:
        raise Fail(f"{p}: not a valid Reel file ({v['codec_name']} {v['pix_fmt']} {v['width']}px {dur:.0f}s {size/1e6:.0f}MB)")
    b = open(p, "rb").read()
    moov, mdat = b.find(b"moov"), b.find(b"mdat")
    if not 0 < moov < mdat or b"edts" in b[:mdat]:
        raise Fail(f"{p}: moov must precede mdat and no edit lists")


def cta_for(ep_dir):
    """Full-guide line with the episode's long-form URL (not clickable on Instagram, so it also says link in bio)."""
    try:
        vid = json.load(open(f"{ep_dir}/publishing/youtube_uploads.json"))["LONG"]["videoId"]
        return f"▶ Full guide on YouTube: https://youtu.be/{vid} (link in bio)"
    except (OSError, KeyError):
        return f"▶ More on YouTube: {CHANNEL} (link in bio)"


def caption_for(ep_dir, letter):
    t = open(f"{ep_dir}/publishing/playbook.md", encoding="utf-8").read()
    m = re.search(rf"^### Short {letter} — .*?(?=^### Short |^## )", t, re.S | re.M)
    if not m:
        raise Fail(f"no '### Short {letter}' in playbook.md")
    f = re.search(r"Files: `([^`]+)`", m.group(0))
    c = re.search(r"\*\*TikTok / Instagram / Facebook caption:\*\*\s*```\n(.*?)\n```", m.group(0), re.S)
    if not c:    # no caption block (EP003 pilot): hook text of the YouTube description, then its hashtags
        d = re.search(r"\*\*YouTube description:\*\*\s*```\n(.*?)\n```", m.group(0), re.S)
        if d:
            tags = [l for l in d.group(1).splitlines() if l.startswith("#")]
            c = re.match(r"(?s)(.*)", d.group(1).split("▶")[0].strip() + ("\n" + tags[-1] if tags else ""))
    if not (f and c):
        raise Fail(f"Short {letter}: Files line or caption block not found")
    lines = c.group(1).strip().splitlines()
    i = len(lines) - 1 if lines[-1].lstrip().startswith("#") else len(lines)   # CTA goes above the hashtags
    return f.group(1), "\n".join([lines[0], ""] + lines[1:i] + ["", cta_for(ep_dir)] + lines[i:])


def queue(ep, letter, when, dry):
    ep_dir = (glob.glob(f"{os.path.dirname(os.path.dirname(os.path.abspath(__file__)))}/episodes/{ep}*") or [None])[0]
    if not ep_dir:
        raise Fail(f"no episode folder for {ep}")
    fname, caption = caption_for(ep_dir, letter)
    enqueue(f"{ep}_{letter}", f"{ep_dir}/exports/shorts/{fname}", f"{ep_dir}/publishing/covers/{ep}_SHORT_{letter}_cover.jpg",
            caption, when, dry)


def queue_file(qid, src, cover, capfile, when, dry):
    """Standalone Shorts (no playbook section): video, cover (or '-' for none) and a caption file given directly."""
    enqueue(qid, src, None if cover == "-" else cover, open(capfile, encoding="utf-8").read().strip(), when, dry)


def enqueue(qid, src, cover, caption, when, dry):
    for p in (src, cover):
        if p and not os.path.exists(p):
            raise Fail(f"missing {p}")
    at = datetime.strptime(when, "%Y-%m-%d %H:%M").replace(tzinfo=SLT).astimezone(timezone.utc)
    if at < datetime.now(timezone.utc) + timedelta(minutes=30):
        raise Fail(f"{when} SLT is less than 30 min away or in the past")
    et = at.astimezone(timezone(timedelta(hours=-5)))
    print(f"{qid}: goes live {when} SLT = {at.strftime(ISO)} = {et.strftime('%a %b %d %I:%M %p')} ET\n"
          f"  video {os.path.basename(src)}\n  caption:\n    " + caption.replace("\n", "\n    "))
    if dry:
        return
    if not os.path.isdir(f"{CLONE}/.git"):
        raise Fail(f"queue repo not cloned at {CLONE}")
    git("pull", "--rebase", "-q")
    os.makedirs(f"{CLONE}/media", exist_ok=True)
    mp4, jpg = f"media/{qid}.mp4", f"media/{qid}.jpg" if cover else None
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", src, "-c", "copy", "-movflags", "+faststart",
                    "-use_editlist", "0", f"{CLONE}/{mp4}"], check=True)
    probe_video(f"{CLONE}/{mp4}")
    if cover:
        shutil.copy(cover, f"{CLONE}/{jpg}")
    shutil.copy(os.path.abspath(__file__), f"{CLONE}/ig.py")
    q = json.load(open(f"{CLONE}/queue.json"))
    q = [e for e in q if e["id"] != qid] + [{"id": qid, "video": mp4, "cover": jpg, "caption": caption,
                                              "at": at.strftime(ISO), "status": "pending"}]
    json.dump(q, open(f"{CLONE}/queue.json", "w"), indent=2, ensure_ascii=False)
    git("add", "-A")
    git("commit", "-q", "-m", f"queue {qid}")
    git("push", "-q")
    print(f"queued and pushed. Check it with: python3 -I tools/ig.py probe {qid}")


def status():
    git("pull", "--rebase", "-q")
    for e in json.load(open(f"{CLONE}/queue.json")):
        at = datetime.strptime(e["at"], ISO).replace(tzinfo=timezone.utc).astimezone(SLT)
        print(f"{e['id']:12} {e['status']:8} {at:%a %b %d %H:%M} SLT  {e.get('permalink') or e.get('error', '')}")
    c = creds()
    print("token ok: @" + api("GET", c["user_id"], c["token"], {"fields": "username"})["username"])


# ---------------------------------------------------------------- publishing (also runs in CI)
def container(e, token, uid):
    base = f"https://raw.githubusercontent.com/{OWNER_REPO}/main/"
    p = {"media_type": "REELS", "video_url": base + e["video"], "caption": e["caption"],
         "share_to_feed": "true", "is_ai_generated": "true"}
    if e.get("cover"):
        p["cover_url"] = base + e["cover"]
    cid = api("POST", f"{uid}/media", token, p)["id"]
    for _ in range(24):                                  # up to ~8 min
        time.sleep(20)
        s = api("GET", cid, token, {"fields": "status_code,status"})
        if s["status_code"] == "FINISHED":
            return cid
        if s["status_code"] in ("ERROR", "EXPIRED"):
            raise Fail(f"container {s}")
    raise Fail("container not FINISHED after 8 min")


def post(e, token, uid):
    first = e["caption"].splitlines()[0]
    recent = api("GET", f"{uid}/media", token, {"fields": "caption", "limit": 10}).get("data", [])
    if any((m.get("caption") or "").startswith(first) for m in recent):   # never double-post after a half-failed run
        e.update(status="posted", note="already on the profile")
        return
    mid = api("POST", f"{uid}/media_publish", token, {"creation_id": container(e, token, uid)})["id"]
    e.update(status="posted", mediaId=mid, permalink=api("GET", mid, token, {"fields": "permalink"}).get("permalink"),
             postedAt=datetime.now(timezone.utc).strftime(ISO))
    for k in ("video", "cover"):
        if e.get(k) and os.path.exists(e[k]):
            os.remove(e[k])


def publish_due():
    token, uid = os.environ["IG_TOKEN"], os.environ["IG_USER_ID"]
    q, now, bad = json.load(open("queue.json")), datetime.now(timezone.utc), 0
    for e in q:
        if e["status"] != "pending":
            continue
        at = datetime.strptime(e["at"], ISO).replace(tzinfo=timezone.utc)
        if at > now:
            continue
        if now - at > GRACE:
            e["status"], bad = "missed", bad + 1
            print(f"{e['id']}: missed its slot by more than {GRACE}")
            continue
        try:
            post(e, token, uid)
            print(f"{e['id']}: posted {e.get('permalink', '')}")
        except Fail as x:
            e.update(status="error", error=str(x)[:300])
            bad += 1
            print(f"{e['id']}: {x}")
        json.dump(q, open("queue.json", "w"), indent=2, ensure_ascii=False)
    json.dump(q, open("queue.json", "w"), indent=2, ensure_ascii=False)
    sys.exit(1 if bad else 0)                            # a failed run makes GitHub email the owner


def probe(qid):
    c = creds()
    git("pull", "--rebase", "-q")
    e = next((x for x in json.load(open(f"{CLONE}/queue.json")) if x["id"] == qid), None)
    if not e:
        raise Fail(f"{qid} not in the queue")
    print(f"{qid}: container FINISHED ({container(e, c['token'], c['user_id'])}); not published")


if __name__ == "__main__":
    a = sys.argv[1:]
    dry = "--dry" in a
    a = [x for x in a if x != "--dry"]
    try:
        if a[:1] == ["setup"]:
            setup()
        elif a[:1] == ["queue"] and len(a) == 4:
            queue(a[1], a[2].upper(), a[3], dry)
        elif a[:1] == ["queue-file"] and len(a) == 6:
            queue_file(a[1], a[2], a[3], a[4], a[5], dry)
        elif a[:1] == ["probe"] and len(a) == 2:
            probe(a[1])
        elif a[:1] == ["status"]:
            status()
        elif a[:1] == ["publish-due"]:
            publish_due()
        else:
            sys.exit(__doc__)
    except Fail as x:
        sys.exit(f"ig: {x}")
