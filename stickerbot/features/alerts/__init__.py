"""Alerts: ntfy push, a persisted alert gate with owner-DM fallback, a heartbeat pinger, start-up self-checks
and watchers for failing adds, ERROR log lines, failing getUpdates and long flood waits.

setup() registers and does no I/O (the gate table aside). See docs/features/alerts.md.
"""
from __future__ import annotations

import html

from stickerbot.redact import add_secret

from . import checks, command, gate, net, watch
from .core import State, load_settings


def _esc(text: str) -> str:
    return html.escape(text, quote=False)


def setup(app) -> None:
    cfg = load_settings(app.cfg)
    st = State(cfg)
    app.ensure(gate.DDL)
    gate.install(app, st)
    add_secret(cfg.ntfy_token)
    add_secret(cfg.heartbeat_url)

    holder: dict = {}

    async def startup() -> None:
        st.gate.prune()
        holder["obs"] = watch.install(app, st)
        await checks.run(app, st)

    def stop() -> None:
        obs = holder.pop("obs", None)
        if obs is not None:
            watch.uninstall(obs)

    app.hooks.on("startup", startup, order=90, owner="alerts")
    app.shutdown(stop)
    if cfg.failed_adds > 0:
        app.hooks.on("outcome", watch.make_on_outcome(app, st), owner="alerts")
    if cfg.heartbeat_on:
        app.every(cfg.heartbeat_interval, net.make_task(app, st), "alerts-heartbeat")
    if cfg.errors_min > 0:
        app.every(600, watch.make_errors_task(app, st), "alerts-errors")
    if cfg.poll_seconds > 0:
        app.every(60, watch.make_polling_task(app, st), "alerts-polling")
    if cfg.flood_seconds > 0:
        app.every(30, watch.make_flood_task(app, st), "alerts-flood")

    @app.command("alerts", "Alert channels and open alerts", "owner")
    async def alerts_cmd(msg, cmd) -> None:
        arg = (cmd.args or "").strip().lower()
        if arg == "":
            await app.respond(msg, _esc(command.render_state(app, st)))
        elif arg == "test":
            await app.respond(msg, _esc(await command.run_test(app, st)))
        else:
            await app.explain(msg, _esc(command.USAGE))
            if msg.chat.type != "private":
                await app.react(msg.chat.id, msg.message_id, "👎")

    app.status(lambda: command.status_line(app, st))
    app.services["alerts"] = st
