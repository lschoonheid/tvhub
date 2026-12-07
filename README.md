# tvhub

Turns the Raspberry Pi into the digital hub between the LG C4, snapcast and the Topping E70 Velvet, so the **LG remote controls the volume** and the TV always wins over music.

```
LG C4 --optical--> HiFime S2 Digi --USB--+
                                         +--> CamillaDSP --USB--> E70 Velvet --XLR--> RH545 MFB
snapserver -> snapclient -> Loopback ----+        ^
                                                  | SetConfig / SetVolume / SetMute
LG webOS API (power, volume, mute) --> tvhub -----+
```

How it works:

* The TV's optical output is fixed level, but in **LG Sound Sync (Optical)** mode the TV still keeps a volume number. tvhub reads it over the TV's network API and sets the gain in CamillaDSP (32-bit float, so no lost resolution).
* **TV on**: CamillaDSP captures the S/PDIF input (48 kHz). **TV off or standby**: it captures the loopback that snapclient plays into (Spotify, AirPlay, snapcast).
* Everything runs at **48 kHz**: the TV, snapserver, the loopback and the E70. Nothing resamples music, and the E70 never changes rate on a switch.
* Switching is muted for 250 ms to avoid pops. Clock drift between the sources and the E70 is handled by CamillaDSP's rate adjust and async resampler.
* CamillaDSP starts muted at -40 dB; tvhub sets the volume before it unmutes.
* Everything stays digital until the E70.

## Hardware

Tested on a Raspberry Pi 5 with Raspberry Pi OS Trixie (Python 3.13).

* HiFime **S2 Digi** (SA9227), USB S/PDIF receiver. ALSA card id `Audio`.
* Toslink cable from the TV to the S2 Digi optical input.
* Topping E70 Velvet on USB. ALSA card id `Velvet`.

## Install

1. **USB devices.** Plug in the S2 Digi and the E70. `arecord -l` should list `Audio` (SA9227), `aplay -l` should list `Velvet`.

2. **CamillaDSP v4** (tested: v4.1.3, 64-bit Pi OS):
   ```
   curl -fLO https://github.com/HEnquist/camilladsp/releases/download/v4.1.3/camilladsp-linux-aarch64.tar.gz
   sudo tar -xzf camilladsp-linux-aarch64.tar.gz -C /usr/local/bin
   camilladsp --version
   ```

3. **tvhub.** tvhub is a uv project. Install uv once, copy this folder to the Pi and run the installer:
   ```
   curl -LsSf https://astral.sh/uv/install.sh | sudo env UV_INSTALL_DIR=/usr/local/bin sh
   sudo ./install.sh
   ```
   It is safe to run again. It copies the project to `/opt/tvhub` and runs `uv sync` from `uv.lock`, so the Pi gets exactly the tested package versions in `/opt/tvhub/.venv`. tvhub needs Python 3.12 or newer; on Bookworm (3.11) uv downloads one into `/opt/tvhub/.python`. The installer also creates `/etc/tvhub/config.yml` if missing, sets up the ALSA loopback and the `music_out` device, and enables both systemd services.

4. **Config.** Check `/etc/tvhub/config.yml`:
   * `tv.host`: the TV's IP. Give it a fixed DHCP lease in the router.
   * `devices`: card ids `Audio` (S2 Digi) and `Velvet` (E70) are the defaults.
   * `/etc/asound.conf`: the installer only adds `pcm.music_out` if it is missing. Its `rate` must be 48000, like the snapserver `sampleformat`.

5. **Snapclient** plays into the loopback instead of a sound card. In `/etc/default/snapclient`:
   ```
   SNAPCLIENT_OPTS="... --soundcard music_out"
   ```
   ```
   sudo systemctl restart snapclient
   ```
   Every snapserver source needs `sampleformat=48000:...` in `/etc/snapserver.conf`, and each source must really deliver 48 kHz. For AirPlay that means `output_rate = 48000;` in the `stdout` section of `/etc/shairport-sync.conf` (shairport-sync resamples with soxr). Otherwise AirPlay plays too fast.

6. **Start and pair.** Turn the TV on, then:
   ```
   sudo systemctl restart camilladsp tvhub
   journalctl -u tvhub -f
   ```
   Accept the "allow connection" prompt on the TV with the remote. The key is saved, so this happens only once.

## TV settings (LG C4)

* **Sound Out**: LG Sound Sync (Optical), the mode where the volume bar moves.
* **Digital Sound Output**: **PCM**. Dolby or DTS bitstreams can't be decoded by the E70, so you'd get silence.
* **AV Sync Adjustment** (external speaker): the chain adds roughly 40 to 60 ms. If voices lag the lips, move it toward Fast.

## E70 Velvet settings

* **Input**: USB.
* **Output**: XLR only (Line Out button).
* **Mode**: preamp (`m-p`), set in the menu (hold the knob while powering on). Never use `m-d` (fixed output) with the speakers connected.
* **Volume as a safety cap.** Play something at TV volume 100 (or your loudest snapcast level), then turn the E70 knob to the loudest you would ever want. Leave it there. All daily volume control then happens on the TV remote or in snapcast.

## Volume

* **TV source**: TV volume 0 to 100 maps to CamillaDSP gain with a power curve (`dB = -3 + 40 * log10(v/100)`), which feels similar to an analogue pot:

  | TV | 5 | 10 | 20 | 30 | 40 | 50 | 60 | 70 | 80 | 90 | 100 |
  |---|---|---|---|---|---|---|---|---|---|---|---|
  | dB | -55 | -43 | -31 | -23.9 | -18.9 | -15 | -11.9 | -9.2 | -6.9 | -4.8 | -3 |

  The TV's optical output is fixed level and peaks near 0 dBFS, so `max_db` is -3 dB: at 0 dB the resampler's small overshoot clips.

  Mute on the remote mutes CamillaDSP. Volume 0 is treated as mute.
* **Music source**: fixed at `music.volume_db` (-12 dB). Set the music level with the snapcast volume in your web UI.

Tuning lives in the `volume` section of the config. See the table for your settings with:
```
/opt/tvhub/.venv/bin/tvhub -c /etc/tvhub/config.yml --print-taper
```
A lower `exponent` (say 1.5) gives more resolution at low levels. `taper: linear_db` gives a fixed dB per step. Restart tvhub after changes.

## API

A small local HTTP API, for pi-webui or scripts:

```
curl http://127.0.0.1:8787/status
curl -X POST http://127.0.0.1:8787/mode -d '{"mode": "music"}'   # force music while the TV is on
curl -X POST http://127.0.0.1:8787/mode -d '{"mode": "auto"}'    # back to TV priority
```

Modes: `auto` (default), `tv`, `music`. The mode is not saved; a restart goes back to `auto`.

## Testing

**First, before buying anything:** check that the TV reports its volume over the network. In plain "Optical Out Device" mode it reports `-1` (no level); in LG Sound Sync (Optical) it should report 0 to 100.
```
cd tvhub                        # this folder, on your Mac or the Pi (needs uv)
uv run tv-volume-probe <TV IP>
```
`uv run` sets up the environment in `.venv` on first use; nothing is installed system-wide.
Accept the prompt on the TV, then press volume and mute on the remote. You want to see `OK: TV reports a volume level` with numbers that follow the remote.

```
# S/PDIF input: play something on the TV, should finish after 5 s with a non-silent file
arecord -D hw:CARD=Audio,DEV=0 -f S32_LE -r 48000 -c 2 -d 5 /tmp/t.wav

# Rendered CamillaDSP configs, validated by CamillaDSP itself
cd /tmp
/opt/tvhub/.venv/bin/tvhub -c /etc/tvhub/config.yml --render tv > tv.yml
/opt/tvhub/.venv/bin/tvhub -c /etc/tvhub/config.yml --render music > music.yml
camilladsp -c tv.yml && camilladsp -c music.yml

# Offline tests (fake CamillaDSP, no hardware), from this folder on any machine
uv run pytest
```

## Troubleshooting

| Symptom | Check |
|---|---|
| `arecord` silent or hangs | No S/PDIF signal or wrong rate. TV playing? Digital Sound Output on PCM? Toslink seated in the S2 Digi? |
| No TV sound, logs fine | `journalctl -u camilladsp`. A format error usually means the v3/v4 naming below. |
| `Invalid sample format` | CamillaDSP v3 uses `S32LE`, v4 uses `S32_LE`. Change the three `*_format` values in the config. |
| snapclient "device busy" | snapclient must use `music_out`, never the E70 directly. CamillaDSP owns the E70. |
| `TV not reachable` in logs | Normal while the TV is off. If it persists with the TV on: wrong `tv.host`, or the TV changed IP. |
| Pairing loop | Accept the prompt on the TV. To pair again, `sudo rm /var/lib/tvhub/client_key` and restart tvhub. |
| Occasional clicks | Raise `chunksize` and `target_level` in `/opt/tvhub/src/tvhub/camilladsp/*.yml` (for example to 2048), then restart tvhub. Costs a bit of latency. |
| Lip sync off even at Fast | Lower `chunksize` and `target_level` to 512. Lower latency, slightly higher risk of dropouts. |
| E70 never sleeps | CamillaDSP pauses output after 30 s of silence (`silence_timeout`). Check the E70's AUTO power setting. |

## Files

| Path | What |
|---|---|
| `pyproject.toml`, `uv.lock` | uv project: dependencies, pinned versions, the `tvhub` and `tv-volume-probe` commands |
| `src/tvhub/hub.py` | The daemon (`tvhub`): TV connection, source switching, volume, API |
| `src/tvhub/probe.py` | `tv-volume-probe`: checks whether the TV reports its volume over the network |
| `src/tvhub/camilladsp/tv.yml`, `music.yml` | CamillaDSP config templates, filled in from `devices` |
| `config.example.yml` | All settings with comments |
| `alsa/asound.conf.snippet` | `music_out`: fixes the loopback at 48 kHz, 32-bit, stereo |
| `system/*.conf` | Loads `snd-aloop` at boot |
| `systemd/*.service` | camilladsp and tvhub services |
| `install.sh` | Installer |
| `tests/test_tvhub.py` | Offline tests (`uv run pytest`) |
