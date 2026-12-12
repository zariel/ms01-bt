# ms01-bt

A Bumble driver for the MS-01's MediaTek MT7922 Bluetooth controller (USB
`0e8d:c616`), and a BLE proxy on it for matterjs-server's `/ble` WebSocket
protocol. [README.md](README.md) describes the image and how to deploy it.

## Layout

| Path | Contents |
| --- | --- |
| `ms01_bt/mediatek.py` | The driver: register access, firmware parsing, WMT commands and bring-up |
| `ms01_bt/controller.py` | Opens the controller over libusb and brings it up, for the probe and the proxy |
| `ms01_bt/proxy.py` | The BLE proxy: matterjs-server's `/ble` WebSocket protocol on Bumble |
| `ms01_bt/probe.py` | CLI to bring the controller up and scan, or to reset the Bluetooth subsystem |
| `tests/` | Driver tests whose oracle is the kernel's captured USB traffic, and proxy tests on Bumble's virtual link |
| `lab/` | The lab pods and steps for hardware work on k8s-1, built as `nix build .#lab`; `lab/proxy_check.py` plays matterjs-server, for the tests and on hardware |
| `usb-proto/` | usbmon captures from k8s-1, decoded in its README; the tests read them |
| `flake.nix` | The image (`.#image`), the lab closure, the test check and the development shell |

## Working here

- Run `nix develop -c python -m pytest`, or `nix flake check`, which CI runs.
  The development shell pins the firmware build k8s-1 ran when the capture
  was taken, as `MT7922_FIRMWARE`.
- The specification is Linux `drivers/bluetooth/btmtk.c`, and the kernel's
  captured traffic is the test oracle. Never derive an expected value from
  the driver's own output. A test for a path without a kernel capture waits for one.
- The proxy's specification is matterjs-server's `docs/ble-proxy-protocol.md`
  at the version home-ops runs (v1.6.1), with matter.js's `MatterBle`
  constants where they differ from it.
- Hardware work on k8s-1 needs a privileged pod that unbinds or unloads
  `btusb` and resets the chip. Run it only after the operator explicitly
  approves that pod for that task; an earlier approval does not carry over.
  Capture `usbmon3` throughout, and delete the pod afterwards.
- usb-dra publishes the controller through the `mt7922-bt.usb.jacaudi.dev`
  DeviceClass, defined in home-ops
  `k8s/apps/kube-system/usb-dra/app/helmrelease.yaml`.
- Never publish a capture or snoop that holds advertising reports: they list
  the Bluetooth addresses of devices nearby.
- CI publishes `ghcr.io/zariel/ms01-bt` from `main` (tags `main` and
  `sha-<commit>`) and from each release (`<version>`, `<major>.<minor>`,
  `latest`). Release Please opens the release pull requests from
  conventional commit messages.
