"""tvhub: make the Raspberry Pi the digital hub between an LG webOS TV and a USB DAC.

Audio paths (both end in CamillaDSP, which owns the USB DAC):
  TV optical  -> USB S/PDIF receiver (S2 Digi)  -> CamillaDSP "tv" config    -> USB DAC
  snapclient  -> ALSA Loopback                   -> CamillaDSP "music" config -> USB DAC

What this daemon does:
  * Watches the TV over Wi-Fi (webOS API). TV on -> TV source, TV off -> music source.
  * Follows the TV volume/mute (TV sound out = "LG Sound Sync (Optical)") and applies it
    as CamillaDSP main volume, so the LG remote controls the DAC volume.
  * Small local HTTP API (for a web UI) to read status and force a source.

Run as the `tvhub` command (see pyproject.toml). Works with CamillaDSP v3/v4.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import math
import signal
from pathlib import Path
from string import Template
from typing import Any

import aiohttp
import yaml
from aiohttp import WSMsgType, web

try:
    from aiowebostv import WebOsClient
    from aiowebostv import exceptions as webos_exceptions
except ImportError:  # allow --print-taper / --render without aiowebostv installed
    WebOsClient = None  # type: ignore[assignment]
    webos_exceptions = None  # type: ignore[assignment]

LOG = logging.getLogger("tvhub")

DEFAULTS: dict[str, Any] = {
    "tv": {"host": None, "retry_interval": 5},
    "camilladsp": {"url": "ws://127.0.0.1:1234", "resync_interval": 10},
    "devices": {
        "spdif_device": "hw:CARD=Audio,DEV=0",
        "spdif_format": "S32_LE",
        "loopback_device": "hw:Loopback,1,0",
        "loopback_format": "S32_LE",
        "loopback_samplerate": 48000,
        "dac_device": "hw:CARD=Velvet,DEV=0",
        "dac_format": "S32_LE",
    },
    "volume": {
        "taper": "power",  # power | linear_db
        "exponent": 2.0,  # power taper: dB = 20 * exponent * log10(v / 100)
        "db_per_step": 0.6,  # linear_db taper: dB = -(100 - v) * db_per_step
        "max_db": -3.0,  # CamillaDSP volume at TV volume 100 (headroom: resampler overshoot clips at 0 dB)
        "min_db": -80.0,  # floor; TV volume 0 always mutes
    },
    "music": {"volume_db": -12.0},
    "switching": {"settle_ms": 250},
    "api": {"enabled": True, "host": "127.0.0.1", "port": 8787},
    "state_dir": "/var/lib/tvhub",
    "templates_dir": str(Path(__file__).resolve().parent / "camilladsp"),
}

SOURCES = ("tv", "music")
MODES = ("auto", "tv", "music")


# --------------------------------------------------------------------------- config


def _merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _merge(out[key], value)
        else:
            out[key] = value
    return out


def load_config(path: str | None) -> dict[str, Any]:
    data: dict[str, Any] = {}
    if path:
        with open(path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh) or {}
    return _merge(DEFAULTS, data)


# --------------------------------------------------------------------------- volume


def tv_volume_to_db(volume: int | None, vcfg: dict[str, Any]) -> float | None:
    """Map a TV volume step (0..100) to a CamillaDSP gain in dB.

    Returns None for volume 0 (caller mutes). Result is clamped to [min_db, max_db].
    """
    if volume is None:
        return None
    v = max(0, min(100, int(volume)))
    if v == 0:
        return None
    taper = vcfg.get("taper", "power")
    if taper == "power":
        curve = 20.0 * float(vcfg.get("exponent", 2.0)) * math.log10(v / 100.0)
    elif taper == "linear_db":
        curve = -(100 - v) * float(vcfg.get("db_per_step", 0.6))
    else:
        raise ValueError(f"unknown volume taper: {taper!r}")
    db = float(vcfg.get("max_db", 0.0)) + curve
    return round(max(float(vcfg.get("min_db", -80.0)), min(float(vcfg.get("max_db", 0.0)), db)), 2)


# --------------------------------------------------------------------------- CamillaDSP


class CamillaError(RuntimeError):
    """CamillaDSP returned an error result."""


class CamillaDSP:
    """Minimal async websocket client for CamillaDSP (v3/v4 command set)."""

    def __init__(self, url: str) -> None:
        self.url = url
        self._session: aiohttp.ClientSession | None = None
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._lock = asyncio.Lock()

    async def _connect(self) -> aiohttp.ClientWebSocketResponse:
        if self._ws is not None and not self._ws.closed:
            return self._ws
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession()
        self._ws = await self._session.ws_connect(self.url, heartbeat=30)
        LOG.info("connected to CamillaDSP at %s", self.url)
        return self._ws

    async def _drop(self) -> None:
        if self._ws is not None:
            with contextlib.suppress(Exception):
                await self._ws.close()
        self._ws = None

    async def query(self, command: str, arg: Any = None, timeout: float = 5.0) -> Any:
        message = json.dumps(command) if arg is None else json.dumps({command: arg})
        async with self._lock:
            ws = await self._connect()
            try:
                await ws.send_str(message)
                reply = await asyncio.wait_for(ws.receive(), timeout)
            except (aiohttp.ClientError, OSError, asyncio.TimeoutError, RuntimeError):
                await self._drop()
                raise
            if reply.type is not WSMsgType.TEXT:
                await self._drop()
                raise ConnectionError(f"CamillaDSP connection closed ({reply.type})")
        data = json.loads(reply.data)
        result = data.get(command, {}) if isinstance(data, dict) else {}
        if result.get("result") != "Ok":
            raise CamillaError(f"{command} failed: {result}")
        return result.get("value")

    async def close(self) -> None:
        await self._drop()
        if self._session is not None:
            await self._session.close()


# --------------------------------------------------------------------------- hub


class Hub:
    """Decides the active source and keeps CamillaDSP in sync with it."""

    def __init__(self, cfg: dict[str, Any], dsp: CamillaDSP) -> None:
        self.cfg = cfg
        self.dsp = dsp
        self.mode = "auto"
        self.tv_on = False
        self.tv_connected = False
        self.tv_volume: int | None = None
        self.tv_muted = False
        self.sound_output: str | None = None
        self.active: str | None = None  # source whose config CamillaDSP currently runs
        self._sent_volume: float | None = None
        self._sent_mute: bool | None = None
        self._wakeup = asyncio.Event()
        self._templates = {
            name: Path(cfg["templates_dir"], f"{name}.yml").read_text(encoding="utf-8")
            for name in SOURCES
        }

    # ----- inputs

    async def on_tv_state(self, state: Any) -> None:
        """aiowebostv state callback (receives WebOsTvState)."""
        self.tv_on = bool(getattr(state, "is_on", False))
        volume = getattr(state, "volume", None)
        muted = getattr(state, "muted", None)
        if volume is not None:
            self.tv_volume = int(volume)
            if self.tv_volume < 0 and not getattr(self, "_warned_no_level", False):
                # Plain "Optical Out Device" mode reports -1: the TV keeps no level.
                LOG.warning(
                    "TV reports no volume level (volume=%s, output=%s); TV audio stays muted. "
                    "Set Sound Out to LG Sound Sync (Optical).",
                    self.tv_volume, getattr(state, "sound_output", None),
                )
                self._warned_no_level = True
            elif self.tv_volume >= 0:
                self._warned_no_level = False
        if muted is not None:
            self.tv_muted = bool(muted)
        self.sound_output = getattr(state, "sound_output", None) or self.sound_output
        LOG.debug(
            "TV state: on=%s volume=%s muted=%s output=%s",
            self.tv_on, self.tv_volume, self.tv_muted, self.sound_output,
        )
        self.poke()

    def on_tv_connection(self, connected: bool) -> None:
        self.tv_connected = connected
        if not connected:
            self.tv_on = False
        self.poke()

    def set_mode(self, mode: str) -> None:
        if mode not in MODES:
            raise ValueError(f"mode must be one of {MODES}")
        LOG.info("mode -> %s", mode)
        self.mode = mode
        self.poke()

    def poke(self) -> None:
        self._wakeup.set()

    # ----- decisions

    def wanted_source(self) -> str:
        if self.mode != "auto":
            return self.mode
        return "tv" if self.tv_on else "music"

    def wanted_volume(self, source: str) -> tuple[float | None, bool]:
        if source == "tv":
            db = tv_volume_to_db(self.tv_volume, self.cfg["volume"])
            return db, bool(self.tv_muted or db is None)
        return float(self.cfg["music"]["volume_db"]), False

    def render(self, source: str) -> str:
        return Template(self._templates[source]).substitute(self.cfg["devices"])

    # ----- actions

    async def apply(self) -> None:
        want = self.wanted_source()
        if want != self.active:
            LOG.info("switching source: %s -> %s", self.active, want)
            await self._set_mute(True)
            await self.dsp.query("SetConfig", self.render(want))
            self.active = want
            self._sent_volume = None  # force volume re-send for the new source
            await asyncio.sleep(self.cfg["switching"]["settle_ms"] / 1000)
        db, mute = self.wanted_volume(want)
        if db is not None and db != self._sent_volume:
            await self.dsp.query("SetVolume", db)
            self._sent_volume = db
            LOG.debug("volume %.2f dB", db)
        await self._set_mute(mute)

    async def _set_mute(self, mute: bool) -> None:
        if mute != self._sent_mute:
            await self.dsp.query("SetMute", mute)
            self._sent_mute = mute

    async def check_dsp(self) -> None:
        """Re-send the config if CamillaDSP restarted or stopped (e.g. after a capture error)."""
        state = await self.dsp.query("GetState")
        if state in ("Inactive",) and self.active is not None:
            LOG.warning("CamillaDSP is %s, re-sending %s config", state, self.active)
            self.forget()

    def forget(self) -> None:
        self.active = None
        self._sent_volume = None
        self._sent_mute = None

    async def run(self) -> None:
        resync = float(self.cfg["camilladsp"]["resync_interval"])
        self.poke()
        while True:
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._wakeup.wait(), timeout=resync)
            self._wakeup.clear()
            try:
                await self.check_dsp()
                await self.apply()
            except (CamillaError, ConnectionError, OSError, aiohttp.ClientError, asyncio.TimeoutError) as err:
                LOG.warning("CamillaDSP not ready: %s", err)
                self.forget()
                await asyncio.sleep(2)
                self.poke()
            except (KeyError, ValueError) as err:  # bad template/config: keep running, retry later
                LOG.error("config error: %s", err)
                self.forget()
                await asyncio.sleep(30)
                self.poke()

    def status(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "active_source": self.active,
            "wanted_source": self.wanted_source(),
            "tv_connected": self.tv_connected,
            "tv_on": self.tv_on,
            "tv_volume": self.tv_volume,
            "tv_muted": self.tv_muted,
            "tv_sound_output": self.sound_output,
            "dsp_volume_db": self._sent_volume,
            "dsp_muted": self._sent_mute,
        }


# --------------------------------------------------------------------------- TV


async def tv_loop(hub: Hub, cfg: dict[str, Any]) -> None:
    if WebOsClient is None:
        raise SystemExit("aiowebostv is not installed")
    host = cfg["tv"]["host"]
    if not host:
        raise SystemExit("tv.host is not set in the config")
    pair_error = getattr(webos_exceptions, "WebOsTvPairError", ())
    key_file = Path(cfg["state_dir"], "client_key")
    key = key_file.read_text(encoding="utf-8").strip() if key_file.exists() else None
    if key is None:
        LOG.warning("no client key yet: accept the pairing prompt on the TV when it appears")

    client = WebOsClient(host, key)
    await client.register_state_update_callback(hub.on_tv_state)
    retry = float(cfg["tv"]["retry_interval"])

    while True:
        try:
            await client.connect()
            hub.on_tv_connection(True)
            if client.client_key and client.client_key != key:
                key = client.client_key
                key_file.parent.mkdir(parents=True, exist_ok=True)
                key_file.write_text(key, encoding="utf-8")
                LOG.info("paired with TV, client key saved to %s", key_file)
            LOG.info("connected to TV at %s", host)
            task = getattr(client, "connect_task", None)
            if task is not None:
                await asyncio.wait({task})  # returns when the TV goes away
            else:
                while client.is_connected():
                    await asyncio.sleep(1)
            LOG.info("TV connection closed")
        except asyncio.CancelledError:
            raise
        except pair_error as err:  # type: ignore[misc]
            LOG.error("pairing failed (%s); accept the prompt on the TV", err)
            await asyncio.sleep(30)
        except Exception as err:  # TV off/asleep shows up as various connection errors
            LOG.debug("TV not reachable: %r", err)
        finally:
            hub.on_tv_connection(False)
        await asyncio.sleep(retry)


# --------------------------------------------------------------------------- API


def make_api(hub: Hub) -> web.Application:
    async def get_status(_request: web.Request) -> web.Response:
        return web.json_response(hub.status())

    async def post_mode(request: web.Request) -> web.Response:
        try:
            body = await request.json()
            hub.set_mode(str(body.get("mode", "")))
        except (ValueError, json.JSONDecodeError) as err:
            return web.json_response({"error": str(err)}, status=400)
        return web.json_response(hub.status())

    app = web.Application()
    app.router.add_get("/status", get_status)
    app.router.add_post("/mode", post_mode)
    return app


# --------------------------------------------------------------------------- main


async def main_async(cfg: dict[str, Any]) -> None:
    dsp = CamillaDSP(cfg["camilladsp"]["url"])
    hub = Hub(cfg, dsp)
    tasks = [asyncio.create_task(hub.run(), name="hub"), asyncio.create_task(tv_loop(hub, cfg), name="tv")]

    runner = None
    if cfg["api"]["enabled"]:
        runner = web.AppRunner(make_api(hub))
        await runner.setup()
        await web.TCPSite(runner, cfg["api"]["host"], int(cfg["api"]["port"])).start()
        LOG.info("API on http://%s:%s", cfg["api"]["host"], cfg["api"]["port"])

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, stop.set)

    stopper = asyncio.create_task(stop.wait())
    done, _ = await asyncio.wait([*tasks, stopper], return_when=asyncio.FIRST_COMPLETED)
    for task in tasks:
        task.cancel()
    for task in done:
        if task is not stopper and not task.cancelled() and task.exception():
            LOG.error("task %s failed", task.get_name(), exc_info=task.exception())
    with contextlib.suppress(Exception):
        await asyncio.gather(*tasks, return_exceptions=True)
    if runner is not None:
        await runner.cleanup()
    await dsp.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("-c", "--config", default="/etc/tvhub/config.yml")
    parser.add_argument("-v", "--verbose", action="store_true")
    parser.add_argument("--print-taper", action="store_true", help="print TV volume -> dB table and exit")
    parser.add_argument("--render", choices=SOURCES, help="print the rendered CamillaDSP config and exit")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    logging.getLogger("aiowebostv").setLevel(logging.WARNING)
    cfg = load_config(args.config if Path(args.config).exists() else None)

    if args.print_taper:
        for v in (0, 1, 2, 5, 10, 15, 20, 25, 30, 40, 50, 60, 70, 80, 90, 100):
            db = tv_volume_to_db(v, cfg["volume"])
            print(f"TV {v:3d} -> {'mute' if db is None else f'{db:7.2f} dB'}")
        return
    if args.render:
        print(Template(Path(cfg["templates_dir"], f"{args.render}.yml").read_text()).substitute(cfg["devices"]))
        return

    asyncio.run(main_async(cfg))


if __name__ == "__main__":
    main()
