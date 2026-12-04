"""Start-up self-checks: the getMe flags (privacy mode, inline mode) and this unit's own settings.

Nothing is probed at start-up: no ntfy request, no heartbeat ping, no message to the owner. Each rule is
wrapped on its own, so one failing rule never skips the others. The flags are read once per start.
"""
from __future__ import annotations

from .core import State, log

PRIVACY = ("privacy mode is on: the bot only sees commands in the group, so no sticker is hoovered. "
           "In BotFather send /setprivacy and choose Disable, then remove the bot from the group and add it again")
INLINE = "inline mode is off: searching with @bot cannot work. In BotFather send /setinline"
CONFIG_NTFY = "setting {name} is missing or invalid: ntfy is off and alerts go to the owner by DM"
CONFIG_BEAT = "setting {name} is invalid: the heartbeat is off"


async def _raise(app, key: str, text: str, priority: str = "default") -> None:
    await app.alert(f"stickerbot: {key}", text, key=key, priority=priority)


async def privacy(app, st: State, me) -> None:
    if getattr(me, "can_read_all_group_messages", None) is True:
        await app.resolve("alerts-privacy")
        return
    # privacy mode on (or the flag is missing): a group ADMIN still receives every message
    admin = False
    group = app.group_id()
    if group is not None:
        try:
            m = await app.hoover.tg(lambda: app.bot.get_chat_member(group, me.id), "get_chat_member")
            admin = getattr(m, "status", None) in ("administrator", "creator")
        except Exception as e:  # noqa: BLE001
            log.info("could not look up the bot's own membership: %s", type(e).__name__)
    if admin:
        await app.resolve("alerts-privacy")
    else:
        await _raise(app, "alerts-privacy", PRIVACY, "high")


async def inline(app, st: State, me) -> None:
    if "search" not in app.services or getattr(me, "supports_inline_queries", None) is True:
        await app.resolve("alerts-inline")
    else:
        await _raise(app, "alerts-inline", INLINE)


async def own_settings(app, st: State, me) -> None:
    c = st.cfg
    if c.invalid_ntfy:
        await _raise(app, "alerts-config-ntfy", CONFIG_NTFY.format(name=c.invalid_ntfy))
    else:
        await app.resolve("alerts-config-ntfy")
    if c.invalid_heartbeat:
        await _raise(app, "alerts-config-heartbeat", CONFIG_BEAT.format(name=c.invalid_heartbeat))
    else:
        await app.resolve("alerts-config-heartbeat")


async def run(app, st: State) -> None:
    """Hook `startup` (late order). Never raises."""
    me = None
    try:
        me = await app.hoover.tg(lambda: app.bot.get_me(), "get_me")
    except Exception as e:  # noqa: BLE001
        log.warning("getMe failed in the self-check: %s", type(e).__name__)
    for rule in (privacy, inline, own_settings):
        if me is None and rule is not own_settings:
            continue        # without getMe nothing is known: neither alert nor resolve
        try:
            await rule(app, st, me)
        except Exception as e:  # noqa: BLE001
            log.warning("self-check %s failed: %s", rule.__name__, type(e).__name__)
