"""
网易云音乐集成：pyncm 搜索 + 获取歌曲信息
支持 MUSIC_U Cookie 登录（VIP 可播放付费歌曲），未配置时退回匿名登录
会话每 2 小时自动刷新，获取音频失败时自动重试一次
"""

import importlib
import logging, threading, time
from typing import Any
import config
import dependency_groups

log = logging.getLogger(__name__)

_init_lock = threading.Lock()
_inited = False
_last_login_time = 0.0
_SESSION_TTL = 2 * 3600  # 会话有效期：2小时

# ``pyncm`` belongs to the optional music dependency group (#102).  These
# names start unbound and are resolved at each call site, so importing this
# module (and therefore ``main``) never imports pyncm.  They stay module-level
# so existing callers/tests can still replace them (``music.GetSearchResult``).
_UNSET = object()
LoginViaAnonymousAccount: Any = _UNSET
LoginViaCookie: Any = _UNSET
GetSearchResult: Any = _UNSET
GetTrackDetail: Any = _UNSET
GetTrackAudio: Any = _UNSET

_PYNC_IMPORTS: dict[str, tuple[str, str]] = {
    "LoginViaAnonymousAccount": ("pyncm.apis.login", "LoginViaAnonymousAccount"),
    "LoginViaCookie": ("pyncm.apis.login", "LoginViaCookie"),
    "GetSearchResult": ("pyncm.apis.cloudsearch", "GetSearchResult"),
    "GetTrackDetail": ("pyncm.apis.track", "GetTrackDetail"),
    "GetTrackAudio": ("pyncm.apis.track", "GetTrackAudio"),
}


def _lazy_symbol(name: str) -> Any:
    """Return one pyncm symbol, importing its module on first use.

    A module global that a caller/test already replaced wins over the import,
    preserving the existing ``music.GetSearchResult = ...`` seam.
    """
    current = globals()[name]
    if current is not _UNSET:
        return current
    module_name, attribute = _PYNC_IMPORTS[name]
    value = getattr(importlib.import_module(module_name), attribute)
    globals()[name] = value
    return value


def is_music_available() -> bool:
    """Whether the NetEase switch is on and the music group is installed (#102).

    Returning ``False`` when ``pyncm`` is missing lets every ``[MUSIC:...]``
    call site skip cleanly instead of logging an import failure per attempt.
    """
    if dependency_groups.missing_modules(
        dependency_groups.GROUPS_BY_ID["music"]
    ):
        return False
    return config.integration_enabled("netease", default=True)


def _ensure_login():
    """确保已登录且会话未过期（优先 MUSIC_U Cookie，否则匿名）"""
    global _inited, _last_login_time
    if not is_music_available():
        _inited = False
        _last_login_time = 0
        raise RuntimeError("网易云音乐集成未开启")
    now = time.time()
    if _inited and (now - _last_login_time < _SESSION_TTL):
        return
    with _init_lock:
        now = time.time()
        if _inited and (now - _last_login_time < _SESSION_TTL):
            return
        try:
            # Call-site import: importing ``music`` is core-safe even when the
            # music dependency group (pyncm) is not installed (#102).
            cookie_login = _lazy_symbol("LoginViaCookie")
            anonymous_login = _lazy_symbol("LoginViaAnonymousAccount")

            music_u = config.get_secret("netease_music_u").strip()
            if music_u:
                cookie_login(MUSIC_U=music_u)
                _inited = True
                _last_login_time = now
                log.info("pyncm MUSIC_U Cookie 登录成功（VIP）")
            else:
                anonymous_login()
                _inited = True
                _last_login_time = now
                log.info("pyncm 匿名登录成功（未配置 MUSIC_U）")
        except Exception as e:
            log.error("pyncm 登录失败: %s", e)
            raise


def _force_relogin():
    """强制重新登录（会话可能已失效）"""
    global _inited, _last_login_time
    with _init_lock:
        _inited = False
        _last_login_time = 0
    _ensure_login()


def reload_login():
    """重新登录（settings 更新 MUSIC_U 后调用）"""
    _force_relogin()


def search_songs(keyword: str, limit: int = 5) -> list[dict]:
    """搜索歌曲，返回精简结果列表"""
    if not is_music_available():
        return []
    _ensure_login()
    resp = _lazy_symbol("GetSearchResult")(keyword, limit=limit)
    songs = resp.get("result", {}).get("songs", [])
    results = []
    for s in songs:
        artists = [a["name"] for a in s.get("ar", [])]
        album_info = s.get("al", {})
        results.append({
            "id": s["id"],
            "name": s["name"],
            "artists": artists,
            "artist": " / ".join(artists),
            "album": album_info.get("name", ""),
            "cover": (album_info.get("picUrl") or "") + "?param=200y200",
            "duration": s.get("dt", 0),  # 毫秒
        })
    return results


def get_song_detail(song_id: int) -> dict | None:
    """获取单曲详情"""
    if not is_music_available():
        return None
    _ensure_login()
    resp = _lazy_symbol("GetTrackDetail")([song_id])
    songs = resp.get("songs", [])
    if not songs:
        return None
    s = songs[0]
    artists = [a["name"] for a in s.get("ar", [])]
    album_info = s.get("al", {})
    return {
        "id": s["id"],
        "name": s["name"],
        "artists": artists,
        "artist": " / ".join(artists),
        "album": album_info.get("name", ""),
        "cover": (album_info.get("picUrl") or "") + "?param=200y200",
        "duration": s.get("dt", 0),
    }


def get_audio_url(song_id: int) -> str | None:
    """尝试获取播放 URL，失败时自动重新登录重试一次"""
    if not is_music_available():
        return None
    _ensure_login()
    resp = _lazy_symbol("GetTrackAudio")([song_id])
    for d in resp.get("data", []):
        url = d.get("url")
        if url:
            return url
    # 可能会话过期，强制重新登录后重试
    log.info("get_audio_url(%s) 返回空，尝试重新登录重试", song_id)
    _force_relogin()
    resp = _lazy_symbol("GetTrackAudio")([song_id])
    for d in resp.get("data", []):
        url = d.get("url")
        if url:
            return url
    return None
