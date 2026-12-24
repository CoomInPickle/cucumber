"""
Shared process pool for yt-dlp extraction.

extract_info() is CPU-heavy (big JSON parsing, format selection, regex).
Running it via asyncio.to_thread() puts it on a normal thread, which still
fights the GIL with the thread inside discord.py that sends audio frames on
a strict 20ms clock. That's what causes the stutter when a new track loads.
Running it in a separate process instead gives it real parallelism since
processes don't share a GIL.

Each worker process builds its own YoutubeDL instance once, in the pool
initializer, and reuses it for every task that lands on that worker.

Workers only send back the fields the bot uses. A full info dict carries every
format of a video, which is slow to pickle and unpickle on the event loop.
"""

import asyncio
import multiprocessing
import os
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from importlib.metadata import version

import aiohttp
import yt_dlp
from yt_dlp.cookies import YoutubeDLCookieJar
from data.variables import Timestamp


class _ErrorLog:
    """Keeps yt-dlp's last error, so the bot can say why a lookup failed
    ('ignoreerrors' makes yt-dlp return None without a reason)."""
    last = ''

    def debug(self, msg):
        pass

    info = warning = debug

    def error(self, msg):
        self.last = msg


_errors = _ErrorLog()

YTDL_OPTIONS = {
    'logger': _errors,
    'format': 'bestaudio[abr<=96]/bestaudio/best',
    'outtmpl': '%(extractor)s-%(id)s-%(title)s.%(ext)s',
    'restrictfilenames': True,
    'noplaylist': False,
    'ignoreerrors': True,
    'logtostderr': False,
    'quiet': True,
    'no_warnings': True,
    'default_search': 'ytsearch',
    'source_address': '0.0.0.0',
    'cookiefile': 'config/cookies.txt',
    'skip_download': True,
    'socket_timeout': 10,
    'retries': 3,
    'concurrent_fragment_downloads': 4,
    'extractor_args': {
        'youtubepot-bgutilhttp': {'base_url': ['http://bgutil-provider:4416']},
    },
}

YTDL_FLAT_OPTIONS = {
    **YTDL_OPTIONS,
    'extract_flat': 'in_playlist',
}

GENERIC_OPTIONS = {
    **YTDL_OPTIONS,
    'format': 'best',
}

# YouTube's bot check comes and goes, and depends on which of its apps yt-dlp
# poses as. When the defaults are refused, these often still get an answer.
RETRY_OPTIONS = {
    **YTDL_OPTIONS,
    'extractor_args': {
        **YTDL_OPTIONS['extractor_args'],
        'youtube': {'player_client': ['visionos', 'web_embedded']},
    },
}

# Built once per worker process by _worker_init, then reused for every task
# that lands on that worker.
_ytdl = None
_ytdl_retry = None
_ytdl_flat = None
_ytdl_generic = None


def _worker_init():
    global _ytdl, _ytdl_retry, _ytdl_flat, _ytdl_generic
    _ytdl = yt_dlp.YoutubeDL(YTDL_OPTIONS)
    _ytdl_retry = yt_dlp.YoutubeDL(RETRY_OPTIONS)
    _ytdl_flat = yt_dlp.YoutubeDL(YTDL_FLAT_OPTIONS)
    _ytdl_generic = yt_dlp.YoutubeDL(GENERIC_OPTIONS)


def _worker_ping():
    pass


_TRACK_FIELDS = ('id', 'title', 'url', 'webpage_url', 'thumbnail', 'thumbnails', 'duration', 'http_headers')


def _slim(info: dict) -> dict:
    return {k: info[k] for k in _TRACK_FIELDS if info.get(k) is not None}


def _reason() -> str:
    """The last error in words that make sense in Discord."""
    if "not a bot" in _errors.last:
        return ("YouTube is asking this bot to prove it isn't one. "
                "Try again, or add fresh cookies (see Cookies in the README).")
    if "confirm your age" in _errors.last:
        return ("That video is age-restricted. The bot needs cookies from an account "
                "that is over 18 (see Cookies in the README).")
    return _errors.last.removeprefix('ERROR: ').split(' See  http')[0][:300]


def _worker_extract_single(query: str):
    """Returns (track, error)."""
    _errors.last = ''
    try:
        info = _ytdl.extract_info(query, download=False)
        if not info and "not a bot" in _errors.last:
            info = _ytdl_retry.extract_info(query, download=False)
        if info and 'entries' in info:
            info = next((e for e in info['entries'] if e), None)
        return (_slim(info), '') if info else (None, _reason())
    except Exception as e:
        return None, str(e)


def _worker_extract_flat(url: str, limit: int | None):
    """Returns (is_playlist, tracks, error). Playlist entries are metadata only; a link
    to a single video comes back fully extracted and ready to play."""
    _errors.last = ''
    try:
        _ytdl_flat.params['playlistend'] = limit
        info = _ytdl_flat.extract_info(url, download=False)
        if not info and "not a bot" in _errors.last:
            info = _ytdl_retry.extract_info(url, download=False)   # a single video
        if info is None:
            return False, [], _reason()
        if 'entries' in info:
            tracks = [_slim(e) for e in info['entries'] if e]
            return True, tracks, '' if tracks else _reason()
        return False, [_slim(info)], ''
    except Exception as e:
        return False, [], str(e)


def _worker_extract_generic(query: str):
    try:
        info = _ytdl_generic.extract_info(query, download=False)
        # Keep all entries: an Instagram carousel has one per photo/video.
        if info:
            return _ytdl_generic.sanitize_info(info)
        print(f"{Timestamp()} [yt-dlp] {query}: {_errors.last}")
        return None
    except Exception as e:
        print(f"{Timestamp()} [yt-dlp] generic extract error: {e}")
        return None


_pool: ProcessPoolExecutor | None = None


def _mp_context():
    # Never plain fork: the bot already runs voice and network threads, and
    # forking a threaded process can deadlock the child. forkserver also lets
    # workers share an already imported yt_dlp, so they start quickly.
    if 'forkserver' in multiprocessing.get_all_start_methods():
        ctx = multiprocessing.get_context('forkserver')
        ctx.set_forkserver_preload([__name__])
        return ctx
    return multiprocessing.get_context('spawn')


def get_pool() -> ProcessPoolExecutor:
    global _pool
    if _pool is None:
        workers = int(os.getenv("YTDLP_WORKERS", "3"))
        _pool = ProcessPoolExecutor(max_workers=workers, mp_context=_mp_context(), initializer=_worker_init)
        print(f"{Timestamp()} [yt-dlp] Process pool started ({workers} workers)")
    return _pool


async def _run(func, *args):
    global _pool
    loop = asyncio.get_running_loop()
    for attempt in range(2):
        pool = get_pool()
        try:
            return await loop.run_in_executor(pool, func, *args)
        except BrokenProcessPool:
            # A worker was killed (usually out of memory). A broken pool never
            # recovers, so replace it, unless another call already did.
            if _pool is pool:
                _pool = None
                pool.shutdown(wait=False)
            if attempt:
                raise


async def warm_up():
    """Start the workers now, so the first /play doesn't wait for them."""
    await _run(_worker_ping)
    print(f"{Timestamp()} [yt-dlp] {await asyncio.to_thread(_cookie_status)}")
    print(f"{Timestamp()} [yt-dlp] {await _provider_status()}")


def _cookie_status() -> str:
    path = YTDL_OPTIONS['cookiefile']
    if not os.path.exists(path):
        return f"No {path}, so age-restricted videos won't play and YouTube's bot check is more likely."
    try:
        jar = YoutubeDLCookieJar(path)
        jar.load()   # leaves out expired cookies
    except Exception as e:
        return f"Couldn't read {path}: {e}"
    names = {c.name for c in jar if c.domain.endswith('youtube.com')}
    # The same test yt-dlp uses to decide whether it's logged in
    if 'LOGIN_INFO' in names and names & {'SAPISID', '__Secure-1PAPISID', '__Secure-3PAPISID'}:
        return "YouTube login cookies loaded."
    return f"{path} has no valid YouTube login in it. Export it again while logged in to youtube.com."


async def _provider_status() -> str:
    url = YTDL_OPTIONS['extractor_args']['youtubepot-bgutilhttp']['base_url'][0]
    wanted = version('bgutil-ytdlp-pot-provider')
    for attempt in range(5):   # its container may still be starting
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=5)) as session:
                async with session.get(f"{url}/ping") as resp:
                    found = (await resp.json()).get('version')
            break
        except Exception:
            if attempt < 4:
                await asyncio.sleep(3)
    else:
        return f"Can't reach the PO token provider at {url}. Is the bgutil-provider container running?"
    if found != wanted:
        return f"The bgutil-provider container is version {found}, but it should be {wanted}. Update it in docker-compose.yml."
    return f"PO token provider {found} is running."


def _raise_if_failed(query: str, error: str):
    if error:
        print(f"{Timestamp()} [yt-dlp] {query}: {error}")
        raise ValueError(error)


async def extract_single(query: str) -> dict | None:
    """None means nothing was found. Raises ValueError with the reason if yt-dlp failed."""
    track, error = await _run(_worker_extract_single, query)
    _raise_if_failed(query, error)
    return track


async def extract_flat(url: str, limit: int | None = None) -> tuple[bool, list[dict]]:
    """(is_playlist, tracks). Raises ValueError with the reason if yt-dlp failed."""
    is_playlist, tracks, error = await _run(_worker_extract_flat, url, limit)
    _raise_if_failed(url, error)
    return is_playlist, tracks


async def extract_generic(query: str) -> dict | None:
    return await _run(_worker_extract_generic, query)
