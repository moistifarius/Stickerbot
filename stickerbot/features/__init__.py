"""Feature loader. A feature is `stickerbot/features/<name>.py` with `def setup(app: App) -> None`.

Loaded in sorted order unless named in FEATURES_DISABLED. A feature whose import or setup raises is
logged and skipped, and what it had registered is rolled back (hooks, commands, ops, routers,
periodic tasks, shutdown callbacks, alert sinks, services).
"""
from __future__ import annotations

import importlib
import logging
import pkgutil
from typing import Any, Callable, Iterable

log = logging.getLogger("stickerbot")

Setup = Callable[[Any], None]


def discover() -> list[str]:
    return sorted(m.name for m in pkgutil.iter_modules(__path__) if not m.name.startswith("_"))  # type: ignore[name-defined]


def load_features(app: Any, features: Iterable[str | tuple[str, Setup]] | None = None) -> dict[str, list[str]]:
    """Load features into `app`. `features` defaults to every module in this package; tests may pass names
    or (name, setup) pairs. Returns {"loaded": [...], "disabled": [...], "failed": [...]}."""
    entries = list(features) if features is not None else discover()
    result: dict[str, list[str]] = {"loaded": [], "disabled": [], "failed": []}
    named = [(e, None) if isinstance(e, str) else (e[0], e[1]) for e in entries]
    for name, setup in sorted(named, key=lambda t: t[0]):
        if name in app.cfg.features_disabled:
            log.info("Feature %s is disabled", name)
            result["disabled"].append(name)
            continue
        snap = app.snapshot()
        app.current_feature = name
        try:
            if setup is None:
                setup = importlib.import_module(f"{__name__}.{name}").setup
            setup(app)
        except Exception:  # noqa: BLE001 - one broken feature must not take the bot down
            log.exception("Feature %s failed to load; skipping it", name)
            app.restore(snap)
            result["failed"].append(name)
        else:
            result["loaded"].append(name)
            log.info("Feature %s loaded", name)
        finally:
            app.current_feature = ""
    app.features = result
    return result
