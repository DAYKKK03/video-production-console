"""Safe dual-channel Douyin connectors: Official douyin-open-cli + TikHub public API."""

from datetime import datetime
from http.client import HTTPException
import json
from pathlib import Path
import re
import shutil
import subprocess
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit, urlunsplit
from urllib.request import Request, urlopen

import director_pipeline
import settings_store


DEFAULT_TIKHUB_BASE_URL = "https://api.tikhub.io"
DEPRECATED_TIKHUB_HOSTS = {"mcp.tikhub.io": "api.tikhub.io"}
HTTP_URL_PATTERN = re.compile(r"https?://[A-Za-z0-9._~:/?#\[\]@!$&'()*+,;=%-]+", re.IGNORECASE)
TRAILING_PUNCTUATION = re.compile(r"[),.;!?\]}，。！？；：、）】》”’]+$")
MAX_SHARE_TEXT_LENGTH = 4000
MAX_API_BYTES = 4 * 1024 * 1024
TIKHUB_VIDEO_PATH = "/api/v1/douyin/web/fetch_one_video_by_share_url"
TIKHUB_HOT_GET_PATH = "/api/v1/douyin/app/v1/fetch_hot_search_result"
TIKHUB_HOT_POST_PATH = "/api/v1/douyin/billboard/fetch_hot_total_search_list"
TIKHUB_HEALTH_PATH = "/api/v1/tikhub/user/get_user_info"
OFFICIAL_CLI_NAME = "douyin-open-cli"
OFFICIAL_CLI_TIMEOUT = 25


def _now():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def is_douyin_url(value):
    if not isinstance(value, str) or not value.strip():
        return False
    try:
        parsed = urlsplit(value.strip())
    except ValueError:
        return False
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in ("http", "https") or not host:
        return False
    return (
        host == "douyin.com"
        or host.endswith(".douyin.com")
        or host == "iesdouyin.com"
        or host.endswith(".iesdouyin.com")
    )


def extract_douyin_url(text):
    """Extract the first valid Douyin URL from share copy or direct link."""
    if not isinstance(text, str):
        return None
    cleaned = text.strip()
    if not cleaned or len(cleaned) > MAX_SHARE_TEXT_LENGTH:
        return None
    for candidate in HTTP_URL_PATTERN.findall(cleaned):
        normalized = TRAILING_PUNCTUATION.sub("", candidate)
        if is_douyin_url(normalized):
            return normalized
    return None


def normalize_tikhub_base_url(value):
    raw = (value or "").strip() if isinstance(value, str) else ""
    if not raw:
        return DEFAULT_TIKHUB_BASE_URL
    try:
        parsed = urlsplit(raw)
        if (
            parsed.scheme not in ("http", "https")
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
            or any(ch.isspace() or ord(ch) < 32 for ch in raw)
        ):
            raise ValueError("TikHub Base URL 须为有效的 HTTP(S) 地址。")
        _ = parsed.port
        host = parsed.hostname.lower()
        if host in DEPRECATED_TIKHUB_HOSTS:
            netloc = DEPRECATED_TIKHUB_HOSTS[host]
            if parsed.port:
                netloc = f"{netloc}:{parsed.port}"
            parsed = parsed._replace(netloc=netloc)
        return urlunsplit((parsed.scheme, parsed.netloc, parsed.path.rstrip("/"), "", ""))
    except ValueError:
        raise ValueError("TikHub Base URL 须为有效的 HTTP(S) 地址。") from None


# ---------------------------------------------------------------------------
# 1. Official Douyin Open CLI (douyin-open-cli) — OAuth QR + Read-Only Sync
# ---------------------------------------------------------------------------

def find_douyin_cli(settings_path=None):
    config = settings_store.load_settings(settings_path)
    configured = (config.get("douyin_cli_path") or "").strip()
    candidates = []
    if configured:
        candidates.append(Path(configured).expanduser())
    candidates.append(Path.home() / ".local" / "bin" / OFFICIAL_CLI_NAME)
    which_hit = shutil.which(OFFICIAL_CLI_NAME)
    if which_hit:
        candidates.append(Path(which_hit))
    for path in candidates:
        try:
            if path.is_file():
                return str(path)
        except OSError:
            continue
    return ""


def find_tikhub_cli():
    return shutil.which("tikhub") or ""


def _parse_cli_json(stdout):
    text = (stdout or "").strip()
    if not text:
        return {}
    try:
        parsed = json.loads(text)
        return parsed if isinstance(parsed, dict) else {"data": parsed}
    except ValueError:
        pass
    for line in reversed(text.splitlines()):
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                parsed = json.loads(line)
                if isinstance(parsed, dict):
                    return parsed
            except ValueError:
                continue
    return {"raw_text": text}


def _run_cli(args, runner=None, timeout=OFFICIAL_CLI_TIMEOUT):
    exec_fn = subprocess.run if runner is None else runner
    return exec_fn(
        args,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def get_douyin_cli_status(settings_path=None, runner=None):
    cli = find_douyin_cli(settings_path)
    if not cli:
        return {
            "installed": False,
            "path": "",
            "version": "",
            "logged_in": False,
            "credential_status": "not_installed",
            "account": {},
            "message": "本机未检测到 douyin-open-cli，请先安装抖音官方 CLI。",
        }
    version = ""
    try:
        ver_proc = _run_cli([cli, "--version"], runner=runner, timeout=8)
        ver_out = (ver_proc.stdout or ver_proc.stderr or "").strip()
        if ver_out:
            version = ver_out.splitlines()[0].strip()
    except (OSError, subprocess.SubprocessError):
        return {
            "installed": False,
            "path": cli,
            "version": "",
            "logged_in": False,
            "credential_status": "exec_failed",
            "account": {},
            "message": "douyin-open-cli 执行失败，请检查文件权限或路径。",
        }

    logged_in = False
    credential_status = "unknown"
    account = {}
    try:
        st_proc = _run_cli([cli, "auth", "status", "--output", "json"], runner=runner, timeout=12)
        payload = _parse_cli_json(st_proc.stdout)
        data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
        if isinstance(data, dict):
            logged_in = bool(data.get("logged_in"))
            credential_status = str(data.get("credential_status") or ("logged_in" if logged_in else "unauthenticated"))
            if data.get("open_id"):
                account["open_id"] = str(data["open_id"])
            if data.get("expires_at"):
                account["expires_at"] = str(data["expires_at"])
            if data.get("nickname"):
                account["nickname"] = str(data["nickname"])
    except (OSError, subprocess.SubprocessError):
        credential_status = "status_error"

    if logged_in:
        msg = f"抖音官方 CLI 已就绪（{version or '已安装'}），已登录授权。"
    else:
        msg = f"抖音官方 CLI 已安装（{version or '已安装'}），尚未扫码登录。"
    return {
        "installed": True,
        "path": cli,
        "version": version,
        "logged_in": logged_in,
        "credential_status": credential_status,
        "account": account,
        "message": msg,
    }


def begin_douyin_qr_login(settings_path=None, runner=None, force=False):
    cli = find_douyin_cli(settings_path)
    if not cli:
        raise ValueError("未找到本机 douyin-open-cli，请先安装后再扫码登录。")
    cmd = [cli, "auth", "login", "--begin", "--output", "json"]
    if force:
        cmd.append("--force")
    proc = _run_cli(cmd, runner=runner, timeout=OFFICIAL_CLI_TIMEOUT)
    payload = _parse_cli_json(proc.stdout)
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    status = str(data.get("status") or "").lower()
    if status == "success" or data.get("logged_in"):
        return {
            "status": "authorized",
            "qr_image_path": "",
            "expires_at": str(data.get("expires_at") or ""),
            "verification_url": "",
            "message": "已有有效授权，无需重新扫码。",
        }
    qr_path = str(data.get("qr_image_path") or "").strip()
    verification_url = str(data.get("verification_url") or "").strip()
    expires_at = str(data.get("expires_at") or "").strip()
    if qr_path:
        candidate = Path(qr_path)
        if not candidate.is_file() or candidate.suffix.lower() != ".png":
            qr_path = ""
    if status == "pending" or qr_path or verification_url:
        return {
            "status": "pending",
            "qr_image_path": qr_path,
            "expires_at": expires_at,
            "verification_url": verification_url,
            "message": "请使用手机抖音「扫一扫」扫描下方二维码，确认后点击「我已扫码，确认授权」。",
        }
    err = payload.get("error")
    err_msg = (err.get("message") if isinstance(err, dict) else str(err or "")).strip()
    raise RuntimeError(err_msg or (proc.stderr or "").strip() or "发起抖音扫码登录失败。")


def complete_douyin_qr_login(settings_path=None, runner=None):
    cli = find_douyin_cli(settings_path)
    if not cli:
        raise ValueError("未找到本机 douyin-open-cli。")
    proc = _run_cli([cli, "auth", "login", "--complete", "--output", "json"],
                    runner=runner, timeout=OFFICIAL_CLI_TIMEOUT)
    payload = _parse_cli_json(proc.stdout)
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    status = str(data.get("status") or "").lower()
    ok_flag = payload.get("ok")
    if status == "success" or (ok_flag is True and status not in ("pending", "failed")):
        account = {}
        if data.get("open_id"):
            account["open_id"] = str(data["open_id"])
        if data.get("expires_at"):
            account["expires_at"] = str(data["expires_at"])
        return {
            "status": "authorized",
            "retry_after_seconds": 0,
            "account": account,
            "message": "抖音官方授权登录成功。",
        }
    if status == "pending":
        retry_after = int(data.get("retry_after_seconds") or 2)
        return {
            "status": "pending",
            "retry_after_seconds": max(1, retry_after),
            "account": {},
            "message": "尚未检测到手机端确认，请在抖音 App 确认授权后再点一次。",
        }
    err = payload.get("error")
    err_msg = (err.get("message") if isinstance(err, dict) else str(err or "")).strip()
    return {
        "status": "failed",
        "retry_after_seconds": 0,
        "account": {},
        "message": err_msg or "扫码登录未完成或二维码已过期，请重新获取二维码。",
    }


def _extract_video_rows(payload):
    if not isinstance(payload, dict):
        return []
    candidates = [
        payload.get("data", {}).get("list") if isinstance(payload.get("data"), dict) else None,
        payload.get("data", {}).get("data", {}).get("list")
        if isinstance(payload.get("data"), dict) and isinstance(payload["data"].get("data"), dict) else None,
        payload.get("data", {}).get("video_list") if isinstance(payload.get("data"), dict) else None,
        payload.get("list"),
        payload.get("videos"),
    ]
    for rows in candidates:
        if isinstance(rows, list):
            return [row for row in rows if isinstance(row, dict)]
    return []


def _normalize_official_video(row):
    stats = row.get("statistics") if isinstance(row.get("statistics"), dict) else {}
    item_id = str(row.get("item_id") or row.get("video_id") or row.get("aweme_id") or "").strip()
    title = str(row.get("title") or row.get("desc") or "未命名作品").strip()
    cover = row.get("cover") or row.get("cover_url") or ""
    if isinstance(cover, dict):
        urls = cover.get("url_list") or []
        cover = urls[0] if isinstance(urls, list) and urls else ""
    return {
        "item_id": item_id,
        "title": title,
        "create_time": row.get("create_time") or 0,
        "cover_url": str(cover or ""),
        "share_url": str(row.get("share_url") or ""),
        "play_count": int(stats.get("play_count", row.get("play_count", 0)) or 0),
        "digg_count": int(stats.get("digg_count", row.get("digg_count", 0)) or 0),
        "comment_count": int(stats.get("comment_count", row.get("comment_count", 0)) or 0),
        "share_count": int(stats.get("share_count", row.get("share_count", 0)) or 0),
    }


def list_official_videos(limit=20, data_dir=None, settings_path=None, runner=None, refresh=False):
    directory = director_pipeline._directory(data_dir)
    cache_path = directory / "douyin_my_videos.json"
    if not refresh and cache_path.is_file():
        cached = director_pipeline._read_json(cache_path, None)
        if isinstance(cached, dict) and isinstance(cached.get("videos"), list):
            return cached

    status = get_douyin_cli_status(settings_path=settings_path, runner=runner)
    if not status["installed"]:
        return {
            "fetched_at": None,
            "logged_in": False,
            "installed": False,
            "videos": [],
            "message": status["message"],
        }
    if not status["logged_in"]:
        return {
            "fetched_at": None,
            "logged_in": False,
            "installed": True,
            "videos": [],
            "message": "请先在「设置」中扫码登录抖音官方 CLI，即可同步自己的已发布作品。",
        }

    count = max(1, min(30, int(limit)))
    proc = _run_cli(
        [status["path"], "video", "list", "--count", str(count), "--output", "json"],
        runner=runner,
        timeout=OFFICIAL_CLI_TIMEOUT,
    )
    payload = _parse_cli_json(proc.stdout)
    if payload.get("ok") is False:
        err = payload.get("error")
        err_msg = (err.get("message") if isinstance(err, dict) else str(err or "")).strip()
        raise RuntimeError(err_msg or "拉取抖音作品列表失败，请确认授权状态。")

    videos = [_normalize_official_video(row) for row in _extract_video_rows(payload)]
    result = {
        "fetched_at": _now(),
        "logged_in": True,
        "installed": True,
        "videos": videos,
        "message": f"已同步 {len(videos)} 条抖音作品。" if videos else "当前账号暂未返回可读取的作品。",
    }
    director_pipeline._atomic_write(cache_path, director_pipeline._json_bytes(result))
    return result


# ---------------------------------------------------------------------------
# 2. TikHub Commercial Data API (Public Data Only — Zero Account Cookie Risk)
# ---------------------------------------------------------------------------

def tikhub_request(
    path,
    params=None,
    *,
    method="GET",
    payload=None,
    settings_path=None,
    opener=None,
    timeout=15.0,
    max_retries=1,
    api_key=None,
    base_url=None,
):
    config = settings_store.load_settings(settings_path)
    token = (api_key if api_key is not None else config.get("tikhub_api_key") or "").strip()
    if not token:
        raise ValueError("尚未配置 TikHub API Key，请先到「设置 → 抖音双通道接入」填写。")
    root = normalize_tikhub_base_url(base_url if base_url is not None else config.get("tikhub_base_url"))
    url = root + (path if path.startswith("/") else "/" + path)
    if params:
        url = url + "?" + urlencode(params)
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "User-Agent": "StudioConsole/1.0",
    }
    body = None
    if payload is not None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"

    open_fn = urlopen if opener is None else opener if callable(opener) else opener.open
    attempts = max(1, int(max_retries) + 1)
    last_error = None
    for attempt in range(attempts):
        req = Request(url, data=body, headers=headers, method=method)
        try:
            with open_fn(req, timeout=timeout) as response:
                raw = response.read(MAX_API_BYTES + 1)
            if len(raw) > MAX_API_BYTES:
                raise ValueError("TikHub 返回内容超过大小限制。")
            data = json.loads(raw.decode("utf-8"))
            if not isinstance(data, dict):
                raise ValueError("TikHub 返回格式异常。")
            return data
        except HTTPError as exc:
            if exc.code in (401, 403):
                raise ValueError("TikHub API Key 无效或权限不足，请检查密钥与余额。") from None
            if exc.code >= 500 or exc.code == 429:
                last_error = f"TikHub 服务繁忙（HTTP {exc.code}）"
                if attempt + 1 < attempts:
                    time.sleep(0.3)
                    continue
                raise RuntimeError(last_error) from None
            raise RuntimeError(f"TikHub 请求失败（HTTP {exc.code}）。") from None
        except (URLError, TimeoutError, OSError, HTTPException) as exc:
            last_error = f"TikHub 网络请求失败：{exc}"
            if attempt + 1 < attempts:
                time.sleep(0.3)
                continue
            raise RuntimeError(last_error) from None
        except ValueError as exc:
            raise ValueError(f"TikHub 返回内容无法解析：{exc}") from None
    raise RuntimeError(last_error or "TikHub 请求失败。")


def probe_tikhub(config, opener=None):
    key = (config.get("tikhub_api_key") or "").strip()
    if not key:
        return False
    try:
        data = tikhub_request(
            TIKHUB_HEALTH_PATH,
            api_key=key,
            base_url=config.get("tikhub_base_url"),
            opener=opener,
            timeout=8.0,
            max_retries=0,
        )
        code = data.get("code")
        return code in (200, 0, None) and bool(data.get("data", True))
    except (ValueError, RuntimeError):
        return False


def _dig(obj, path):
    cur = obj
    for seg in path:
        if isinstance(seg, int):
            if not isinstance(cur, list) or seg >= len(cur):
                return None
            cur = cur[seg]
        else:
            if not isinstance(cur, dict) or seg not in cur:
                return None
            cur = cur[seg]
    return cur


_TIKHUB_MEDIA_PATHS = (
    ("music.play_url", "audio", "mp3", (
        ("data", "aweme_detail", "music", "play_url", "url_list"),
        ("aweme_detail", "music", "play_url", "url_list"),
    )),
    ("video.bit_rate.play_addr", "video", "mp4", (
        ("data", "aweme_detail", "video", "bit_rate", 0, "play_addr", "url_list"),
        ("aweme_detail", "video", "bit_rate", 0, "play_addr", "url_list"),
    )),
    ("video.play_addr_265", "video", "mp4", (
        ("data", "aweme_detail", "video", "play_addr_265", "url_list"),
        ("aweme_detail", "video", "play_addr_265", "url_list"),
    )),
    ("video.play_addr", "video", "mp4", (
        ("data", "aweme_detail", "video", "play_addr", "url_list"),
        ("aweme_detail", "video", "play_addr", "url_list"),
    )),
    ("video.play_addr_h264", "video", "mp4", (
        ("data", "aweme_detail", "video", "play_addr_h264", "url_list"),
        ("aweme_detail", "video", "play_addr_h264", "url_list"),
    )),
    ("video.download_addr", "video", "mp4", (
        ("data", "aweme_detail", "video", "download_addr", "url_list"),
        ("aweme_detail", "video", "download_addr", "url_list"),
    )),
    ("video.play_addr_lowbr", "video", "mp4", (
        ("data", "aweme_detail", "video", "play_addr_lowbr", "url_list"),
        ("aweme_detail", "video", "play_addr_lowbr", "url_list"),
    )),
)


def extract_tikhub_media_candidates(payload):
    candidates = []
    seen = set()
    for label, kind, fmt, variants in _TIKHUB_MEDIA_PATHS:
        for path in variants:
            urls = _dig(payload, path)
            if isinstance(urls, list):
                for url in urls:
                    if isinstance(url, str) and url.startswith(("http://", "https://")) and url not in seen:
                        seen.add(url)
                        candidates.append({"url": url, "kind": kind, "format": fmt, "path": label})
                        break
            if any(c["path"] == label for c in candidates):
                break
    return candidates


def _extract_hot_search_rows(payload):
    paths = (
        ("data", "data", "word_list"),
        ("data", "word_list"),
        ("data", "data", "list"),
        ("data", "list"),
        ("word_list",),
    )
    for path in paths:
        rows = _dig(payload, path)
        if isinstance(rows, list) and rows:
            return [row for row in rows if isinstance(row, dict)]
    return []


def fetch_tikhub_douyin_hot_search(settings_path=None, opener=None, timeout=8.0):
    """Fetch Douyin hot search list via TikHub and return (title, url, summary) tuples."""
    payload = None
    try:
        payload = tikhub_request(
            TIKHUB_HOT_GET_PATH,
            settings_path=settings_path,
            opener=opener,
            timeout=timeout,
            max_retries=1,
        )
    except RuntimeError:
        payload = tikhub_request(
            TIKHUB_HOT_POST_PATH,
            method="POST",
            payload={"page_num": 1, "page_size": 25, "date_window": 24},
            settings_path=settings_path,
            opener=opener,
            timeout=timeout,
            max_retries=0,
        )
    rows = _extract_hot_search_rows(payload)
    results = []
    for row in rows:
        title = str(row.get("word") or row.get("sentence") or row.get("title") or "").strip()
        if not title:
            continue
        hot_val = row.get("hot_value") or row.get("view_count") or ""
        label = str(row.get("label_name") or row.get("word_type") or "").strip()
        summary_parts = []
        if hot_val:
            summary_parts.append(f"抖音热度 {hot_val}")
        if label:
            summary_parts.append(label)
        url = str(row.get("url") or f"https://www.douyin.com/search/{urlencode({'q': title})[2:]}")
        results.append((title, url, " · ".join(summary_parts)))
    return results


def fetch_tikhub_douyin_video(share_text_or_url, settings_path=None, opener=None, timeout=15.0):
    share_url = extract_douyin_url(share_text_or_url)
    if not share_url:
        raise ValueError("未识别到有效的抖音链接，请粘贴抖音分享口令或 v.douyin.com 链接。")
    payload = tikhub_request(
        TIKHUB_VIDEO_PATH,
        params={"share_url": share_url},
        settings_path=settings_path,
        opener=opener,
        timeout=timeout,
        max_retries=1,
    )
    detail = _dig(payload, ("data", "aweme_detail")) or _dig(payload, ("aweme_detail",))
    if not isinstance(detail, dict):
        raise RuntimeError("TikHub 未返回有效的抖音作品详情，请确认链接公开可访问。")
    author = detail.get("author") if isinstance(detail.get("author"), dict) else {}
    stats = detail.get("statistics") if isinstance(detail.get("statistics"), dict) else {}
    duration_ms = detail.get("duration") or _dig(detail, ("video", "duration")) or 0
    duration_sec = round(float(duration_ms) / 1000.0, 1) if duration_ms and float(duration_ms) > 1000 else round(float(duration_ms or 0), 1)
    hashtags = []
    for extra in detail.get("text_extra") or []:
        if isinstance(extra, dict) and extra.get("hashtag_name"):
            tag = str(extra["hashtag_name"]).strip()
            if tag and tag not in hashtags:
                hashtags.append(tag)
    cover_urls = _dig(detail, ("video", "cover", "url_list")) or _dig(detail, ("video", "origin_cover", "url_list")) or []
    cover_url = cover_urls[0] if isinstance(cover_urls, list) and cover_urls else ""
    media_candidates = extract_tikhub_media_candidates(payload)
    return {
        "aweme_id": str(detail.get("aweme_id") or ""),
        "desc": str(detail.get("desc") or "").strip(),
        "author": str(author.get("nickname") or "").strip(),
        "duration_sec": duration_sec,
        "hashtags": hashtags,
        "cover_url": str(cover_url or ""),
        "share_url": share_url,
        "stats": {
            "digg_count": int(stats.get("digg_count") or 0),
            "comment_count": int(stats.get("comment_count") or 0),
            "share_count": int(stats.get("share_count") or 0),
            "collect_count": int(stats.get("collect_count") or 0),
        },
        "media_candidates": media_candidates,
        "media_url": media_candidates[0]["url"] if media_candidates else "",
    }


def analyze_douyin_share_url(share_text_or_url, data_dir=None, settings_path=None, opener=None, save=True):
    info = fetch_tikhub_douyin_video(share_text_or_url, settings_path=settings_path, opener=opener)
    text_parts = []
    if info["desc"]:
        text_parts.append(info["desc"])
    if info["hashtags"]:
        text_parts.append(" ".join(f"#{tag}" for tag in info["hashtags"]))
    body_text = "\n".join(text_parts).strip()
    if not body_text:
        raise ValueError("该抖音作品缺少可拆解的文字标题或文案，建议补充粘贴口播稿后再拆解。")
    title = info["desc"].splitlines()[0][:40] if info["desc"] else f"抖音作品 {info['aweme_id']}"
    result = director_pipeline.analyze_viral_content(
        text=body_text,
        title=title,
        source_url=info["share_url"],
        data_dir=data_dir,
        save=save,
    )
    result["douyin_meta"] = {
        "aweme_id": info["aweme_id"],
        "author": info["author"],
        "duration_sec": info["duration_sec"],
        "stats": info["stats"],
        "hashtags": info["hashtags"],
        "cover_url": info["cover_url"],
        "media_url": info["media_url"],
        "share_url": info["share_url"],
        "source_provider": "tikhub",
    }
    return result
