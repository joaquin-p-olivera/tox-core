"""`!yt <link>` sends the video of a YouTube link, `!ytm <link>` the audio. Words instead of a link
(`!yt más allá de todo luis miguel`) send the first video YouTube finds for them, with its link under the title so
the chat can tell which one it got.

The download takes seconds, not milliseconds, so both answer with a ⏳ and a job (the same way !claude does) and the
file is sent when it is there. The link can also be in the message being replied to, which is how it usually
arrives: somebody pastes it, somebody else asks for it.
"""

import logging
import threading

from ..schemas import Reply
from ..services import jobs, media_cache, youtube
from .registry import CommandContext, command

logger = logging.getLogger("tox.youtube")

CATEGORY = "Diversión"
WAITING_REACTION = "⏳"
FAILED_REACTION = "⚠️"


def _wanted(ctx: CommandContext) -> tuple[str | None, str]:
    """``(link, search)``: the link the command was given, or else the words to look for, or else (nothing after the
    command) the link in the message it replies to. Words win over a quoted link: they are what was just asked."""
    words = ctx.raw_args.strip()
    if words:
        return youtube.link_in(words), "" if youtube.link_in(words) else words
    quoted = ctx.message.quoted.text if ctx.message.quoted else ""
    return youtube.link_in(quoted), ""


def _send(ctx: CommandContext, *, audio_only: bool) -> Reply | str:
    link, search = _wanted(ctx)
    if link is None and not search:
        return f"Pasame un link de YouTube o qué buscar: {ctx.prefix}{ctx.invoked_as} <link o búsqueda>"

    settings = ctx.settings
    job_id = jobs.create(settings.YT_TIMEOUT_SECONDS + 120)

    def work() -> None:
        try:
            url = link or youtube.search(search, settings)
            media = youtube.fetch(url, settings, audio_only=audio_only)
        except youtube.YoutubeError as error:
            jobs.finish(job_id, [Reply(reaction=FAILED_REACTION), Reply(text=str(error))])
            return
        except Exception:
            logger.exception("Could not fetch %s", link or search)
            jobs.finish(job_id, [Reply(reaction=FAILED_REACTION), Reply(text="Algo salió mal bajando ese video.")])
            return
        media_id = media_cache.store(media.data, media.mimetype, settings.MEDIA_CACHE_SECONDS)
        caption = f"🎬 {media.title} ({youtube.mmss(media.duration)} · {media.quality})"
        if search:
            caption += f"\n{url}"
        sent = Reply(audio=media_id) if audio_only else Reply(video=media_id)
        jobs.finish(job_id, [Reply(reaction=""), sent, Reply(text=caption)])

    threading.Thread(target=work, name="youtube", daemon=True).start()
    return Reply(reaction=WAITING_REACTION, job=job_id)


@command(
    "yt",
    description="Manda el video de un link de YouTube, o el primero que encuentra para lo que le escribas",
    usage="yt <link o búsqueda>   (o respondiendo a un mensaje con el link)",
    category=CATEGORY,
)
def video(ctx: CommandContext) -> Reply | str:
    return _send(ctx, audio_only=False)


@command(
    "ytm",
    description="Manda solo el audio de un link de YouTube, o del primero que encuentra para lo que le escribas",
    usage="ytm <link o búsqueda>   (o respondiendo a un mensaje con el link)",
    category=CATEGORY,
)
def audio(ctx: CommandContext) -> Reply | str:
    return _send(ctx, audio_only=True)
