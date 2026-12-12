# ms01-bt

A BLE proxy for matterjs-server's `/ble` WebSocket protocol and an ESPHome
Bluetooth proxy for Home Assistant, on Bumble with a driver for the MS-01's
MediaTek MT7922 Bluetooth controller (USB `0e8d:c616`). [README.md](README.md) describes the image and how to deploy it.

## Layout

| Path | Contents |
| --- | --- |
| `ms01_bt/proxy.py` | The matterjs-server proxy: the `/ble` WebSocket protocol on Bumble, and the entry point |
| `ms01_bt/esphome.py` | The ESPHome proxy: the native API, with plaintext and Noise framing, on Bumble |
| `ms01_bt/radio.py` | The controller shared by both proxies: scan wants and serialised connects |
| `ms01_bt/controller.py` | Opens the controller over libusb and brings it up |
| `ms01_bt/mediatek.py` | The driver: register access, firmware parsing, WMT commands and bring-up |
| `tests/` | Proxy tests on Bumble's virtual link: simulated peripherals in `tests/virtual.py`, a test-side matterjs-server in `tests/matter_server.py` and aioesphomeapi's client for the ESPHome proxy |
| `flake.nix` | The image (`.#image`), the test check and the development shell |

## Working here

- Run `nix develop -c python -m pytest`, or `nix flake check`, which CI runs.
- The driver's specification is Linux `drivers/bluetooth/btmtk.c`. Never
  derive an expected value from the driver's own output.
- The proxy's specification is matterjs-server's `docs/ble-proxy-protocol.md`
  at the version home-ops runs (v1.6.1), with matter.js's `MatterBle`
  constants where they differ from it.
- The ESPHome proxy's specification is the native API as aioesphomeapi 46.33.0
  (MIT; `api.proto`, `connection.py`, `client.py`, `_frame_helper/`) speaks it,
  with bleak-esphome 4.1.0, habluetooth 7.2.2 and Home Assistant 2026.12.1's
  ESPHome integration for what they expect of it. ESPHome's C++ is GPL: read
  it for behaviour only and copy nothing. Use `aioesphomeapi.api_pb2` and
  noiseprotocol's public API, and nothing private from aioesphomeapi.
- Expected values in the ESPHome tests come from the peripherals' own ATT
  recordings and handles, Bumble's controller state, and Home Assistant's
  `bluetooth_data_tools`, never from the proxy's output. The hardware's
  connection-slot limit is unmeasured, so `--esphome-connections` is a guess.
- This repository holds the proxy app only. Hardware tooling, USB captures
  and HCI snoops are kept out of it.
- CI publishes `ghcr.io/zariel/ms01-bt` from `main` (tags `main` and
  `sha-<commit>`) and from each release (`<version>`, `<major>.<minor>`,
  `latest`). Release Please opens the release pull requests from
  conventional commit messages.
