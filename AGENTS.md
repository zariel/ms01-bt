# ms01-bt

A BLE proxy for matterjs-server's `/ble` WebSocket protocol, on Bumble with a
driver for the MS-01's MediaTek MT7922 Bluetooth controller (USB
`0e8d:c616`). [README.md](README.md) describes the image and how to deploy it.

## Layout

| Path | Contents |
| --- | --- |
| `ms01_bt/proxy.py` | The BLE proxy: matterjs-server's `/ble` WebSocket protocol on Bumble |
| `ms01_bt/controller.py` | Opens the controller over libusb and brings it up |
| `ms01_bt/mediatek.py` | The driver: register access, firmware parsing, WMT commands and bring-up |
| `tests/` | Proxy tests on Bumble's virtual link, with a test-side matterjs-server in `tests/matter_server.py` |
| `flake.nix` | The image (`.#image`), the test check and the development shell |

## Working here

- Run `nix develop -c python -m pytest`, or `nix flake check`, which CI runs.
- The driver's specification is Linux `drivers/bluetooth/btmtk.c`. Never
  derive an expected value from the driver's own output.
- The proxy's specification is matterjs-server's `docs/ble-proxy-protocol.md`
  at the version home-ops runs (v1.6.1), with matter.js's `MatterBle`
  constants where they differ from it.
- This repository holds the proxy app only. Hardware tooling, USB captures
  and HCI snoops are kept out of it.
- CI publishes `ghcr.io/zariel/ms01-bt` from `main` (tags `main` and
  `sha-<commit>`) and from each release (`<version>`, `<major>.<minor>`,
  `latest`). Release Please opens the release pull requests from
  conventional commit messages.
