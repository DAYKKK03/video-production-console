"""Read-only OpenCLI connector for cross-platform research and safe CLI updates."""

from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import shutil
import subprocess


PACKAGE_NAME = "@jackwener/opencli"
CLI_TIMEOUT = 45
UPDATE_TIMEOUT = 90
MAX_QUERY_LEN = 120
MAX_LIMIT = 30

PLATFORMS = {
    "xiaohongshu": {"name": "小红书", "search_cmd": ("xiaohongshu", "search"), "hot_cmd": ("xiaohongshu", "feed")},
    "douyin": {"name": "抖音", "search_cmd": ("douyin", "search"), "hot_cmd": ("douyin", "hashtag", "hot")},
    "bilibili": {"name": "B站", "search_cmd": ("bilibili", "search"), "hot_cmd": ("bilibili", "hot")},
    "zhihu": {"name": "知乎", "search_cmd": ("zhihu", "search"), "hot_cmd": ("zhihu", "hot")},
    "twitter": {"name": "X / Twitter", "search_cmd": ("twitter", "search"), "hot_cmd": ("twitter", "trending")},
}


def _now():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _search_path():
    home = Path.home()
    extra = [
        str(home / ".local" / "bin"),
        str(home / ".hermes" / "node" / "bin"),
        "/opt/homebrew/bin",
        "/usr/local/bin",
    ]
    current = os.environ.get("PATH", "")
    parts = [p for p in extra + current.split(os.pathsep) if p]
    return os.pathsep.join(dict.fromkeys(parts))


def _env():
    env = dict(os.environ)
    env["PATH"] = _search_path()
    return env


def find_binary(name="opencli"):
    return shutil.which(name, path=_search_path())


def _run(argv, *, timeout=CLI_TIMEOUT):
    try:
        proc = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=_env(),
        )
    except FileNotFoundError as exc:
        raise RuntimeError(f"未找到命令：{argv[0]}") from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"命令执行超时（{timeout} 秒），请检查浏览器插件连接状态。") from exc
    return proc


def _parse_json_output(raw):
    text = (raw or "").strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    # Some CLI commands print notices before the JSON object/array.
    for marker in ("{", "["):
        idx = text.find(marker)
        if idx >= 0:
            try:
                return json.loads(text[idx:])
            except json.JSONDecodeError:
                continue
    return None


def _friendly_error(payload, stderr_text, stdout_text):
    msg = ""
    if isinstance(payload, dict):
        err = payload.get("error") or payload.get("message")
        if isinstance(err, dict):
            err = err.get("message") or err.get("error")
        if isinstance(err, str) and err.strip():
            msg = err.strip()
    if not msg:
        msg = (stderr_text or stdout_text or "").strip()[-600:]
    low = msg.lower()
    if "extension not connected" in low or "browser bridge" in low:
        return "OpenCLI 浏览器插件尚未连接：请先在 Chrome 加载 Browser Bridge 扩展并登录目标平台。"
    if "detached while handling command" in low:
        return "浏览器调试会话被中断：请先关掉 Chrome 里手动打开的创作者中心标签页，上传期间不要点浏览器顶部黄色「正在调试」横幅上的「取消」，然后重试。"
    if "fetch failed" in low:
        return "上传网络请求中断（fetch failed，本次未发出）：通常是全局代理/VPN 导致抖音国内视频上传节点断流。请将抖音/字节域名设为直连（或短暂关闭全局代理）后重试。"
    return msg or "OpenCLI 执行失败。"


def opencli_status(runner=None):
    """Return installation, daemon, and Chrome extension connectivity status."""
    binary = find_binary("opencli")
    base = {
        "installed": bool(binary),
        "binary": binary or "",
        "version": "",
        "daemon_running": False,
        "extension_connected": False,
        "latest_extension_version": "",
        "issues": [],
        "platforms": [{"id": pid, "name": info["name"]} for pid, info in PLATFORMS.items()],
        "safety_tip": "建议使用独立浏览器小号 Profile 做高频只读查询，并定期点击检查更新。",
        "checked_at": _now(),
    }
    if not binary:
        base["issues"] = ["尚未安装 @jackwener/opencli，可在下方点击「一键安装 / 更新」。"]
        return base

    exec_fn = runner or _run
    ver_proc = exec_fn([binary, "--version"], timeout=10)
    if ver_proc.returncode == 0:
        base["version"] = (ver_proc.stdout or "").strip().splitlines()[0] if (ver_proc.stdout or "").strip() else ""

    doc_proc = exec_fn([binary, "doctor"], timeout=20)
    payload = _parse_json_output(doc_proc.stdout)
    data = payload.get("data") if isinstance(payload, dict) and isinstance(payload.get("data"), dict) else {}
    if data:
        base["version"] = str(data.get("cliVersion") or base["version"])
        base["daemon_running"] = bool(data.get("daemonRunning"))
        base["extension_connected"] = bool(data.get("extensionConnected"))
        base["latest_extension_version"] = str(data.get("latestExtensionVersion") or "")
        issues = data.get("issues")
        if isinstance(issues, list):
            base["issues"] = [str(item) for item in issues if str(item).strip()]
    elif doc_proc.returncode != 0:
        base["issues"] = [_friendly_error(payload, doc_proc.stderr, doc_proc.stdout)]
    return base


def opencli_check_update(*, execute_upgrade=False, runner=None):
    """Check npm latest version of @jackwener/opencli and optionally upgrade."""
    exec_fn = runner or _run
    npm_bin = find_binary("npm")
    if not npm_bin:
        raise RuntimeError("未找到 npm，无法检查或更新 OpenCLI。")

    binary = find_binary("opencli")
    current = ""
    if binary:
        vp = exec_fn([binary, "--version"], timeout=10)
        if vp.returncode == 0 and (vp.stdout or "").strip():
            current = vp.stdout.strip().splitlines()[0]

    latest = ""
    view_proc = exec_fn([npm_bin, "view", PACKAGE_NAME, "version"], timeout=20)
    if view_proc.returncode == 0 and (view_proc.stdout or "").strip():
        latest = view_proc.stdout.strip().splitlines()[-1].strip()

    updated = False
    message = ""
    if execute_upgrade:
        up_proc = exec_fn([npm_bin, "install", "-g", f"{PACKAGE_NAME}@latest"], timeout=UPDATE_TIMEOUT)
        if up_proc.returncode != 0:
            raise RuntimeError(f"更新 OpenCLI 失败：{(up_proc.stderr or up_proc.stdout or '').strip()[-600:]}")
        # Ensure ~/.local/bin/opencli symlink stays fresh when npm prefix is custom.
        prefix_proc = exec_fn([npm_bin, "prefix", "-g"], timeout=10)
        if prefix_proc.returncode == 0 and (prefix_proc.stdout or "").strip():
            installed_bin = Path(prefix_proc.stdout.strip()) / "bin" / "opencli"
            local_bin = Path.home() / ".local" / "bin" / "opencli"
            if installed_bin.exists() and installed_bin != local_bin:
                try:
                    local_bin.parent.mkdir(parents=True, exist_ok=True)
                    if local_bin.is_symlink() or local_bin.exists():
                        local_bin.unlink()
                    local_bin.symlink_to(installed_bin)
                except OSError:
                    pass
        binary = find_binary("opencli")
        if binary:
            vp2 = exec_fn([binary, "--version"], timeout=10)
            if vp2.returncode == 0 and (vp2.stdout or "").strip():
                current = vp2.stdout.strip().splitlines()[0]
        updated = True
        message = f"已更新至最新版 {current or latest}。"
    else:
        if not current:
            message = f"尚未安装，最新可用版本 {latest or '未知'}。"
        elif latest and latest != current:
            message = f"发现新版本 {latest}（当前 {current}），建议尽快更新以同步最新平台适配。"
        else:
            message = f"当前已是最新版本（{current}）。"

    return {
        "package": PACKAGE_NAME,
        "current_version": current,
        "latest_version": latest,
        "update_available": bool(latest and latest != current),
        "updated": updated,
        "message": message,
        "checked_at": _now(),
    }


def _extract_rows(payload):
    if isinstance(payload, list):
        return [row for row in payload if isinstance(row, dict)]
    if not isinstance(payload, dict):
        return []
    data = payload.get("data", payload)
    if isinstance(data, list):
        return [row for row in data if isinstance(row, dict)]
    if isinstance(data, dict):
        for key in ("items", "list", "results", "notes", "videos", "tweets", "posts", "records", "data"):
            val = data.get(key)
            if isinstance(val, list):
                return [row for row in val if isinstance(row, dict)]
    return []


def _pick_str(row, *keys):
    for key in keys:
        val = row.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
        if isinstance(val, dict):
            nested = val.get("name") or val.get("nickname") or val.get("text") or val.get("title")
            if isinstance(nested, str) and nested.strip():
                return nested.strip()
    return ""


def _pick_metric(row, *keys):
    for key in keys:
        val = row.get(key)
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            return int(val)
        if isinstance(val, str) and val.strip():
            return val.strip()
    stats = row.get("stats") or row.get("statistics") or row.get("interact_info") or {}
    if isinstance(stats, dict):
        for key in keys:
            val = stats.get(key)
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                return int(val)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return ""


def _normalize_item(platform, row):
    title = _pick_str(row, "title", "desc", "text", "content", "headline", "name", "question")
    summary = _pick_str(row, "summary", "excerpt", "description", "content", "desc")
    if summary == title:
        summary = ""
    author = _pick_str(row, "author", "nickname", "user", "owner", "screen_name", "username")
    url = _pick_str(row, "url", "link", "share_url", "permalink", "href")
    raw_id = str(row.get("id") or row.get("note_id") or row.get("aweme_id") or row.get("bvid") or row.get("tweet_id") or "")
    likes = _pick_metric(row, "likes", "liked_count", "digg_count", "like_count", "voteup_count", "score")
    comments = _pick_metric(row, "comments", "comment_count", "reply_count")
    views = _pick_metric(row, "views", "play_count", "view_count")
    metrics = []
    if likes != "":
        metrics.append(f"赞 {likes}")
    if comments != "":
        metrics.append(f"评 {comments}")
    if views != "":
        metrics.append(f"播 {views}")
    return {
        "platform": platform,
        "platform_name": PLATFORMS[platform]["name"],
        "title": title[:160] or "(无标题内容)",
        "summary": summary[:280],
        "author": author[:60],
        "url": url,
        "raw_id": raw_id,
        "metrics": " · ".join(metrics),
        "published_at": _pick_str(row, "published_at", "created_at", "time", "date"),
    }


def opencli_search(platform, query="", *, limit=12, runner=None):
    """Run a strict read-only search or hot-feed query on one allowed platform."""
    if not isinstance(platform, str) or platform not in PLATFORMS:
        raise ValueError(f"不支持的平台，请选择：{', '.join(PLATFORMS)}。")
    q = (query or "").strip() if isinstance(query, str) else ""
    if len(q) > MAX_QUERY_LEN:
        raise ValueError(f"搜索关键词不能超过 {MAX_QUERY_LEN} 字。")
    try:
        cap = max(1, min(MAX_LIMIT, int(limit)))
    except (TypeError, ValueError):
        cap = 12

    binary = find_binary("opencli")
    if not binary:
        raise RuntimeError("本机尚未安装 OpenCLI，请先在「设置 → OpenCLI」中点击一键安装。")

    cfg = PLATFORMS[platform]
    if q:
        argv = [binary, *cfg["search_cmd"], q, "-f", "json"]
        mode = "search"
    else:
        argv = [binary, *cfg["hot_cmd"], "-f", "json"]
        mode = "hot"

    exec_fn = runner or _run
    proc = exec_fn(argv, timeout=CLI_TIMEOUT)
    payload = _parse_json_output(proc.stdout)
    if proc.returncode != 0 or (isinstance(payload, dict) and payload.get("ok") is False):
        raise RuntimeError(_friendly_error(payload, proc.stderr, proc.stdout))

    rows = _extract_rows(payload)
    items = [_normalize_item(platform, row) for row in rows[:cap]]
    return {
        "platform": platform,
        "platform_name": cfg["name"],
        "mode": mode,
        "query": q,
        "count": len(items),
        "items": items,
        "fetched_at": _now(),
    }


PUBLISH_TIMEOUT = 180


def opencli_publish_douyin(video_path, *, title, caption="", cover_path="", mode="schedule",
                           schedule_at="", visibility="public", runner=None):
    """Upload & schedule-publish (or save draft) a video to Douyin via OpenCLI."""
    vpath = Path(video_path)
    if not vpath.is_file():
        raise ValueError("找不到待发布的视频成片文件。")
    clean_title = (title or "").strip()
    if not clean_title:
        raise ValueError("请填写抖音视频标题。")
    if len(clean_title) > 30:
        clean_title = clean_title[:30]
    if visibility not in ("public", "friends", "private"):
        raise ValueError("可见范围须为 public、friends 或 private。")
    if mode not in ("schedule", "draft"):
        raise ValueError("发布模式须为 schedule（定时直发）或 draft（存草稿）。")

    binary = find_binary("opencli")
    if not binary:
        raise RuntimeError("本机尚未安装 OpenCLI，请先在「设置 → OpenCLI」中安装。")

    cpath = Path(cover_path) if cover_path else None
    if cpath and not cpath.is_file():
        cpath = None

    if mode == "schedule":
        sched = (schedule_at or "").strip()
        if not sched:
            sched = (datetime.now().astimezone() + timedelta(hours=2, minutes=15)).isoformat(timespec="seconds")
        argv = [binary, "douyin", "publish", str(vpath), "--title", clean_title, "--schedule", sched]
    else:
        sched = ""
        argv = [binary, "douyin", "draft", str(vpath), "--title", clean_title]

    if (caption or "").strip():
        argv += ["--caption", caption.strip()[:1000]]
    if cpath:
        argv += ["--cover", str(cpath)]
    argv += ["--visibility", visibility, "--window", "background", "-f", "json"]

    exec_fn = runner or _run
    proc = exec_fn(argv, timeout=PUBLISH_TIMEOUT)
    payload = _parse_json_output(proc.stdout)
    failed = proc.returncode != 0 or (isinstance(payload, dict) and payload.get("ok") is False)
    if failed:
        err_text = _friendly_error(payload, proc.stderr, proc.stdout)
        raw_combo = f"{proc.stdout or ''} {proc.stderr or ''}".lower()
        if "detached while handling command" in raw_combo:
            retry_argv = [*argv, "--site-session", "ephemeral"]
            proc = exec_fn(retry_argv, timeout=PUBLISH_TIMEOUT)
            payload = _parse_json_output(proc.stdout)
            failed = proc.returncode != 0 or (isinstance(payload, dict) and payload.get("ok") is False)
            if failed:
                raise RuntimeError(_friendly_error(payload, proc.stderr, proc.stdout))
        else:
            raise RuntimeError(err_text)

    data = payload.get("data") if isinstance(payload, dict) and isinstance(payload.get("data"), dict) else (payload or {})
    return {
        "platform": "douyin",
        "mode": mode,
        "title": clean_title,
        "schedule_at": sched,
        "cover_used": cpath.name if cpath else "",
        "result": data,
        "message": f"已提交抖音定时自动发布（{sched}），到点自动发出，无需进草稿箱确认。"
        if mode == "schedule" else "已上传并保存至抖音创作者中心草稿箱。",
        "published_at": _now(),
    }


def opencli_publish_xiaohongshu(content, *, title, image_paths=(), topics=(), draft=False, runner=None):
    """Publish (or save draft) an image-text note to Xiaohongshu via OpenCLI."""
    clean_title = (title or "").strip()
    clean_content = (content or "").strip()
    if not clean_title:
        raise ValueError("请填写小红书笔记标题。")
    if len(clean_title) > 20:
        clean_title = clean_title[:20]
    if not clean_content:
        raise ValueError("请填写小红书笔记正文。")

    valid_images = [str(Path(p)) for p in (image_paths or ()) if p and Path(p).is_file()][:9]
    if not valid_images:
        raise ValueError("小红书图文发布至少需要 1 张图片（请先生成封面或小红书轮播卡片）。")

    binary = find_binary("opencli")
    if not binary:
        raise RuntimeError("本机尚未安装 OpenCLI，请先在「设置 → OpenCLI」中安装。")

    clean_topics = [str(t).strip().lstrip("#") for t in (topics or ()) if str(t).strip()][:8]
    base_argv = [
        binary, "xiaohongshu", "publish", clean_content[:1000],
        "--title", clean_title,
        "--images", ",".join(valid_images),
        "--draft", "true" if draft else "false",
        "-f", "json",
    ]
    argv = [*base_argv, "--topics", ",".join(clean_topics)] if clean_topics else base_argv

    exec_fn = runner or _run
    proc = exec_fn(argv, timeout=PUBLISH_TIMEOUT)
    payload = _parse_json_output(proc.stdout)
    topics_fallback = False
    failed = proc.returncode != 0 or (isinstance(payload, dict) and payload.get("ok") is False)
    if failed:
        raw_combo = f"{proc.stdout or ''} {proc.stderr or ''}".lower()
        if clean_topics and ("could not attach topic" in raw_combo or "no real topic entity" in raw_combo):
            # Fallback: keep hashtags inside body text and publish without strict --topics lookup.
            body_with_tags = clean_content
            missing_tags = [f"#{t}" for t in clean_topics if f"#{t}" not in body_with_tags]
            if missing_tags:
                body_with_tags = f"{body_with_tags}\n{' '.join(missing_tags)}"
            retry_argv = [
                binary, "xiaohongshu", "publish", body_with_tags[:1000],
                "--title", clean_title,
                "--images", ",".join(valid_images),
                "--draft", "true" if draft else "false",
                "-f", "json",
            ]
            proc = exec_fn(retry_argv, timeout=PUBLISH_TIMEOUT)
            payload = _parse_json_output(proc.stdout)
            failed = proc.returncode != 0 or (isinstance(payload, dict) and payload.get("ok") is False)
            if failed:
                raise RuntimeError(_friendly_error(payload, proc.stderr, proc.stdout))
            topics_fallback = True
        else:
            raise RuntimeError(_friendly_error(payload, proc.stderr, proc.stdout))

    data = payload.get("data") if isinstance(payload, dict) and isinstance(payload.get("data"), dict) else (payload or {})
    suffix = "（部分小众话题已自动保留为正文 #标签）" if topics_fallback else ""
    return {
        "platform": "xiaohongshu",
        "draft": bool(draft),
        "title": clean_title,
        "image_count": len(valid_images),
        "result": data,
        "message": ("已保存至小红书草稿箱。" if draft else "已直接发布到小红书！") + suffix,
        "published_at": _now(),
    }
