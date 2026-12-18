#!/usr/bin/env python3
"""
どわーw tube — オリジナル実装の動画視聴フロントエンド（バックエンド）

YouTube代替フロントエンドというジャンルに着想を得た、完全オリジナルのコードです。
Python標準ライブラリのみで動作します（pip install 不要）。

起動:  python3 server.py            （PORT環境変数、既定 8000）
パスワード: 環境変数 DOWA_PASSWORD（未設定時の初期値は README 参照）
"""
import hashlib
import hmac
import json
import os
import re
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

BASE = Path(__file__).resolve().parent
PASSWORD = os.environ.get("DOWA_PASSWORD", "dowa2026")
# トークン署名用シークレット（パスワードから派生。環境変数で上書き可）
SECRET = os.environ.get("DOWA_SECRET", "").encode() or hashlib.sha256(
    ("dowa-w-tube:" + PASSWORD).encode()
).digest()
PORT = int(os.environ.get("PORT", "8000"))

# 公開インスタンス（上から順に試し、失敗したら次へフォールバック）
PIPED_INSTANCES = [
    "https://pipedapi.ducks.party",
    "https://pipedapi.kavin.rocks",
    "https://pipedapi.adminforge.de",
    "https://api.piped.yt",
    "https://pipedapi.leptons.xyz",
    "https://piped-api.garudalinux.org",
]
INVIDIOUS_INSTANCES = [
    "https://invidious.materialio.us",
    "https://inv.nadeko.net",
    "https://invidious.nerdvpn.de",
    "https://yt.artemislena.eu",
    "https://invidious.privacyredirect.com",
    "https://inv.tux.pizza",
]
UA = {"User-Agent": "Mozilla/5.0 (compatible; DowaTube/1.0)", "Accept": "application/json"}

_cache = {}  # key -> (expires_at, data)


def cache_get(key):
    hit = _cache.get(key)
    if hit and hit[0] > time.time():
        return hit[1]
    return None


def cache_set(key, data, ttl=300):
    _cache[key] = (time.time() + ttl, data)
    if len(_cache) > 300:
        for k in list(_cache)[:100]:
            _cache.pop(k, None)


def fetch_json(url, timeout=10):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as res:
        return json.loads(res.read().decode("utf-8", "replace"))


def try_instances(bases, path, timeout=10):
    """複数インスタンスを順に試す。(data, base) か (None, errors) を返す。"""
    errors = []
    for base in bases:
        try:
            return fetch_json(base + path, timeout=timeout), base
        except Exception as e:  # noqa: BLE001 - フォールバックのため全部拾う
            errors.append(f"{base}: {type(e).__name__}")
    return None, errors


# ---------- 正規化（Piped / Invidious の形を統一） ----------

def vid_id_from_url(url):
    if not url:
        return ""
    m = re.search(r"[?&]v=([\w-]{6,})", url)
    return m.group(1) if m else ""


def channel_id_from_url(url):
    if not url:
        return ""
    m = re.search(r"/channel/([\w-]+)", url)
    return m.group(1) if m else ""


def norm_piped_item(it):
    if not isinstance(it, dict):
        return None
    t = it.get("type", "stream")
    if t == "channel":
        return {
            "kind": "channel",
            "channelId": channel_id_from_url(it.get("url", "")),
            "title": it.get("name", ""),
            "thumbnail": it.get("thumbnail", ""),
            "subscribers": it.get("subscribers"),
            "description": it.get("description", ""),
            "verified": bool(it.get("verified")),
        }
    if t == "playlist":
        return {
            "kind": "playlist",
            "title": it.get("name", ""),
            "thumbnail": it.get("thumbnail", ""),
            "channelName": it.get("uploaderName", ""),
            "videoCount": it.get("videos"),
        }
    vid = vid_id_from_url(it.get("url", ""))
    if not vid:
        return None
    dur = it.get("duration")
    is_live = bool(it.get("isLive")) or dur == -1
    if dur is not None and dur <= 0:
        dur = None
    return {
        "kind": "video",
        "videoId": vid,
        "title": it.get("title", ""),
        "thumbnail": it.get("thumbnail") or f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
        "channelName": it.get("uploaderName", ""),
        "channelId": channel_id_from_url(it.get("uploaderUrl", "")),
        "channelAvatar": it.get("uploaderAvatar", ""),
        "duration": dur,
        "views": it.get("views"),
        "uploadedText": it.get("uploadedDate", ""),
        "isShort": bool(it.get("isShort")),
        "isLive": is_live,
    }


def norm_inv_item(it):
    if not isinstance(it, dict):
        return None
    t = it.get("type", "video")
    if t == "channel":
        thumbs = it.get("authorThumbnails") or []
        return {
            "kind": "channel",
            "channelId": it.get("authorId", ""),
            "title": it.get("author", ""),
            "thumbnail": thumbs[-1]["url"] if thumbs else "",
            "subscribers": it.get("subCount"),
            "description": it.get("description", ""),
            "verified": bool(it.get("authorVerified")),
        }
    if t == "playlist":
        return {
            "kind": "playlist",
            "title": it.get("title", ""),
            "thumbnail": it.get("playlistThumbnail", ""),
            "channelName": it.get("author", ""),
            "videoCount": it.get("videoCount"),
        }
    vid = it.get("videoId", "")
    if not vid:
        return None
    thumbs = it.get("videoThumbnails") or []
    thumb = ""
    for pref in ("maxres", "sddefault", "high", "medium"):
        for th in thumbs:
            if th.get("quality") == pref:
                thumb = th.get("url", "")
                break
        if thumb:
            break
    if not thumb and thumbs:
        thumb = thumbs[0].get("url", "")
    avatars = it.get("authorThumbnails") or []
    dur = it.get("lengthSeconds")
    if dur is not None and dur <= 0:
        dur = None
    return {
        "kind": "video",
        "videoId": vid,
        "title": it.get("title", ""),
        "thumbnail": thumb or f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
        "channelName": it.get("author", ""),
        "channelId": it.get("authorId", ""),
        "channelAvatar": avatars[-1]["url"] if avatars else "",
        "duration": dur,
        "views": it.get("viewCount"),
        "uploadedText": it.get("publishedText", ""),
        "isShort": bool(dur and 0 < dur <= 60),
        "isLive": bool(it.get("liveNow")),
    }


def norm_list(items, source):
    out = []
    for it in items or []:
        n = norm_piped_item(it) if source == "piped" else norm_inv_item(it)
        if n:
            out.append(n)
    return out


# ---------- API 実装 ----------

def api_trending(region="JP"):
    key = f"trending:{region}"
    cached = cache_get(key)
    if cached:
        return cached
    data, base = try_instances(PIPED_INSTANCES, f"/trending?region={region}")
    if isinstance(data, list) and data:
        result = {"source": f"Piped ({urllib.parse.urlparse(base).netloc})",
                  "items": norm_list(data, "piped")}
        cache_set(key, result, 600)
        return result
    data, base = try_instances(INVIDIOUS_INSTANCES, f"/api/v1/trending?region={region}")
    if isinstance(data, list) and data:
        result = {"source": f"Invidious ({urllib.parse.urlparse(base).netloc})",
                  "items": norm_list(data, "invidious")}
        cache_set(key, result, 600)
        return result
    raise UpstreamError("トレンド取得先のインスタンスがすべて応答しませんでした")


def api_search(q, filt="all", sort="relevance"):
    key = f"search:{q}:{filt}:{sort}"
    cached = cache_get(key)
    if cached:
        return cached
    piped_filter = {"all": "all", "videos": "videos", "channels": "channels",
                    "playlists": "playlists", "shorts": "videos"}.get(filt, "all")
    path = f"/search?q={urllib.parse.quote(q)}&filter={piped_filter}"
    data, base = try_instances(PIPED_INSTANCES, path)
    if isinstance(data, dict) and data.get("items") is not None:
        items = norm_list(data["items"], "piped")
        result = {"source": f"Piped ({urllib.parse.urlparse(base).netloc})", "items": items}
    else:
        inv_type = {"all": "all", "videos": "video", "channels": "channel",
                    "playlists": "playlist", "shorts": "video"}.get(filt, "all")
        inv_sort = {"relevance": "relevance", "views": "view_count",
                    "date": "upload_date"}.get(sort, "relevance")
        path = (f"/api/v1/search?q={urllib.parse.quote(q)}&type={inv_type}"
                f"&sort_by={inv_sort}&region=JP")
        data, base = try_instances(INVIDIOUS_INSTANCES, path)
        if isinstance(data, list):
            result = {"source": f"Invidious ({urllib.parse.urlparse(base).netloc})",
                      "items": norm_list(data, "invidious")}
        else:
            raise UpstreamError("検索先のインスタンスがすべて応答しませんでした")
    if filt == "shorts":
        def is_short(i):
            if i["kind"] != "video":
                return False
            dur = i.get("duration") or 0
            return bool(i.get("isShort") or (0 < dur <= 180)
                        or ("#shorts" in i.get("title", "").lower() and 0 < dur <= 240))
        items = [i for i in result["items"] if is_short(i)]
        # Shortsは検索で拾いにくいので、別クエリでも集めて補う
        if len(items) < 10:
            for extra_q in (f"#shorts {q}", f"{q} #shorts バズ"):
                try:
                    extra = api_search(extra_q, "videos", sort)
                except Exception:
                    continue
                seen = {i["videoId"] for i in items}
                items += [i for i in extra["items"]
                          if is_short(i) and i["videoId"] not in seen]
                if len(items) >= 14:
                    break
        result["items"] = items
    if sort == "views":
        result["items"].sort(key=lambda i: -(i.get("views") or 0))
    cache_set(key, result, 300)
    return result


def api_suggestions(q):
    data, _ = try_instances(PIPED_INSTANCES,
                            f"/suggestions?query={urllib.parse.quote(q)}", timeout=6)
    if isinstance(data, list):
        return {"suggestions": data[:10]}
    data, _ = try_instances(INVIDIOUS_INSTANCES,
                            f"/api/v1/search/suggestions?q={urllib.parse.quote(q)}",
                            timeout=6)
    if isinstance(data, dict):
        return {"suggestions": (data.get("suggestions") or [])[:10]}
    return {"suggestions": []}


def oembed_meta(video_id):
    """公式oEmbedでタイトル・チャンネルだけでも確実に取る最終フォールバック。"""
    url = ("https://www.youtube.com/oembed?url="
           + urllib.parse.quote(f"https://www.youtube.com/watch?v={video_id}")
           + "&format=json")
    try:
        d = fetch_json(url, timeout=8)
        return {"title": d.get("title", ""), "channelName": d.get("author_name", ""),
                "thumbnail": d.get("thumbnail_url", "")}
    except Exception:
        return {}


def api_video(video_id):
    if not re.fullmatch(r"[\w-]{6,20}", video_id):
        raise ValueError("video id が不正です")
    key = f"video:{video_id}"
    cached = cache_get(key)
    if cached:
        return cached
    result = {"videoId": video_id, "streams": [], "related": [], "source": "",
              "title": "", "channelName": "", "channelId": "", "channelAvatar": "",
              "description": "", "views": None, "likes": None, "duration": None,
              "uploadedText": "", "subscribers": None}
    # 1) Piped streams
    data, base = try_instances(PIPED_INSTANCES, f"/streams/{video_id}", timeout=12)
    if isinstance(data, dict) and data.get("title"):
        result.update({
            "title": data.get("title", ""),
            "channelName": data.get("uploader", ""),
            "channelId": channel_id_from_url(data.get("uploaderUrl", "")),
            "channelAvatar": data.get("uploaderAvatar", ""),
            "description": data.get("description", "") or "",
            "views": data.get("views"), "likes": data.get("likes"),
            "duration": data.get("duration"),
            "uploadedText": data.get("uploadDate", ""),
            "subscribers": data.get("uploaderSubscriberCount"),
            "related": norm_list(data.get("relatedStreams"), "piped"),
            "source": f"Piped ({urllib.parse.urlparse(base).netloc})",
        })
        for s in data.get("videoStreams") or []:
            if s.get("videoOnly"):
                continue  # 音声なしストリームは単体再生に使わない
            result["streams"].append({
                "quality": s.get("quality", ""), "url": s.get("url", ""),
                "mimeType": s.get("mimeType", ""), "format": s.get("format", ""),
            })
    # 2) Invidious videos（Pipedで取れなかった分を補完）
    if not result["title"] or not result["streams"]:
        data, base = try_instances(INVIDIOUS_INSTANCES,
                                   f"/api/v1/videos/{video_id}?region=JP", timeout=12)
        if isinstance(data, dict) and data.get("title"):
            if not result["title"]:
                avatars = data.get("authorThumbnails") or []
                result.update({
                    "title": data.get("title", ""),
                    "channelName": data.get("author", ""),
                    "channelId": data.get("authorId", ""),
                    "channelAvatar": avatars[-1]["url"] if avatars else "",
                    "description": data.get("description", "") or "",
                    "views": data.get("viewCount"), "likes": data.get("likeCount"),
                    "duration": data.get("lengthSeconds"),
                    "uploadedText": data.get("publishedText", ""),
                    "subscribers": data.get("subCount"),
                    "related": norm_list(data.get("recommendedVideos"), "invidious"),
                    "source": f"Invidious ({urllib.parse.urlparse(base).netloc})",
                })
            if not result["streams"]:
                for s in data.get("formatStreams") or []:
                    result["streams"].append({
                        "quality": s.get("qualityLabel", ""), "url": s.get("url", ""),
                        "mimeType": s.get("type", ""), "format": s.get("container", ""),
                    })
                if result["streams"] and "Invidious" not in result["source"]:
                    result["source"] += " + Invidious streams"
    # 3) oEmbed でメタ情報だけでも
    if not result["title"]:
        meta = oembed_meta(video_id)
        result.update({k: v for k, v in meta.items() if v})
        result["source"] = result["source"] or "YouTube oEmbed（メタ情報のみ）"
    result.setdefault("thumbnail", f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg")
    # 関連動画が空ならタイトル検索で補う
    if not result["related"] and result["title"]:
        try:
            found = api_search(result["title"][:40], "videos")
            result["related"] = [i for i in found["items"]
                                 if i.get("videoId") != video_id][:15]
        except Exception:
            pass
    cache_set(key, result, 300)
    return result


def api_comments(video_id):
    data, base = try_instances(PIPED_INSTANCES, f"/comments/{video_id}", timeout=12)
    if isinstance(data, dict) and data.get("comments") is not None:
        comments = []
        for c in data["comments"][:30]:
            comments.append({
                "author": c.get("author", ""), "avatar": c.get("thumbnail", ""),
                "text": c.get("commentText", ""), "likes": c.get("likeCount"),
                "timeText": c.get("commentedTime", ""), "pinned": bool(c.get("pinned")),
            })
        return {"source": f"Piped ({urllib.parse.urlparse(base).netloc})",
                "commentCount": data.get("commentCount"), "comments": comments}
    data, base = try_instances(INVIDIOUS_INSTANCES,
                               f"/api/v1/comments/{video_id}", timeout=12)
    if isinstance(data, dict) and data.get("comments") is not None:
        comments = []
        for c in data["comments"][:30]:
            avatars = c.get("authorThumbnails") or []
            comments.append({
                "author": c.get("author", ""),
                "avatar": avatars[-1]["url"] if avatars else "",
                "text": c.get("content", ""), "likes": c.get("likeCount"),
                "timeText": c.get("publishedText", ""),
                "pinned": bool(c.get("isPinned")),
            })
        return {"source": f"Invidious ({urllib.parse.urlparse(base).netloc})",
                "commentCount": data.get("commentCount"), "comments": comments}
    raise UpstreamError("コメント取得先がすべて応答しませんでした")


def api_channel(channel_id):
    if not re.fullmatch(r"[\w-]{10,40}", channel_id):
        raise ValueError("channel id が不正です")
    key = f"channel:{channel_id}"
    cached = cache_get(key)
    if cached:
        return cached
    data, base = try_instances(PIPED_INSTANCES, f"/channel/{channel_id}", timeout=12)
    if isinstance(data, dict) and data.get("name"):
        result = {
            "channelId": channel_id, "name": data.get("name", ""),
            "avatar": data.get("avatarUrl", ""), "banner": data.get("bannerUrl", ""),
            "description": data.get("description", "") or "",
            "subscribers": data.get("subscriberCount"),
            "verified": bool(data.get("verified")),
            "items": norm_list(data.get("relatedStreams"), "piped"),
            "source": f"Piped ({urllib.parse.urlparse(base).netloc})",
        }
        cache_set(key, result, 600)
        return result
    data, base = try_instances(INVIDIOUS_INSTANCES,
                               f"/api/v1/channels/{channel_id}", timeout=12)
    if isinstance(data, dict) and data.get("author"):
        avatars = data.get("authorThumbnails") or []
        banners = data.get("authorBanners") or []
        result = {
            "channelId": channel_id, "name": data.get("author", ""),
            "avatar": avatars[-1]["url"] if avatars else "",
            "banner": banners[-1]["url"] if banners else "",
            "description": data.get("description", "") or "",
            "subscribers": data.get("subCount"),
            "verified": bool(data.get("authorVerified")),
            "items": norm_list(data.get("latestVideos"), "invidious"),
            "source": f"Invidious ({urllib.parse.urlparse(base).netloc})",
        }
        cache_set(key, result, 600)
        return result
    raise UpstreamError("チャンネル取得先がすべて応答しませんでした")


class UpstreamError(Exception):
    pass


# ---------- 認証（共通パスワード＋署名トークンCookie） ----------

def make_token(remember):
    exp = int(time.time()) + (60 * 60 * 24 * 30 if remember else 60 * 60 * 12)
    payload = f"{exp}.{secrets.token_hex(8)}"
    sig = hmac.new(SECRET, payload.encode(), hashlib.sha256).hexdigest()
    return f"{payload}.{sig}", exp


def check_token(token):
    try:
        exp_s, _nonce, sig = token.split(".")
        payload = f"{exp_s}.{_nonce}"
        expected = hmac.new(SECRET, payload.encode(), hashlib.sha256).hexdigest()
        return hmac.compare_digest(sig, expected) and int(exp_s) > time.time()
    except Exception:
        return False


class Handler(BaseHTTPRequestHandler):
    server_version = "DowaTube/1.0"

    def log_message(self, fmt, *args):  # 静かに
        pass

    # -- helpers
    def send_json(self, obj, status=200, extra_headers=None):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def read_json(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > 100_000:
            return {}
        try:
            return json.loads(self.rfile.read(length).decode("utf-8", "replace"))
        except Exception:
            return {}

    def authed(self):
        cookie = self.headers.get("Cookie") or ""
        for part in cookie.split(";"):
            part = part.strip()
            if part.startswith("dowa_auth="):
                return check_token(part[len("dowa_auth="):])
        return False

    # -- routes
    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path, qs = parsed.path, urllib.parse.parse_qs(parsed.query)
        try:
            if path in ("/", "/index.html"):
                return self.serve_index()
            if path == "/healthz":
                return self.send_json({"ok": True, "app": "dowa-w-tube"})
            if path == "/api/session":
                return self.send_json({"authed": self.authed()})
            if path.startswith("/api/"):
                if not self.authed():
                    return self.send_json({"error": "ログインが必要です"}, 401)
                return self.handle_api(path, qs)
            return self.send_json({"error": "not found"}, 404)
        except UpstreamError as e:
            return self.send_json({"error": str(e)}, 502)
        except ValueError as e:
            return self.send_json({"error": str(e)}, 400)
        except BrokenPipeError:
            pass
        except Exception as e:  # noqa: BLE001
            return self.send_json({"error": f"サーバーエラー: {e}"}, 500)

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/api/login":
            body = self.read_json()
            pw = str(body.get("password", ""))
            remember = bool(body.get("remember"))
            if hmac.compare_digest(pw, PASSWORD):
                token, exp = make_token(remember)
                max_age = exp - int(time.time())
                cookie = (f"dowa_auth={token}; Path=/; HttpOnly; SameSite=Lax; "
                          f"Max-Age={max_age}")
                return self.send_json({"ok": True}, extra_headers={"Set-Cookie": cookie})
            time.sleep(0.6)  # 総当たりを少し遅くする
            return self.send_json({"error": "パスワードが違います"}, 401)
        if parsed.path == "/api/logout":
            return self.send_json(
                {"ok": True},
                extra_headers={"Set-Cookie": "dowa_auth=; Path=/; HttpOnly; Max-Age=0"})
        return self.send_json({"error": "not found"}, 404)

    def handle_api(self, path, qs):
        def q(name, default=""):
            return (qs.get(name) or [default])[0]

        if path == "/api/trending":
            return self.send_json(api_trending(q("region", "JP")))
        if path == "/api/search":
            query = q("q").strip()
            if not query:
                return self.send_json({"error": "検索ワードが空です"}, 400)
            return self.send_json(api_search(query, q("filter", "all"), q("sort", "relevance")))
        if path == "/api/suggestions":
            query = q("q").strip()
            return self.send_json(api_suggestions(query) if query else {"suggestions": []})
        m = re.fullmatch(r"/api/video/([\w-]+)", path)
        if m:
            return self.send_json(api_video(m.group(1)))
        m = re.fullmatch(r"/api/comments/([\w-]+)", path)
        if m:
            return self.send_json(api_comments(m.group(1)))
        m = re.fullmatch(r"/api/channel/([\w-]+)", path)
        if m:
            return self.send_json(api_channel(m.group(1)))
        return self.send_json({"error": "not found"}, 404)

    def serve_index(self):
        index = BASE / "index.html"
        if not index.exists():
            return self.send_json({"error": "index.html がありません"}, 500)
        body = index.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(body)


if __name__ == "__main__":
    print(f"どわーw tube 起動: http://0.0.0.0:{PORT}  (パスワードは環境変数 DOWA_PASSWORD)")
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
