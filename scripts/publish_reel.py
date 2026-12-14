import csv, datetime, json, os, sys, time
from urllib.parse import urlencode, quote
from urllib.request import Request, urlopen
from urllib.error import HTTPError
from zoneinfo import ZoneInfo

scheduled = os.getenv("EVENT_NAME") == "schedule"
dry_run = (os.getenv("DRY_RUN") or "true").lower() == "true" if not scheduled else False
if scheduled and os.getenv("ENABLE_AUTO_REELS") != "true":
    print("Scheduled posting disabled. Set repository variable ENABLE_AUTO_REELS=true after review.")
    sys.exit(0)

with open("reels/schedule.csv", newline="", encoding="utf-8") as file:
    rows = list(csv.DictReader(file))
central = ZoneInfo("America/Chicago")
now = datetime.datetime.now(central)
target = now.date()
if scheduled and now.time() < datetime.time(9, 0):
    target -= datetime.timedelta(days=1)
print("Rotation date:", target)
day = target.strftime("%A")
# Rotate sets on Mondays, including across ISO year boundaries.
weeks = (target - datetime.date(2026, 11, 30)).days // 7
rotations = ("30s", "batch2", "batch3", "batch4")
index = weeks % len(rotations)
rotation = rotations[index]
entries = {(row["week"], row["day"]): row for row in rows}


def record(message):
    print(message)
    if os.getenv("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as summary:
            print(message, file=summary)
            print(file=summary)


token = os.getenv("META_ACCESS_TOKEN", "").strip()
user_id = os.getenv("INSTAGRAM_USER_ID", "").strip()
if not dry_run and (not token or not user_id):
    raise RuntimeError("Missing GitHub secrets META_ACCESS_TOKEN or INSTAGRAM_USER_ID")
api = "https://graph.facebook.com/v27.0"
def request(endpoint, params, method="GET"):
    params = {**params, "access_token": token}
    url = f"{api}/{endpoint}"
    data = urlencode(params).encode() if method == "POST" else None
    if method == "GET":
        url += "?" + urlencode(params)
    try:
        with urlopen(Request(url, data=data, method=method), timeout=60) as response:
            return json.load(response)
    except HTTPError as error:
        try:
            details = json.loads(error.read().decode("utf-8", "replace")).get("error", {})
            print("Meta API error:", json.dumps({k: details.get(k) for k in ("message", "code", "error_subcode", "type")}))
        except ValueError:
            print("Meta HTTP error", error.code)
        raise RuntimeError(f"Meta API HTTP {error.code}") from None


def already_published():
    # Use Instagram as the durable record, including posts from interrupted runs.
    params = {"fields": "id,caption,timestamp,media_product_type", "limit": 50}
    by_caption = {row["caption"].strip(): row for row in rows}
    latest = None
    while True:
        page = request(f"{user_id}/media", params)
        for media in page["data"]:
            if media["media_product_type"] != "REELS":
                continue
            posted = datetime.datetime.fromisoformat(media["timestamp"]).astimezone(central)
            row = by_caption.get((media.get("caption") or "").strip())
            if row is None:
                continue
            if latest is None or posted > latest:
                latest = posted
                record(f"Last published: {row['song']} ({media['id']}) at {posted.isoformat()}")
            if posted.date() >= target and row["day"] == day:
                record(f"Already published for {target}: {row['song']} ({media['id']}). Skipping.")
                return True
        paging = page.get("paging", {})
        if not paging.get("next") or (page["data"] and all(
            datetime.datetime.fromisoformat(item["timestamp"]).astimezone(central).date() < target
            for item in page["data"]
        )):
            return False
        cursor = paging["cursors"]["after"]
        if not page["data"] or cursor == params.get("after"):
            raise RuntimeError("Instagram media history incomplete")
        params["after"] = cursor


if not dry_run and already_published():
    sys.exit(0)

base_url = os.getenv("REELS_PUBLIC_BASE_URL", "").strip().rstrip("/")
if not base_url:
    raise RuntimeError("Missing repository variable REELS_PUBLIC_BASE_URL")
for offset in range(2):
    rotation = rotations[(index + offset) % len(rotations)]
    entry = entries[rotation, day]
    video_url = base_url + "/" + quote(entry["file"])
    if not video_url.startswith("https://"):
        raise RuntimeError("Public media URL must use HTTPS")
    try:
        with urlopen(Request(video_url, method="HEAD"), timeout=20) as response:
            if response.status != 200 or "video/" not in response.headers.get("Content-Type", ""):
                raise ValueError("30-second video is not available as a video resource")
        break
    except (OSError, ValueError) as error:
        if offset:
            raise RuntimeError("Scheduled and backup Reels unavailable") from error
        print("Scheduled Reel unavailable; trying next week's Reel:", type(error).__name__)
print("Day:", day, "Song:", entry["song"])
print("Rotation:", rotation)
print("Video URL:", video_url)
if dry_run:
    print("DRY RUN; no post sent. Caption:", entry["caption"])
    sys.exit(0)
print("Creating Instagram Reel container")
container = request(f"{user_id}/media", {
    "media_type": "REELS",
    "video_url": video_url,
    "caption": entry["caption"],
    "share_to_feed": "true"
}, method="POST")["id"]
for attempt in range(36):
    info = request(container, {"fields": "status_code,status"})
    status = info.get("status_code")
    print("Processing:", status)
    if status == "FINISHED":
        break
    if status in ("ERROR", "EXPIRED"):
        raise RuntimeError("Meta processing failed: " + str(info.get("status", status)))
    time.sleep(10)
else:
    raise TimeoutError("Reel processing timed out")
if scheduled and datetime.datetime.now(central) >= datetime.datetime.combine(
    target + datetime.timedelta(days=1), datetime.time(9, 0), central
):
    sys.exit("Rotation window ended during processing")
published = request(f"{user_id}/media_publish", {"creation_id": container}, method="POST")
print("Published Reel ID:", published["id"])

record(f"Published for {target}: {entry['song']} ({published['id']})")
