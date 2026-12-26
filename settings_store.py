"""Local settings and the public view used by the console API."""

import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import NamedTemporaryFile
from threading import RLock
import unicodedata
from urllib.parse import urlsplit

from visual_pipeline import STYLES


SETTINGS_PATH = Path(__file__).resolve().parent / "data" / "settings.json"
DEFAULT_KEYWORDS = [
    "职场", "应届生", "毕业", "加班", "AI", "效率", "裁员", "副业", "面试",
    "同事", "领导", "工资", "打工人", "摸鱼", "自动化", "大模型",
]
ENGINES = ("fast", "codex", "openai_compatible")
BGM_SUFFIXES = {".wav", ".mp3", ".m4a", ".ogg", ".flac", ".opus", ".aac", ".aif", ".aiff"}
DEFAULTS = {
    "minimax_api_key": "", "minimax_voice_id": "your_voice_id",
    "writing_engine": "fast", "llm_api_key": "", "llm_base_url": "https://api.openai.com/v1",
    "llm_model": "gpt-4o-mini", "default_style": "复古剪纸",
    "jianying_drafts_dir": str(Path.home() / "Movies/JianyingPro/User Data/Projects/com.lveditor.draft"),
    "trend_keywords": DEFAULT_KEYWORDS, "custom_bgm_list": [],
    "tikhub_api_key": "", "tikhub_base_url": "https://api.tikhub.io", "douyin_cli_path": "",
}
_LOCK = RLock()


def _path(settings_path):
    return Path(settings_path) if settings_path is not None else SETTINGS_PATH


def _read(path):
    try:
        with path.open(encoding="utf-8") as stream:
            document = json.load(stream)
    except FileNotFoundError:
        return {}
    except ValueError:
        raise ValueError("本机设置文件格式无效。") from None
    if not isinstance(document, dict):
        raise ValueError("本机设置文件格式无效。")
    return document


def _minimax_key(path):
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return ""
    for line in lines:
        name, _, value = line.strip().removeprefix("export ").partition("=")
        if name.strip() == "MINIMAX_API_KEY":
            return value.strip().strip("\"'").strip()
    return ""


def load_settings(settings_path=None, *, director_dir=None):
    """Return effective settings for internal consumers, including credentials."""
    path = _path(settings_path)
    stored = _read(path)
    result = {key: stored.get(key, default.copy() if isinstance(default, list) else default)
              for key, default in DEFAULTS.items()}
    if "minimax_api_key" not in stored:
        console_root = SETTINGS_PATH.parents[1]
        env_root = console_root if path.resolve().is_relative_to(console_root) else path.parent.parent.parent
        result["minimax_api_key"] = _minimax_key(env_root / ".env.minimax")
        if not result["minimax_api_key"] and path == SETTINGS_PATH:
            result["minimax_api_key"] = os.environ.get("MINIMAX_API_KEY", "").strip()
    if "tikhub_api_key" not in stored and path == SETTINGS_PATH:
        result["tikhub_api_key"] = os.environ.get("TIKHUB_API_KEY", "").strip()
    if "minimax_voice_id" not in stored:
        result["minimax_voice_id"] = os.environ.get("MINIMAX_VOICE_ID", "").strip() or result["minimax_voice_id"]
    if "trend_keywords" not in stored:
        directory = Path(director_dir) if director_dir is not None else path.parent / "director"
        result["trend_keywords"] = _read(directory / "director_config.json").get(
            "keywords", result["trend_keywords"])
    return result


def _text(value, key):
    if not isinstance(value, str) or any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise ValueError(f"{key} 须为单行文字。")
    return value.strip()


def llm_endpoint(base_url):
    try:
        url = urlsplit(base_url)
        if (url.scheme in ("http", "https") and url.hostname and not url.username and
                not url.password and not url.query and not url.fragment and not any(
                    char.isspace() or ord(char) < 32 for char in base_url)):
            _ = url.port  # Reject malformed ports before making a request.
            path = base_url.rstrip("/")
            return path if path.endswith("/chat/completions") else path + "/chat/completions"
    except ValueError:
        pass
    raise ValueError("llm_base_url 须为有效的 HTTP(S) 地址。")


def normalize_keywords(words):
    if not isinstance(words, (list, tuple)):
        raise ValueError("关注词须为字符串列表。")
    result, seen = [], set()
    for word in words:
        word = _text(word, "关注词")
        key = unicodedata.normalize("NFKC", word).casefold()
        if key and key not in seen:
            result.append(word)
            seen.add(key)
    return result


def _custom_paths(value):
    if not isinstance(value, list):
        raise ValueError("custom_bgm_list 须为本地音频路径列表。")
    paths = []
    for item in value:
        path = Path(_text(item, "配乐路径")).expanduser()
        if not path.is_absolute() or path.suffix.lower() not in BGM_SUFFIXES or not path.is_file():
            raise ValueError("自定义配乐须为有效的本地音频文件绝对路径。")
        paths.append(str(path.resolve()))
    return list(dict.fromkeys(paths))


def update_settings(updates, settings_path=None):
    """Atomically apply a patch. An explicit clear also disables legacy key fallback."""
    path = _path(settings_path)
    keys = {
        "minimax_api_key": "clear_minimax_key",
        "llm_api_key": "clear_llm_key",
        "tikhub_api_key": "clear_tikhub_key",
    }
    unknown = updates.keys() - DEFAULTS.keys() - set(keys.values())
    if unknown:
        raise ValueError("存在未知设置项。")
    with _LOCK:
        stored = _read(path)
        changes = {}
        for key, flag in keys.items():
            clear = updates.get(flag, False)
            if type(clear) is not bool:
                raise ValueError(f"{flag} 须为布尔值。")
            value = _text(updates[key], key) if key in updates else ""
            if clear or (value and "***" not in value):
                changes[key] = "" if clear else value
        for key in updates.keys() - keys.keys() - set(keys.values()):
            value = updates[key]
            if key == "trend_keywords":
                changes[key] = normalize_keywords(value)
            elif key == "custom_bgm_list":
                changes[key] = _custom_paths(value)
            else:
                value = _text(value, key)
                if key == "writing_engine" and value not in ENGINES:
                    raise ValueError("请选择有效的写作引擎。")
                if key == "default_style" and value not in STYLES:
                    raise ValueError("请选择列表中的画风。")
                if key == "llm_base_url" and value:
                    llm_endpoint(value)
                if key == "tikhub_base_url" and value:
                    llm_endpoint(value)
                changes[key] = value
        if changes:
            path.parent.mkdir(parents=True, exist_ok=True)
            with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
                temporary = Path(stream.name)
                try:
                    json.dump({**stored, **changes}, stream, ensure_ascii=False, indent=2)
                    stream.write("\n")
                    stream.close()
                    os.chmod(temporary, 0o600)
                    temporary.replace(path)
                finally:
                    temporary.unlink(missing_ok=True)
        return load_settings(path)


def jianying_path(config):
    value = config["jianying_drafts_dir"]
    return Path(value).expanduser() if value else None


def public_settings(settings_path=None):
    config = load_settings(settings_path)
    for prefix in ("minimax", "llm", "tikhub"):
        key = config.pop(f"{prefix}_api_key")
        config[f"has_{prefix}_key"] = bool(key)
        config[f"{prefix}_key_masked"] = (
            ("sk-" if key.startswith("sk-") else "") + "***" + (key[-4:] if len(key) >= 8 else "")
            if key else "")
    path = jianying_path(config)
    try:
        config["jianying_dir_exists"] = bool(path and path.is_dir())
    except OSError:
        config["jianying_dir_exists"] = False
    return config


def test_connection(target, settings_path=None, *, check_live=False, llm_probe=None,
                    codex_runner=None, tikhub_probe=None, douyin_cli_runner=None):
    config = load_settings(settings_path)
    if target == "jianying":
        path = jianying_path(config)
        ok = bool(path and path.is_dir() and os.access(path, os.W_OK | os.X_OK))
        message = "剪映草稿目录可写。" if ok else "剪映草稿目录不存在或不可写。"
    elif target == "codex":
        command = shutil.which("codex")
        ok = False
        if command:
            try:
                (codex_runner or subprocess.run)([command, "--version"], capture_output=True,
                                                timeout=5, check=True)
                ok = True
            except (OSError, subprocess.SubprocessError):
                pass
        message = "Codex CLI 可用。" if ok else "本机 Codex CLI 不可用。"
    elif target == "minimax":
        ok = bool(config["minimax_api_key"] and config["minimax_voice_id"])
        message = "MiniMax 配置完整。" if ok else "请填写 MiniMax 密钥和音色 ID。"
    elif target == "llm":
        ok = bool(config["llm_api_key"] and config["llm_base_url"] and config["llm_model"])
        message = "LLM 配置完整。" if ok else "请填写 LLM 地址、密钥和模型。"
        if ok and check_live:
            ok = bool(llm_probe and llm_probe(config))
            message = "LLM 连通。" if ok else "LLM 请求失败，请检查地址、密钥或模型。"
    elif target == "tikhub":
        ok = bool(config["tikhub_api_key"] and config["tikhub_base_url"])
        message = "TikHub 配置完整。" if ok else "请填写 TikHub API Key。"
        if ok and check_live:
            ok = bool(tikhub_probe and tikhub_probe(config))
            message = "TikHub 连通正常。" if ok else "TikHub 请求失败，请检查 API Key、网络或余额。"
    elif target == "douyin_cli":
        import douyin_connectors
        status = douyin_connectors.get_douyin_cli_status(settings_path=settings_path, runner=douyin_cli_runner)
        ok = bool(status["installed"])
        message = status["message"]
    else:
        raise ValueError("请选择 jianying、codex、minimax、llm、tikhub 或 douyin_cli。")
    checked = "live" if (
        (target == "llm" and check_live and config["llm_api_key"] and config["llm_base_url"] and config["llm_model"])
        or (target == "tikhub" and check_live and config["tikhub_api_key"] and config["tikhub_base_url"])
    ) else "local"
    return {"target": target, "ok": ok, "message": message, "checked": checked}
