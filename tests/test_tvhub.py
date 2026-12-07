"""Offline tests for tvhub: volume taper, source switching and the CamillaDSP protocol.

Runs against a fake CamillaDSP websocket server, no TV or audio hardware needed.
    uv run pytest          (or: uv run tests/test_tvhub.py)
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

from aiohttp import web

from tvhub import hub as tvhub  # noqa: E402


def test_taper() -> None:
    assert tvhub.tv_volume_to_db(100, tvhub.DEFAULTS["volume"]) == -3.0  # default headroom
    v = dict(tvhub.DEFAULTS["volume"], max_db=0.0)
    assert tvhub.tv_volume_to_db(0, v) is None
    assert tvhub.tv_volume_to_db(None, v) is None
    assert tvhub.tv_volume_to_db(-1, v) is None  # 'no level' on plain optical -> mute
    assert tvhub.tv_volume_to_db(100, v) == 0.0
    assert abs(tvhub.tv_volume_to_db(50, v) - (-12.04)) < 0.01  # 40*log10(0.5)
    assert tvhub.tv_volume_to_db(1, v) == -80.0  # clamped to min_db
    assert tvhub.tv_volume_to_db(150, v) == 0.0  # clamped input
    lin = dict(v, taper="linear_db")
    assert tvhub.tv_volume_to_db(90, lin) == -6.0
    # monotonic
    vals = [tvhub.tv_volume_to_db(i, v) for i in range(1, 101)]
    assert all(a <= b for a, b in zip(vals, vals[1:]))
    print("taper ok")


def test_render() -> None:
    cfg = tvhub.load_config(None)
    hub = tvhub.Hub(cfg, dsp=None)  # type: ignore[arg-type]
    tv, music = hub.render("tv"), hub.render("music")
    assert "${" not in tv and "${" not in music
    assert 'device: "hw:CARD=Audio,DEV=0"' in tv and 'device: "hw:CARD=Velvet,DEV=0"' in tv
    assert "samplerate: 48000" in tv
    # everything at 48 kHz: the DAC never changes rate when switching sources
    for cfg_text in (tv, music):
        assert "  samplerate: 48000" in cfg_text and "capture_samplerate: 48000" in cfg_text
    assert 'device: "hw:Loopback,1,0"' in music
    # Loopback supports rate adjust, so music needs no resampler; the S/PDIF input does
    assert "resampler:" not in music and "AsyncSinc" in tv


class FakeCamilla:
    def __init__(self) -> None:
        self.log: list[tuple[str, object]] = []
        self.state = "Inactive"

    async def handler(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        async for msg in ws:
            data = json.loads(msg.data)
            cmd, arg = (data, None) if isinstance(data, str) else next(iter(data.items()))
            if cmd != "GetState":
                self.log.append((cmd, arg))
            reply: dict = {"result": "Ok"}
            if cmd == "GetState":
                reply["value"] = self.state
            if cmd == "SetConfig":
                assert "${" not in arg, "unrendered placeholder"
                self.state = "Running"
            await ws.send_str(json.dumps({cmd: reply}))
        return ws


async def run_switching() -> None:
    fake = FakeCamilla()
    app = web.Application()
    app.router.add_get("/", fake.handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]

    cfg = tvhub.load_config(None)
    # templates_dir: default (the package templates)
    cfg["camilladsp"]["resync_interval"] = 0.2
    cfg["switching"]["settle_ms"] = 0
    dsp = tvhub.CamillaDSP(f"ws://127.0.0.1:{port}/")
    hub = tvhub.Hub(cfg, dsp)
    task = asyncio.create_task(hub.run())

    async def settle() -> None:
        await asyncio.sleep(0.3)

    # 1. Start: TV unknown -> music source at the fixed music volume
    await settle()
    assert hub.active == "music", hub.status()
    assert ("SetVolume", -12.0) in fake.log
    assert fake.log[-1] == ("SetMute", False)
    assert 'title: "tvhub: music' in [a for c, a in fake.log if c == "SetConfig"][0]

    # 2. TV turns on at volume 25 -> tv config, -3 + 40*log10(0.25) = -27.08 dB
    fake.log.clear()
    await hub.on_tv_state(SimpleNamespace(is_on=True, volume=25, muted=False, sound_output="external_optical"))
    await settle()
    assert hub.active == "tv"
    cmds = [c for c, _ in fake.log]
    assert cmds[0] == "SetMute" and fake.log[0][1] is True, fake.log  # muted before switching
    assert "SetConfig" in cmds
    assert ("SetVolume", -27.08) in fake.log
    assert fake.log[-1] == ("SetMute", False)

    # 3. LG remote: volume up, then mute, then unmute
    fake.log.clear()
    await hub.on_tv_state(SimpleNamespace(is_on=True, volume=26, muted=False))
    await settle()
    assert fake.log == [("SetVolume", -26.4)], fake.log
    await hub.on_tv_state(SimpleNamespace(is_on=True, volume=26, muted=True))
    await settle()
    assert fake.log[-1] == ("SetMute", True)
    await hub.on_tv_state(SimpleNamespace(is_on=True, volume=26, muted=False))
    await settle()
    assert fake.log[-1] == ("SetMute", False)
    assert not [c for c, _ in fake.log if c == "SetConfig"], "no reload for volume changes"

    # 4. TV off (aiowebostv clears state: volume None) -> back to music, TV volume remembered
    fake.log.clear()
    await hub.on_tv_state(SimpleNamespace(is_on=False, volume=None, muted=None))
    await settle()
    assert hub.active == "music" and hub.tv_volume == 26
    assert ("SetVolume", -12.0) in fake.log

    # 5. Manual override and back to auto
    hub.set_mode("tv")
    await settle()
    assert hub.active == "tv"
    hub.set_mode("auto")
    await settle()
    assert hub.active == "music"

    # 6. CamillaDSP restarted (state Inactive) -> config is re-sent
    fake.log.clear()
    fake.state = "Inactive"
    await asyncio.sleep(0.5)
    assert any(c == "SetConfig" for c, _ in fake.log), fake.log
    assert hub.active == "music"

    # 7. API
    api = tvhub.make_api(hub)
    api_runner = web.AppRunner(api)
    await api_runner.setup()
    api_site = web.TCPSite(api_runner, "127.0.0.1", 0)
    await api_site.start()
    api_port = api_site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
    import aiohttp

    async with aiohttp.ClientSession() as s:
        async with s.get(f"http://127.0.0.1:{api_port}/status") as r:
            st = await r.json()
            assert st["active_source"] == "music" and st["tv_volume"] == 26
        async with s.post(f"http://127.0.0.1:{api_port}/mode", json={"mode": "bogus"}) as r:
            assert r.status == 400
        async with s.post(f"http://127.0.0.1:{api_port}/mode", json={"mode": "tv"}) as r:
            assert (await r.json())["mode"] == "tv"
    await asyncio.sleep(0.3)
    assert hub.active == "tv"

    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    await dsp.close()
    await api_runner.cleanup()
    await runner.cleanup()
    print("switching ok")


def test_switching() -> None:
    asyncio.run(run_switching())


if __name__ == "__main__":
    test_taper()
    asyncio.run(run_switching())
    print("all tests passed")
