import discord
from discord import app_commands
from discord.ext import commands
import asyncio
import audioop
import random
import time
import json
import os
import re
import shlex
import difflib
from data.permissions import require
from data.variables import Timestamp
from data.ytdlp_pool import extract_single as _extract_single, extract_flat as _extract_flat, warm_up as _warm_up_ytdlp
from data.spotify import (
    expand_url as _expand_spotify_url,
    is_spotify_url as _is_spotify_url,
    resolve as _resolve_spotify,
    is_enabled_for_guild as _spotify_enabled_for_guild,
)
from data.deezer import (
    expand_url as _expand_deezer_url,
    is_deezer_url as _is_deezer_url,
    resolve as _resolve_deezer,
)
FFMPEG_OPTIONS = {
    'options': '-vn',
    'before_options': (
        '-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5 '
        '-reconnect_on_network_error 1 -reconnect_on_http_error 403,429'
    )
}

EMOJI_PAUSE = "<:play_pause:1496237032538898574>"
EMOJI_PLAY  = "<:play:1496534605245841549>"
EMOJI_PREV  = "<:previous:1496237002230726666>"
EMOJI_NEXT  = "<:next:1496237059940028437>"
EMOJI_STOP  = "<:stop:1496536014620201235>"

FRAME_SIZE    = 3840  # discord.py PCM frame size (20ms @ 48kHz stereo 16-bit)
GUILDS_DIR    = "data/guilds"
PREFETCH      = 2     # how many upcoming songs to keep ready to play
URL_LIFETIME  = 3 * 3600  # assumed lifetime of a stream URL that doesn't state its own

_DEFAULT_SETTINGS = {
    "defaults": {
        "crossfade":  False,
        "radio":      False,
        "loop":       False,
        "loop_queue": False,
    },
    "crossfade_duration": 6.0,
}


def _music_settings_path(guild_id) -> str:
    return os.path.join(GUILDS_DIR, str(guild_id), "music_settings.json")


def _load_settings(guild_id) -> dict:
    """Per-guild music defaults (crossfade/radio/loop/loop_queue + fade duration),
    configured from the dashboard's Music Settings page. Re-read on every
    GuildPlayer creation so a fresh /play after editing them picks up the change.
    Falls back to _DEFAULT_SETTINGS for any guild that hasn't customized these yet."""
    path = _music_settings_path(guild_id)
    if os.path.exists(path):
        try:
            with open(path) as f:
                data = json.load(f)
            # Fill in any missing keys from defaults so old config files still work
            merged = dict(_DEFAULT_SETTINGS)
            merged["defaults"] = {**_DEFAULT_SETTINGS["defaults"], **data.get("defaults", {})}
            merged["crossfade_duration"] = data.get("crossfade_duration", _DEFAULT_SETTINGS["crossfade_duration"])
            return merged
        except Exception as e:
            print(f"{Timestamp()} [Config] Failed to load music_settings.json for {guild_id}: {e}, using defaults")
    return dict(_DEFAULT_SETTINGS)


class MixedSource(discord.AudioSource):
    """
    Holds two audio sources and linearly crossfades from src_a to src_b
    over FADE_DURATION seconds. Once the fade is complete it acts as src_b alone.

    discord.py reads 20ms frames (3840 bytes of signed 16-bit stereo PCM).
    We mix by scaling each frame's samples and summing them with audioop.add.
    """

    def __init__(self, src_a: discord.PCMVolumeTransformer,
                 src_b: discord.PCMVolumeTransformer,
                 fade_duration: float = 6.0):
        self.src_a   = src_a
        self.src_b   = src_b
        # How many frames make up the full fade window
        self._total  = int(fade_duration * 50)   # 50 frames per second
        self._frame  = 0
        self._done   = False   # True when src_a is fully faded out

    def read(self) -> bytes:
        if self._done:
            return self.src_b.read()

        self._frame += 1
        progress = min(self._frame / self._total, 1.0)

        # Scale factors: a fades from 1→0, b fades from 0→1
        vol_a = 1.0 - progress
        vol_b = progress

        frame_a = self.src_a.read()
        frame_b = self.src_b.read()

        if not frame_a and not frame_b:
            return b""

        # Pad whichever ran short
        size = max(len(frame_a), len(frame_b)) or FRAME_SIZE
        frame_a = frame_a.ljust(size, b'\x00')
        frame_b = frame_b.ljust(size, b'\x00')

        # Apply per-source volume scaling then mix
        scaled_a = audioop.mul(frame_a, 2, vol_a)
        scaled_b = audioop.mul(frame_b, 2, vol_b)
        mixed    = audioop.add(scaled_a, scaled_b, 2)

        if progress >= 1.0:
            self._done = True
            self.src_a.cleanup()
            self.src_a = self.src_b   # let go of the finished song

        return mixed

    def is_opus(self) -> bool:
        return False

    def cleanup(self):
        try:
            self.src_a.cleanup()
        except Exception:
            pass
        try:
            self.src_b.cleanup()
        except Exception:
            pass


_TITLE_NOISE = re.compile(
    r'\s*[\(\[（【][^\)\]）】]*?'
    r'(?:official|lyrics?|audio|video|hd|hq|4k|remaster|explicit|clean|live|acoustic|radio\s*edit|visuali[sz]er|\d{4})'
    r'[^\)\]）】]*?'
    r'[\)\]）】]',
    re.IGNORECASE
)

def _clean_title(raw: str) -> str:
    title = _TITLE_NOISE.sub('', raw)
    title = re.sub(r'\s*-\s*Topic\s*$', '', title, flags=re.IGNORECASE)
    return title.strip(' -\u2013\u2014')


def _same_song(a_title: str, b_title: str, a_dur: int, b_dur: int) -> bool:
    """
    Rough check that two yt-dlp search results are actually the same track.
    Used to decide whether it's safe to mix the audio from one search result
    with the title/thumbnail from another — if they don't match, doing that
    gives you the wrong song with the "right" thumbnail.
    """
    if a_dur and b_dur and abs(a_dur - b_dur) > 12:
        return False
    ratio = difflib.SequenceMatcher(
        None, _clean_title(a_title).lower(), _clean_title(b_title).lower()
    ).ratio()
    return ratio >= 0.55


_EXPIRE_RE = re.compile(r'[?&/]expire[=/](\d+)')


class Song:
    """
    One track. It starts out either resolved (built from full yt-dlp data) or
    as a placeholder that only knows a link or a search text. ensure() turns a
    placeholder into something playable, and refreshes a stream URL that has
    expired since, so call it before playing any song.
    """
    __slots__ = ('title', 'url', 'webpage_url', 'thumbnail', 'duration', 'requester',
                 'http_headers', 'query', '_expires', '_task')

    def __init__(self, data: dict, requester=None):
        self.requester    = requester
        self.query        = ''
        self.title        = _clean_title(data.get('title') or 'Unknown')
        self.webpage_url  = data.get('webpage_url') or data.get('url') or ''
        self.thumbnail    = data.get('thumbnail') or ''
        self.duration     = data.get('duration') or 0
        self._task        = None
        self._set_stream(data)

    def _set_stream(self, data: dict):
        self.url = data.get('url') or ''
        # yt-dlp's media URLs can require the same HTTP headers used during extraction.
        # Keep these with the resolved stream so ffmpeg makes an equivalent request.
        self.http_headers = dict(data.get('http_headers') or {})
        match = _EXPIRE_RE.search(self.url)
        self._expires = int(match.group(1)) if match else time.time() + URL_LIFETIME

    @classmethod
    def placeholder(cls, requester, *, query: str = '', entry: dict | None = None) -> 'Song':
        """A song to look up later, from a search text or a flat playlist entry."""
        entry = entry or {}
        link  = entry.get('url') or entry.get('webpage_url') or ''
        song  = cls({
            'title':       entry.get('title') or query,
            'webpage_url': link,
            'thumbnail':   entry.get('thumbnail') or (_best_thumbnail(entry) if entry else ''),
            'duration':    entry.get('duration'),
        }, requester)
        song.url   = ''
        song.query = query
        return song

    @property
    def ready(self) -> bool:
        """True if there is a stream URL that won't expire partway through the song.
        The margin is capped, or a very long mix would count as expired from the start."""
        return bool(self.url) and time.time() + min(self.duration, 3600) + 60 < self._expires

    async def ensure(self):
        """Make the song playable. Raises ValueError if it can't be found.
        Callers that overlap share one lookup."""
        if self.ready:
            return
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._load())
        await asyncio.shield(self._task)

    async def _load(self):
        if self.webpage_url:
            data = await _extract_single(self.webpage_url)
            if not data or not data.get('url'):
                raise ValueError(f"Could not resolve: {self.title}")
            self._set_stream(data)
            self.thumbnail = self.thumbnail or data.get('thumbnail') or ''
            self.duration  = data.get('duration') or self.duration
            if self.title == 'Unknown':
                self.title = _clean_title(data.get('title') or 'Unknown')
            return

        found = await Song.resolve(self.query, self.requester)
        for field in ('title', 'url', 'webpage_url', 'thumbnail', 'duration', 'http_headers', '_expires'):
            setattr(self, field, getattr(found, field))

    def duration_str(self) -> str:
        m, s = divmod(int(self.duration), 60)
        h, m = divmod(m, 60)
        return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"

    @classmethod
    async def resolve(cls, query: str, requester=None) -> 'Song':
        is_url = query.startswith('http://') or query.startswith('https://')

        if is_url:
            # Direct URL — just resolve normally, no metadata enrichment needed
            data = await _extract_single(query)
            if data is None:
                raise ValueError(f"Could not resolve: {query}")
            return cls(data, requester)

        # For text searches, play the lyrics video (clean audio, no intros) but show the
        # title and thumbnail of the official video. Both are cheap searches; only the
        # video that gets played is fully extracted.
        results = await asyncio.gather(
            _extract_flat(f"ytsearch3:{query} lyrics"),
            _extract_flat(f"ytsearch1:{query} official"),
            return_exceptions=True
        )
        lyrics, official = ([] if isinstance(r, Exception) else r[1] for r in results)
        if not lyrics and not official:
            error = next((r for r in results if isinstance(r, Exception)), None)
            raise error or ValueError(f"Could not resolve: {query}")

        def same(a: dict, b: dict) -> bool:
            return _same_song(a.get('title', ''), b.get('title', ''), a.get('duration') or 0, b.get('duration') or 0)

        # YouTube may refuse a video (bot check, age limit, region), so have other
        # uploads of the same song at hand.
        first, *others = [*lyrics[:1], *official, *lyrics[1:]]
        candidates = {t['url']: t for t in (first, *(t for t in others if t in official or same(t, first)))}

        error = None
        for track in list(candidates.values())[:3]:
            try:
                base = await _extract_single(track['url'])
            except Exception as e:
                error = error or e   # the best match's reason is the one worth reporting
                continue
            if base:
                break
        else:
            raise error or ValueError(f"Could not resolve: {query}")

        # Overlay title and thumbnail from the official result — but ONLY if it's
        # actually the same song as what we're about to play. The lyrics search and
        # official search are two independent YouTube searches; if their top hits
        # aren't the same track, mixing them gives you the wrong audio with a
        # mismatched (but "correct-looking") title/thumbnail.
        if official and same(base, official[0]):
            base['title']     = official[0].get('title', base.get('title', 'Unknown'))
            base['thumbnail'] = _best_thumbnail(official[0]) or base.get('thumbnail', '')
        # else: keep base's own title/thumbnail — self-consistent with the audio
        # that's actually going to play.

        return cls(base, requester)


def _best_thumbnail(data: dict) -> str:
    """Pick the highest-resolution thumbnail from a yt-dlp info dict."""
    thumbs = data.get('thumbnails') or []

    if thumbs:
        # Sort by resolution (width * height), falling back to 0 if missing
        def res(t):
            return (t.get('width') or 0) * (t.get('height') or 0)

        with_url = [t for t in thumbs if t.get('url')]
        if with_url:
            best = max(with_url, key=res)
            url = best['url']
            # YouTube often has a maxresdefault that isn't in the thumbnails list —
            # swap it in if the URL looks like a YouTube video thumbnail
            yt_vid = re.search(r'/vi(?:_webp)?/([A-Za-z0-9_-]{11})/', url)
            if yt_vid:
                maxres = f"https://i.ytimg.com/vi/{yt_vid.group(1)}/maxresdefault.jpg"
                return maxres
            return url

    return data.get('thumbnail', '')


class GuildPlayer:
    def __init__(self, guild_id: int):
        self.guild_id     = guild_id
        self.connect_lock = asyncio.Lock()

        self.queue:         list[Song]                 = []
        self.history:       list[Song]                 = []
        self.current:       Song | None                = None
        self.text_channel:  discord.TextChannel | None = None
        self.embed_msg:     discord.Message | None     = None
        self.radio_preview: list[Song] = []
        self.start_time:    float = 0.0
        self.paused_at:     float = 0.0
        self.starting:      bool  = False   # looking up the next song; nothing is audible yet
        self._fade_task:    asyncio.Task | None = None
        self.queue_msg:     discord.Message | None = None
        self._last_skip:    float = 0.0
        self._apply_defaults()

    def _apply_defaults(self):
        # Re-read each time, so a change on the dashboard counts from the next session.
        cfg = _load_settings(self.guild_id)
        d   = cfg.get("defaults", {})
        self.loop:          bool  = bool(d.get("loop",       False))
        self.loop_queue:    bool  = bool(d.get("loop_queue", False))
        self.radio:         bool  = bool(d.get("radio",      False))
        self.fade:          bool  = bool(d.get("crossfade",  False))
        self.fade_duration: float = float(cfg.get("crossfade_duration", 6.0))

    @property
    def elapsed(self) -> float:
        if not self.start_time:
            return 0.0
        return (self.paused_at or time.time()) - self.start_time

    def pause_clock(self):
        self.paused_at = self.paused_at or time.time()

    def resume_clock(self):
        if self.paused_at:
            self.start_time += time.time() - self.paused_at
            self.paused_at = 0.0

    def cancel_fade(self):
        if self._fade_task and self._fade_task is not asyncio.current_task():
            self._fade_task.cancel()
        self._fade_task = None

    def clear(self):
        self.queue.clear()
        self.history.clear()
        self.radio_preview.clear()
        self.current     = None
        self.start_time  = 0.0
        self.paused_at   = 0.0
        self.cancel_fade()
        self.queue_msg  = None
        self._last_skip = 0.0
        self._apply_defaults()


class MusicView(discord.ui.View):
    def __init__(self, cog: 'Music', guild_id: int, paused: bool = False):
        super().__init__(timeout=None)
        self.cog      = cog
        self.guild_id = guild_id
        self.pause_resume_button.emoji = discord.PartialEmoji.from_str(
            EMOJI_PLAY if paused else EMOJI_PAUSE
        )

    @discord.ui.button(emoji=discord.PartialEmoji.from_str(EMOJI_PREV), style=discord.ButtonStyle.primary)
    async def back_button(self, interaction: discord.Interaction, _: discord.ui.Button):
        await self.cog.go_back(interaction)

    @discord.ui.button(emoji=discord.PartialEmoji.from_str(EMOJI_PAUSE), style=discord.ButtonStyle.primary)
    async def pause_resume_button(self, interaction: discord.Interaction, btn: discord.ui.Button):
        await self.cog.toggle_pause_resume(interaction, btn)

    @discord.ui.button(emoji=discord.PartialEmoji.from_str(EMOJI_NEXT), style=discord.ButtonStyle.primary)
    async def skip_button(self, interaction: discord.Interaction, _: discord.ui.Button):
        await self.cog.do_skip(interaction)

    @discord.ui.button(emoji=discord.PartialEmoji.from_str(EMOJI_STOP), style=discord.ButtonStyle.danger)
    async def stop_button(self, interaction: discord.Interaction, _: discord.ui.Button):
        await self.cog.do_stop(interaction)


class Music(commands.Cog):
    def __init__(self, client: commands.Bot):
        self.client   = client
        self._players: dict[int, GuildPlayer] = {}
        self._tasks: set[asyncio.Task] = set()

    async def cog_load(self):
        self._spawn(_warm_up_ytdlp())

    def _spawn(self, coro) -> asyncio.Task:
        """Run something in the background. asyncio only keeps a weak reference
        to tasks, so hold on to it until it's done."""
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    def get_player(self, guild_id: int) -> GuildPlayer:
        if guild_id not in self._players:
            self._players[guild_id] = GuildPlayer(guild_id)
        return self._players[guild_id]

    def _build_embed(self, song: Song, gp: GuildPlayer, vc: discord.VoiceClient) -> discord.Embed:
        title = "Now Playing"
        if gp.radio:
            title += "  •  Radio"

        embed = discord.Embed(
            title=title,
            description=f"**[{song.title}]({song.webpage_url})**\n`{song.duration_str()}`",
            color=discord.Color.from_rgb(51, 201, 0)
        )
        if song.thumbnail:
            embed.set_thumbnail(url=song.thumbnail)
        if song.requester:
            embed.set_footer(
                text=f"Requested by {song.requester.display_name}",
                icon_url=song.requester.display_avatar.url
            )
        upcoming = gp.queue[:3]
        if upcoming:
            embed.add_field(
                name=f"{EMOJI_NEXT} Up next",
                value="\n".join(f"`{i+1}.` {s.title}" for i, s in enumerate(upcoming)),
                inline=False
            )
        return embed

    async def _send_now_playing(self, guild_id: int, song: Song, vc: discord.VoiceClient):
        gp = self.get_player(guild_id)
        await self._delete_embed(gp)
        if gp.text_channel:
            try:
                gp.embed_msg = await gp.text_channel.send(
                    embed=self._build_embed(song, gp, vc),
                    view=MusicView(self, guild_id, paused=False)
                )
            except discord.HTTPException as e:
                print(f"{Timestamp()} [Music] Couldn't post the player: {e}")

    async def _delete_embed(self, gp: GuildPlayer):
        if gp.embed_msg:
            try:
                await gp.embed_msg.delete()
            except discord.HTTPException:
                pass
            gp.embed_msg = None

    def _make_raw_source(self, song: Song, eq_filter: str = "", seek: float = 0) -> discord.PCMVolumeTransformer:
        options = f"-vn -af {eq_filter}" if eq_filter else "-vn"

        # YouTube media URLs are signed and can reject a request if ffmpeg does not
        # reproduce the headers yt-dlp used to obtain the URL. This is especially
        # common when the URL is handed from yt-dlp to a separate ffmpeg process.
        # Keep the important extraction headers on the Song and pass them through.
        before = FFMPEG_OPTIONS['before_options']
        headers = dict(song.http_headers or {})
        for key in ('Host', 'Content-Length', 'Accept-Encoding', 'Connection'):
            headers.pop(key, None)

        if headers:
            header_blob = ''.join(f"{k}: {v}\r\n" for k, v in headers.items())
            before += f" -headers {shlex.quote(header_blob)}"
        if seek:
            before = f"-ss {seek:.2f} {before}"

        return discord.PCMVolumeTransformer(
            discord.FFmpegPCMAudio(
                song.url,
                before_options=before,
                options=options
            ),
            volume=0.5
        )

    async def _play_song(self, vc: discord.VoiceClient, song: Song, guild_id: int,
                          crossfade_from: discord.PCMVolumeTransformer | None = None):
        gp = self.get_player(guild_id)

        failed = False
        gp.starting = True
        try:
            await song.ensure()
        except Exception as e:
            print(f"{Timestamp()} [Music] Couldn't load '{song.title}', skipping it: {e}")
            failed = True
        finally:
            gp.starting = False
        if failed:
            gp.current = None
            return await self._advance(vc, guild_id)

        if not vc.is_connected():
            return   # stopped while the song was loading

        gp.cancel_fade()
        gp.current    = song
        gp.start_time = time.time()
        gp.paused_at  = 0.0

        eq_cog    = self.client.get_cog("Equalizer")
        eq_filter = eq_cog.eq_settings.get(guild_id, "") if eq_cog else ""

        source = self._make_raw_source(song, eq_filter)

        def after_play(err):
            if err:
                print(f"{Timestamp()} [Music] Playback error: {err}")
            # This runs in the audio thread. create_task() from here wouldn't wake
            # the event loop, which delays the next song until something else does.
            asyncio.run_coroutine_threadsafe(self._advance(vc, guild_id), self.client.loop)

        if crossfade_from is not None and vc.is_playing():
            # Wrap both sources in the mixer and swap it in, without stopping playback
            vc.source = MixedSource(crossfade_from, source, gp.fade_duration)
        else:
            vc.play(source, after=after_play)

        print(f"{Timestamp()} [{vc.guild.name}] Now playing: {song.title}")

        # Get the next songs ready while this one plays
        self.prefetch(gp)
        if gp.radio and len(gp.radio_preview) < 2:
            radio_cog = self.client.get_cog("Radio")
            if radio_cog:
                self._spawn(radio_cog.preload(guild_id, song))

        # Schedule the crossfade trigger if fade is on and duration is known
        if gp.fade and song.duration > gp.fade_duration + 2:
            gp._fade_task = asyncio.create_task(
                self._trigger_crossfade(vc, guild_id, song, song.duration - gp.fade_duration)
            )

        await self._send_now_playing(guild_id, song, vc)

    def prefetch(self, gp: GuildPlayer):
        """Look up the next few songs in the background. The rest of the queue waits:
        looking up a whole playlist at once gets the bot rate-limited by YouTube, and
        the stream URLs would expire before their turn."""
        for song in gp.queue[:PREFETCH]:
            if not song.ready:
                self._spawn(self._prefetch_one(song))

    @staticmethod
    async def _prefetch_one(song: Song):
        try:
            await song.ensure()
        except Exception:
            pass   # tried again, and reported, when its turn comes

    async def _trigger_crossfade(self, vc: discord.VoiceClient, guild_id: int, song: Song, trigger_at: float):
        """
        Waits until `song` has played for trigger_at seconds, then starts the
        MixedSource crossfade into the next song while it is still playing.
        """
        gp = self.get_player(guild_id)
        while gp.elapsed < trigger_at:   # the clock stops while paused
            await asyncio.sleep(max(trigger_at - gp.elapsed, 0.5))

        if gp.current is not song or not vc.is_connected() or not vc.is_playing() or gp.loop:
            return

        source = gp.queue if gp.queue else gp.radio_preview if gp.radio else []
        if not source or not source[0].ready:
            return   # not loaded in time, so change over normally at the end

        next_song = source.pop(0)
        gp.history.append(song)
        del gp.history[:-50]
        if gp.loop_queue:
            gp.queue.append(song)

        await self._play_song(vc, next_song, guild_id, crossfade_from=vc.source)

    async def _advance(self, vc: discord.VoiceClient, guild_id: int):
        if not vc.is_connected():
            return
        gp = self.get_player(guild_id)
        if vc.is_playing() or vc.is_paused() or gp.starting:
            return   # something else already started the next song
        gp.cancel_fade()

        current = gp.current

        if current:
            if gp.loop:
                return await self._play_song(vc, current, guild_id)

            gp.history.append(current)
            del gp.history[:-50]
            if gp.loop_queue:
                gp.queue.append(current)
            gp.current = None

        if gp.queue:
            return await self._play_song(vc, gp.queue.pop(0), guild_id)

        last = gp.history[-1] if gp.history else None
        if gp.radio and last:
            next_song = None
            if gp.radio_preview:
                next_song = gp.radio_preview.pop(0)
            else:
                radio_cog = self.client.get_cog("Radio")
                if radio_cog:
                    gp.starting = True
                    try:
                        next_song = await radio_cog.fetch_next(guild_id, last)
                    finally:
                        gp.starting = False
            # A song may have been queued while the radio was searching
            if gp.queue:
                if next_song:
                    gp.radio_preview.insert(0, next_song)
                next_song = gp.queue.pop(0)
            if next_song:
                return await self._play_song(vc, next_song, guild_id)

        await self._delete_embed(gp)
        await self._delayed_cleanup(vc, guild_id)

    async def _delayed_cleanup(self, vc: discord.VoiceClient, guild_id: int):
        await asyncio.sleep(300)
        gp = self.get_player(guild_id)
        if vc.is_connected() and not self._busy(vc, gp) and not gp.queue:
            await self._cleanup(vc, guild_id)

    @staticmethod
    def _busy(vc: discord.VoiceClient, gp: GuildPlayer) -> bool:
        return vc.is_playing() or vc.is_paused() or gp.starting

    async def _cleanup(self, vc: discord.VoiceClient, guild_id: int):
        gp = self.get_player(guild_id)
        await self._delete_embed(gp)
        eq_cog = self.client.get_cog("Equalizer")
        if eq_cog:
            await eq_cog.clear_eq(guild_id)
        gp.clear()
        await vc.disconnect()
        print(f"{Timestamp()} [{vc.guild.name}] Disconnected (cleanup).")

    async def _lookup(self, query: str, requester, guild_id: int) -> tuple[list[Song], str | None]:
        """Turn whatever was given to /play into songs, plus a name for what was
        loaded if it's more than one song. Raises ValueError with a message for
        the user if there's nothing to play.

        Spotify and Deezer never give out actual audio, so their links become
        "Artist - Title" searches on YouTube (see data/spotify.py, data/deezer.py)."""
        if not query.startswith(('http://', 'https://')):
            return [await Song.resolve(query, requester)], None

        for name, is_url, expand, resolve in (
            ("Spotify", _is_spotify_url, _expand_spotify_url, _resolve_spotify),
            ("Deezer",  _is_deezer_url,  _expand_deezer_url,  _resolve_deezer),
        ):
            url = await expand(query)
            if not is_url(url):
                continue
            if name == "Spotify" and not _spotify_enabled_for_guild(guild_id):
                raise ValueError("Spotify links aren't enabled for this server. "
                                 "An admin can turn them on from the dashboard.")
            queries = await resolve(url)
            if not queries:
                hint = (" Make sure SPOTIFY_CLIENT_ID/SPOTIFY_CLIENT_SECRET are set correctly."
                        if name == "Spotify" else "")
                raise ValueError(f"Couldn't find anything at that {name} link.{hint}")
            songs = [Song.placeholder(requester, query=q) for q in queries]
            return songs, f"{name} playlist" if len(songs) > 1 else None

        is_playlist, tracks = await _extract_flat(query)
        if not tracks:
            raise ValueError(f"Could not resolve: {query}")
        if not is_playlist:
            return [Song(tracks[0], requester)], None
        songs = [Song.placeholder(requester, entry=t) for t in tracks]
        return songs, "playlist" if len(songs) > 1 else None

    @commands.Cog.listener()
    async def on_voice_state_update(self, member: discord.Member, before, after):
        vc = member.guild.voice_client
        if vc and vc.channel and len(vc.channel.members) == 1:
            await asyncio.sleep(300)
            if vc.is_connected() and len(vc.channel.members) == 1:
                await self._cleanup(vc, member.guild.id)

    async def toggle_pause_resume(self, interaction: discord.Interaction, btn: discord.ui.Button):
        if not await require(interaction, "music"):
            return
        vc = interaction.guild.voice_client
        gp = self.get_player(interaction.guild.id)
        if not vc:
            return await interaction.response.send_message("Not in a voice channel.", ephemeral=True)
        if vc.is_playing():
            vc.pause()
            gp.pause_clock()
            btn.emoji = discord.PartialEmoji.from_str(EMOJI_PLAY)
        elif vc.is_paused():
            vc.resume()
            gp.resume_clock()
            btn.emoji = discord.PartialEmoji.from_str(EMOJI_PAUSE)
        else:
            return await interaction.response.send_message("Nothing is playing.", ephemeral=True)
        await interaction.response.edit_message(view=btn.view)

    async def do_skip(self, interaction: discord.Interaction):
        if not await require(interaction, "music"):
            return
        vc = interaction.guild.voice_client
        gp = self.get_player(interaction.guild.id)
        if not vc or not (vc.is_playing() or vc.is_paused()):
            if gp.radio:
                return await interaction.response.send_message(
                    "Radio is loading the next song.", ephemeral=True)
            return await interaction.response.send_message("Nothing to skip.", ephemeral=True)
        # When radio is on and the preview is empty the next song needs to be fetched first.
        # Rate-limit skips to avoid stacking requests and give a friendly message.
        if gp.radio and not gp.queue and not gp.radio_preview:
            now = time.time()
            if now - gp._last_skip < 12:
                return await interaction.response.send_message(
                    "Woah, slow down there, I can't DJ faster than that.", ephemeral=True)
        gp._last_skip = time.time()
        # Cancel any in-progress fade so skip feels instant
        gp.cancel_fade()
        vc.stop()
        await interaction.response.defer()

    async def go_back(self, interaction: discord.Interaction):
        if not await require(interaction, "music"):
            return
        gp = self.get_player(interaction.guild.id)
        vc = interaction.guild.voice_client
        if not vc:
            return await interaction.response.send_message("Not connected.", ephemeral=True)
        if not gp.history:
            return await interaction.response.send_message("No previous songs.", ephemeral=True)
        prev = gp.history.pop()
        if gp.current:
            gp.queue.insert(0, gp.current)
        gp.queue.insert(0, prev)
        gp.current = None
        gp.cancel_fade()
        if vc.is_playing() or vc.is_paused():
            vc.stop()
        else:
            self._spawn(self._advance(vc, interaction.guild.id))   # the queue had run out
        await interaction.response.defer()

    async def do_stop(self, interaction: discord.Interaction):
        if not await require(interaction, "music"):
            return
        vc = interaction.guild.voice_client
        if not vc:
            return await interaction.response.send_message("Not connected.", ephemeral=True)
        await self._cleanup(vc, interaction.guild.id)
        await interaction.response.send_message("👋 Cya Later.")

    @app_commands.command(name="play", description="Play a song, album, or playlist from a URL or search.")
    @app_commands.describe(
        query="URL, album name, or search term",
        priority="Insert this song next in the queue instead of at the end"
    )
    async def play(self, interaction: discord.Interaction, query: str, priority: bool = False):
        if not await require(interaction, "music"):
            return
        if not interaction.user.voice:
            return await interaction.response.send_message("Join a voice channel first.", ephemeral=True)

        await interaction.response.defer()

        guild_id = interaction.guild.id
        gp       = self.get_player(guild_id)
        channel  = interaction.user.voice.channel

        gp.text_channel = interaction.channel

        # Search while the voice connection is being set up instead of after it
        lookup = self._spawn(self._lookup(query, interaction.user, guild_id))
        try:
            async with gp.connect_lock:   # two people may use /play at the same time
                vc = interaction.guild.voice_client
                if not vc:
                    vc = await channel.connect(self_deaf=True)
                elif vc.channel != channel:
                    await vc.move_to(channel)
        except Exception:
            lookup.cancel()
            raise

        try:
            songs, collection = await lookup
            total = len(songs)
            if not self._busy(vc, gp):
                # Nothing is playing, so the first song has to load now. Skip over
                # a few unavailable ones rather than giving up on the playlist.
                for attempt in range(3):
                    try:
                        await songs[0].ensure()
                        break
                    except Exception:
                        if attempt == 2 or len(songs) == 1:
                            raise
                        songs.pop(0)
        except Exception as e:
            return await interaction.followup.send(f"Error: {e}", ephemeral=True)

        if not vc.is_connected():
            return await interaction.followup.send("Stopped before the song had loaded.", ephemeral=True)

        # No awaits from here until playback starts, so that two /play calls at
        # once can't both decide that nothing is playing.
        if priority:
            gp.queue[:0] = songs
        else:
            gp.queue.extend(songs)

        if self._busy(vc, gp):
            self.prefetch(gp)
            if collection:
                msg = f"Added {collection} — **{total} tracks** to queue."
            elif priority:
                msg = f"⏫ **{songs[0].title}** added to the front of the queue."
            else:
                msg = f"Added **{songs[0].title}** to queue (position {len(gp.queue)})."
            return await interaction.followup.send(msg)

        msg = f"Loaded {collection} — **{total} tracks**." if collection else f"Playing **{songs[0].title}**"
        await asyncio.gather(
            self._play_song(vc, gp.queue.pop(0), guild_id),
            interaction.followup.send(msg),
        )

    @app_commands.command(name="shuffle", description="Shuffle the current queue.")
    async def shuffle(self, interaction: discord.Interaction):
        if not await require(interaction, "music"):
            return
        gp = self.get_player(interaction.guild.id)
        if not gp.queue:
            return await interaction.response.send_message("Queue is empty.", ephemeral=True)
        random.shuffle(gp.queue)
        self.prefetch(gp)
        await interaction.response.send_message(
            f"🔀 Shuffled **{len(gp.queue)}** song(s).", ephemeral=True
        )

    @app_commands.command(name="skip", description="Skip the current song.")
    async def skip(self, interaction: discord.Interaction):
        if not await require(interaction, "music"):
            return
        vc = interaction.guild.voice_client
        gp = self.get_player(interaction.guild.id)
        if not vc or not (vc.is_playing() or vc.is_paused()):
            if gp.radio:
                return await interaction.response.send_message("Radio is loading the next song.", ephemeral=True)
            return await interaction.response.send_message("Nothing to skip.", ephemeral=True)
        if gp.radio and not gp.queue and not gp.radio_preview:
            now = time.time()
            if now - gp._last_skip < 12:
                return await interaction.response.send_message(
                    "Woah, slow down there, I can't DJ faster than that.", ephemeral=True)
        gp._last_skip = time.time()
        gp.cancel_fade()
        vc.stop()
        await interaction.response.send_message("Skipped.", ephemeral=True)

    @app_commands.command(name="back", description="Go back to the previous song.")
    async def back(self, interaction: discord.Interaction):
        await self.go_back(interaction)

    @app_commands.command(name="leave", description="Stop music and leave.")
    async def leave(self, interaction: discord.Interaction):
        if not await require(interaction, "music"):
            return
        vc = interaction.guild.voice_client
        if not vc:
            return await interaction.response.send_message("Not connected.", ephemeral=True)
        await self._cleanup(vc, interaction.guild.id)
        await interaction.response.send_message("👋 Cya Later.")

    @app_commands.command(name="nowplaying", description="Show what's currently playing.")
    async def nowplaying(self, interaction: discord.Interaction):
        gp = self.get_player(interaction.guild.id)
        vc = interaction.guild.voice_client
        if not gp.current:
            return await interaction.response.send_message("Nothing is playing.", ephemeral=True)
        await interaction.response.send_message(embed=self._build_embed(gp.current, gp, vc))

    @app_commands.command(name="loop", description="Toggle loop for the current song.")
    async def loop_cmd(self, interaction: discord.Interaction):
        if not await require(interaction, "music"):
            return
        gp = self.get_player(interaction.guild.id)
        gp.loop = not gp.loop
        if gp.loop:
            gp.loop_queue = False
            if gp.radio:
                gp.radio = False
                gp.radio_preview.clear()
                return await interaction.response.send_message(
                    "Loop enabled. Radio mode disabled.", ephemeral=True)
        await interaction.response.send_message(
            f"Loop {'enabled' if gp.loop else 'disabled'}.", ephemeral=True)

    @app_commands.command(name="loopqueue", description="Toggle loop for the entire queue.")
    async def loopqueue_cmd(self, interaction: discord.Interaction):
        if not await require(interaction, "music"):
            return
        gp = self.get_player(interaction.guild.id)
        gp.loop_queue = not gp.loop_queue
        if gp.loop_queue:
            gp.loop = False
            if gp.radio:
                gp.radio = False
                gp.radio_preview.clear()
                return await interaction.response.send_message(
                    "Queue loop enabled. Radio mode disabled.", ephemeral=True)
        await interaction.response.send_message(
            f"Queue loop {'enabled' if gp.loop_queue else 'disabled'}.", ephemeral=True)

    @app_commands.command(name="fade", description="Toggle crossfade between songs.")
    async def fade_cmd(self, interaction: discord.Interaction):
        if not await require(interaction, "music"):
            return
        gp = self.get_player(interaction.guild.id)
        gp.fade = not gp.fade
        await interaction.response.send_message(
            f"Crossfade {'enabled' if gp.fade else 'disabled'}.", ephemeral=True)

    @app_commands.command(name="remove", description="Remove a song from the queue by position.")
    @app_commands.describe(position="Position in the queue (1 = next up)")
    async def remove(self, interaction: discord.Interaction, position: int):
        if not await require(interaction, "music"):
            return
        gp = self.get_player(interaction.guild.id)
        if position < 1 or position > len(gp.queue):
            return await interaction.response.send_message("Invalid position.", ephemeral=True)
        removed = gp.queue.pop(position - 1)
        self.prefetch(gp)
        await interaction.response.send_message(f"Removed **{removed.title}**.", ephemeral=True)

    @app_commands.command(name="clearqueue", description="Clear the entire queue.")
    async def clearqueue(self, interaction: discord.Interaction):
        if not await require(interaction, "music"):
            return
        gp = self.get_player(interaction.guild.id)
        gp.queue.clear()
        await interaction.response.send_message("Queue cleared.", ephemeral=True)

    @property
    def queues(self) -> dict:
        return {gid: p.queue for gid, p in self._players.items()}

    def get_current(self, guild_id: int) -> Song | None:
        player = self._players.get(guild_id)
        return player.current if player else None


async def setup(client):
    await client.add_cog(Music(client))
