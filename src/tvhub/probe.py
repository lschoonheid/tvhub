"""Check whether the LG TV reports its volume over the network.

Run from the tvhub folder on any computer on the same network as the TV:

    uv run tv-volume-probe 192.168.1.50

Accept the pairing prompt on the TV, then press volume up/down and mute on the
LG remote. Every change is printed. What to look for:

    volume 0..100 that follows the remote  -> tvhub will work
    volume -1 or adjustVolume False         -> the TV keeps no level in this Sound Out mode
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

from aiowebostv import WebOsClient

KEY_FILE = Path.home() / ".tv_volume_probe_key"
VOLUME_URI = "audio/getVolume"
OUTPUT_URI = "com.webos.service.apiadapter/audio/getSoundOutput"


async def probe(host: str) -> None:
    key = KEY_FILE.read_text().strip() if KEY_FILE.exists() else None
    client = WebOsClient(host, client_key=key)
    print(f"connecting to {host} (accept the prompt on the TV if it appears)...")
    try:
        await client.connect()
    except Exception as err:  # noqa: BLE001
        await client.disconnect()
        sys.exit(f"could not connect: {err!r}\nIs the TV on, and is the IP address right?")
    if client.client_key and client.client_key != key:
        KEY_FILE.write_text(client.client_key)
        print(f"paired, key saved to {KEY_FILE}")

    print("connected. Press volume up/down and mute on the LG remote. Ctrl+C to stop.\n")
    last = None
    try:
        while True:
            try:
                vol = await client.request(VOLUME_URI)
                status = vol.get("volumeStatus", vol)
            except Exception as err:  # noqa: BLE001
                status = {"error": repr(err)}
            try:
                out = await client.request(OUTPUT_URI)
                status = {**status, "getSoundOutput": out.get("soundOutput")}
            except Exception:  # noqa: BLE001
                pass
            snapshot = json.dumps(status, sort_keys=True)
            if snapshot != last:
                last = snapshot
                v = status.get("volume")
                verdict = (
                    "OK: TV reports a volume level" if isinstance(v, int) and v >= 0
                    else "NO LEVEL: TV does not report a volume in this mode"
                )
                print(f"{verdict}\n  {snapshot}\n")
            await asyncio.sleep(0.5)
    finally:
        await client.disconnect()


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="tv-volume-probe",
        description="Check whether the LG TV reports its volume over the network.",
    )
    parser.add_argument("host", help="IP address of the TV")
    args = parser.parse_args(argv)
    try:
        asyncio.run(probe(args.host))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
