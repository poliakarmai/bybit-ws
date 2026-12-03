"""GridSignal: permanent Telegram errors must not be classified as transient.

PTB makes ``BadRequest`` a subclass of ``NetworkError``; the global error handler used
``isinstance(err, (NetworkError, ...))`` and therefore swallowed every per-chat failure as a
"network blip". A stuck alert then retried forever (03.12.2026: BTCUSDT → 136817688,
``User_bot_to_bot_disabled``, every 2 minutes for days).
"""
import importlib.util
import sys
from pathlib import Path

import pytest
from telegram.error import BadRequest, Forbidden, NetworkError, TimedOut

pytestmark = pytest.mark.skipif(not Path("/home/openclaw/bybit-ws/gridsignal-bot.py").exists(),
                                reason="gridsignal-bot.py not present")


def _load_bot():
    if "gridsignal_bot" in sys.modules:
        return sys.modules["gridsignal_bot"]
    path = Path(__file__).resolve().parents[1] / "gridsignal-bot.py"
    spec = importlib.util.spec_from_file_location("gridsignal_bot", path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["gridsignal_bot"] = mod
    spec.loader.exec_module(mod)
    return mod


def test_permanent_errors_are_not_swallowed_as_network_blips():
    bot = _load_bot()
    assert issubclass(BadRequest, NetworkError), "PTB changed: revisit the classifier"
    assert isinstance(BadRequest("User_bot_to_bot_disabled"), bot.PERMANENT_TG_ERRORS)
    assert isinstance(Forbidden("bot was blocked by the user"), bot.PERMANENT_TG_ERRORS)
    assert not isinstance(NetworkError("timed out"), bot.PERMANENT_TG_ERRORS)
    assert not isinstance(TimedOut("timed out"), bot.PERMANENT_TG_ERRORS)